"""Command-line entry point for Telegram Check Tool."""

from __future__ import annotations

import argparse
import signal
from collections.abc import Sequence
from contextlib import contextmanager
from threading import Event

from app.b2_client import B2Error, list_archive_objects
from app.b2_indexer import B2IndexSummary, index_b2_images
from app.b2_video_indexer import B2VideoIndexSummary, index_b2_videos
from app.config import AppConfig, load_config
from app.database import (
    get_latest_index_run, get_latest_video_index_run, get_reference_stats,
    open_database,
)
from app.extended_matcher import match_extended_database
from app.hash_reference_importer import import_hash_references
from app.matcher import MatchThresholds, match_database
from app.orchestrator import run_all_pipeline
from app.reference_indexer import index_reference_images
from app.reference_video_indexer import index_reference_videos
from app.reporting import export_match_reports


def build_parser() -> argparse.ArgumentParser:
    """Build the application argument parser."""
    parser = argparse.ArgumentParser(prog="telegram-check-tool")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("status", help="show local configuration status")
    subparsers.add_parser(
        "hash-references", help="hash and index local reference images"
    )
    subparsers.add_parser(
        "import-hash-references", help="import REFERENCE_DIR/image_hashes.txt"
    )
    subparsers.add_parser(
        "index-reference-videos", help="index local reference video fingerprints"
    )
    subparsers.add_parser(
        "reference-stats", help="show statistics for indexed reference images"
    )
    match_parser = subparsers.add_parser(
        "match", help="compare references with locally indexed archive images"
    )
    match_parser.add_argument(
        "--phash-strong-max",
        type=_non_negative_integer,
        help="maximum pHash distance for a strong perceptual candidate",
    )
    match_parser.add_argument(
        "--phash-review-max",
        type=_non_negative_integer,
        help="maximum pHash distance for a review candidate",
    )
    subparsers.add_parser(
        "export-reports", help="export CSV and text reports from stored matches"
    )
    subparsers.add_parser(
        "b2-test", help="test read-only access to the configured B2 prefix"
    )
    index_parser = subparsers.add_parser(
        "index-b2", help="index changed B2 images into the local database"
    )
    index_parser.add_argument(
        "--limit",
        type=_positive_integer,
        help="maximum changed or unindexed images to process",
    )
    index_parser.add_argument(
        "--workers",
        type=_positive_integer,
        help="download/hash worker count (default: configured value, normally 2)",
    )
    index_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="list candidates without downloading or indexing them",
    )
    subparsers.add_parser("index-stats", help="show the latest B2 index-run stats")
    video_parser = subparsers.add_parser(
        "index-b2-videos", help="index changed B2 videos into the local database"
    )
    video_parser.add_argument("--limit", type=_positive_integer)
    video_parser.add_argument("--workers", type=_positive_integer)
    video_parser.add_argument("--dry-run", action="store_true")
    subparsers.add_parser(
        "video-index-stats", help="show the latest B2 video index-run stats"
    )
    run_all_parser = subparsers.add_parser(
        "run-all", help="run reference indexing, B2 indexing, matching, and reports"
    )
    run_all_parser.add_argument(
        "--workers",
        type=_positive_integer,
        help="download/hash worker count (default: configured value, normally 2)",
    )
    return parser


def _positive_integer(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("value must be at least 1")
    return parsed


def _non_negative_integer(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("value must be zero or greater")
    return parsed


def print_status(config: AppConfig) -> None:
    """Create local directories and print a credential-safe status summary."""
    config.create_directories()

    print("Telegram Check Tool")
    print("Configuration: OK")
    print(f"Reference directory: {config.reference_dir}")
    print(f"Data directory: {config.data_dir}")
    print(f"Reports directory: {config.report_dir}")
    print(f"B2 configured: {'Yes' if config.b2_configured else 'No'}")


def hash_references(config: AppConfig) -> None:
    """Index local reference images and print a compact batch summary."""
    config.create_directories()
    summary = index_reference_images(config.reference_dir, config.database_path)

    for failure in summary.failures:
        print(f"Failed to index {failure.file_path}: {failure.error}")

    print(f"Reference images found: {summary.found}")
    print(f"Successfully indexed: {summary.indexed}")
    print(f"Skipped unchanged: {summary.skipped}")
    print(f"Failed: {summary.failed}")


def import_hash_references_command(config: AppConfig) -> int:
    config.create_directories()
    summary = import_hash_references(config.reference_dir, config.database_path)
    for failure in summary.failures:
        print(f"Invalid hash reference [{failure.section}]: {failure.error}")
    print(f"Hash-only records found: {summary.found}")
    print(f"Imported: {summary.imported}")
    print(f"Updated: {summary.updated}")
    print(f"Skipped unchanged: {summary.skipped}")
    print(f"Invalid records: {summary.failed}")
    return 0 if summary.failed == 0 else 1


def index_reference_videos_command(config: AppConfig) -> int:
    config.create_directories()
    summary = index_reference_videos(
        config.reference_dir, config.database_path,
        frame_interval=config.video_frame_interval_sec,
    )
    for failure in summary.failures:
        print(f"Failed to index {failure.file_path}: {failure.error}")
    print(f"Reference videos found: {summary.found}")
    print(f"Indexed: {summary.indexed}")
    print(f"Skipped unchanged: {summary.skipped}")
    print(f"Frames indexed: {summary.frames_indexed}")
    print(f"Video decode/frame extraction time: {summary.decode_seconds:.2f} seconds")
    print(f"Failed: {summary.failed}")
    return 130 if summary.interrupted else 0


def print_reference_stats(config: AppConfig) -> None:
    """Print aggregate information from the local reference image index."""
    config.create_directories()
    with open_database(config.database_path) as connection:
        stats = get_reference_stats(connection)
        hash_only_count = connection.execute(
            "SELECT COUNT(*) FROM hash_only_image_references"
        ).fetchone()[0]
        video_count = connection.execute(
            "SELECT COUNT(*) FROM reference_videos WHERE LOWER(status) = 'indexed'"
        ).fetchone()[0]
        video_frame_count = connection.execute(
            "SELECT COUNT(*) FROM reference_video_frames"
        ).fetchone()[0]

    print("Reference Image Index")
    print(f"Database: {config.database_path}")
    print(f"Indexed images: {stats.total_images}")
    print(f"Total file size: {stats.total_bytes} bytes")
    print(f"Hash-only image references: {hash_only_count}")
    print(f"Indexed reference videos: {video_count}")
    print(f"Reference video frames: {video_frame_count}")
    if stats.formats:
        print("Formats:")
        for image_format, count in stats.formats:
            print(f"  {image_format}: {count}")
    else:
        print("Formats: None")


def match_images(
    config: AppConfig,
    *,
    phash_strong_max: int | None = None,
    phash_review_max: int | None = None,
) -> int:
    """Run the provider-independent matching pass against the local index."""
    config.create_directories()
    try:
        thresholds = MatchThresholds(
            phash_strong_max=(
                config.phash_strong_max
                if phash_strong_max is None
                else phash_strong_max
            ),
            phash_review_max=(
                config.phash_review_max
                if phash_review_max is None
                else phash_review_max
            ),
        )
    except ValueError as error:
        print(f"Matching configuration error: {error}")
        return 2

    summary = match_database(
        config.database_path,
        thresholds,
    )
    extended = match_extended_database(
        config.database_path,
        thresholds,
        video_phash_max=config.video_frame_phash_max,
        video_min_ordered_frames=config.video_min_ordered_frames,
        video_min_match_ratio=config.video_min_match_ratio,
    )

    if summary.media_count == 0 and extended.archive_videos == 0:
        print("No indexed archive media available.")
        return 0
    if (
        summary.reference_count == 0
        and extended.hash_image_references == 0
        and extended.reference_videos == 0
    ):
        print("No indexed reference images available.")
        return 0

    print(f"Comparisons evaluated: {summary.comparisons}")
    print(f"Exact matches: {summary.exact_matches}")
    print(f"Strong perceptual candidates: {summary.strong_candidates}")
    print(f"Review candidates: {summary.review_candidates}")
    print(f"Matches stored: {summary.stored_matches}")
    print(f"Hash-only image candidates: {extended.hash_image_matches}")
    print(f"Hash-only images found in video: {extended.hash_image_in_video_matches}")
    print(f"Exact video matches: {extended.exact_video_matches}")
    print(f"Perceptual video matches: {extended.perceptual_video_matches}")
    print(f"Extended matches stored: {extended.stored_matches}")
    return 0


def export_reports_command(config: AppConfig) -> int:
    """Export current match records without listing or downloading B2 objects."""
    config.create_directories()
    summary = export_match_reports(config.database_path, config.report_dir)

    print(f"Detailed matches: {summary.detailed_report}")
    print(f"Channel summary: {summary.channel_summary_report}")
    print(f"Run summary: {summary.run_summary_report}")
    print(f"Total matches exported: {summary.total_matches}")
    return 0


def test_b2_connection(config: AppConfig) -> int:
    """Perform a bounded, read-only listing with credential-safe output."""
    try:
        result = list_archive_objects(config, limit=5)
    except B2Error as error:
        print(f"B2 connection failed: {error}")
        return 1

    display_prefix = result.archive_prefix or "(bucket root)"
    print("B2 connection successful.")
    print(f"Bucket name: {result.bucket_name}")
    print(f"Archive prefix: {display_prefix}")
    print(f"Objects shown: {len(result.objects)}")
    for item in result.objects:
        print(f"- {item.key} ({item.size} bytes)")
    if not result.objects:
        print("No objects found under the configured archive prefix.")
    return 0


def _print_b2_index_summary(summary: B2IndexSummary) -> None:
    print(f"B2 objects scanned: {summary.objects_scanned}")
    print(f"Total image objects seen: {summary.total_seen}")
    print(f"Indexed: {summary.indexed}")
    print(f"Skipped unchanged: {summary.skipped_unchanged}")
    print(f"Errors: {summary.errors}")
    print(f"Bytes processed: {summary.bytes_processed}")
    print(f"Elapsed time: {summary.elapsed_seconds:.2f} seconds")
    print(f"Images/sec: {summary.images_per_second:.2f}")


def index_b2_command(
    config: AppConfig,
    *,
    limit: int | None,
    workers: int | None,
    dry_run: bool,
) -> int:
    """Run the resumable B2 image indexer with safe terminal handling."""
    try:
        summary = index_b2_images(
            config,
            limit=limit,
            workers=workers,
            dry_run=dry_run,
        )
    except B2Error as error:
        print(f"B2 indexing failed: {error}")
        return 1

    if dry_run:
        for item in summary.would_process:
            print(f"Would process: {item.key} ({item.size} bytes)")
        print(f"Would process images: {len(summary.would_process)}")
    _print_b2_index_summary(summary)

    if summary.fatal_error is not None:
        print(f"B2 indexing stopped: {summary.fatal_error}")
        return 1
    if summary.interrupted:
        print("B2 indexing interrupted; completed rows were preserved.")
        return 130
    return 0


def print_index_stats(config: AppConfig) -> None:
    """Print statistics from the most recent persisted B2 index run."""
    config.create_directories()
    with open_database(config.database_path) as connection:
        stats = get_latest_index_run(connection)

    if stats is None:
        print("No B2 image index runs recorded.")
        return

    elapsed = float(stats["elapsed_seconds"])
    rate = int(stats["indexed"]) / elapsed if elapsed > 0 else 0.0
    print(f"Total image objects seen: {stats['total_seen']}")
    print(f"Indexed: {stats['indexed']}")
    print(f"Skipped unchanged: {stats['skipped_unchanged']}")
    print(f"Errors: {stats['errors']}")
    print(f"Bytes processed: {stats['bytes_processed']}")
    print(f"Elapsed time: {elapsed:.2f} seconds")
    print(f"Images/sec: {rate:.2f}")
    print(f"Dry run: {'Yes' if stats['dry_run'] else 'No'}")
    print(f"Interrupted: {'Yes' if stats['interrupted'] else 'No'}")


def _print_b2_video_index_summary(summary: B2VideoIndexSummary) -> None:
    print(f"B2 objects scanned: {summary.objects_scanned}")
    print(f"Total video objects seen: {summary.total_seen}")
    print(f"B2 videos indexed: {summary.indexed}")
    print(f"Skipped unchanged videos: {summary.skipped_unchanged}")
    print(f"Failures: {summary.errors}")
    print(f"B2 MB downloaded: {summary.megabytes_downloaded:.2f}")
    print(f"Video decode/frame extraction time: {summary.decode_seconds:.2f} seconds")
    print(f"Elapsed time: {summary.elapsed_seconds:.2f} seconds")
    print(f"Video rate: {summary.videos_per_second:.2f} videos/sec")


def index_b2_videos_command(
    config: AppConfig, *, limit: int | None, workers: int | None, dry_run: bool
) -> int:
    try:
        summary = index_b2_videos(
            config, limit=limit, workers=workers, dry_run=dry_run
        )
    except B2Error as error:
        print(f"B2 video indexing failed: {error}")
        return 1
    if dry_run:
        for item in summary.would_process:
            print(f"Would process video: {item.key} ({item.size} bytes)")
        print(f"Would process videos: {len(summary.would_process)}")
    _print_b2_video_index_summary(summary)
    if summary.fatal_error is not None:
        print(f"B2 video indexing stopped: {summary.fatal_error}")
        return 1
    if summary.interrupted:
        print("B2 video indexing interrupted; completed rows were preserved.")
        return 130
    return 0


def print_video_index_stats(config: AppConfig) -> None:
    config.create_directories()
    with open_database(config.database_path) as connection:
        stats = get_latest_video_index_run(connection)
    if stats is None:
        print("No B2 video index runs recorded.")
        return
    elapsed = float(stats["elapsed_seconds"])
    rate = int(stats["indexed"]) / elapsed if elapsed > 0 else 0.0
    print(f"B2 objects scanned: {stats['objects_scanned']}")
    print(f"Total video objects seen: {stats['total_seen']}")
    print(f"B2 videos indexed: {stats['indexed']}")
    print(f"Skipped unchanged videos: {stats['skipped_unchanged']}")
    print(f"Failures: {stats['errors']}")
    print(f"B2 MB downloaded: {int(stats['bytes_processed']) / (1024 * 1024):.2f}")
    print(f"Video decode/frame extraction time: {float(stats['decode_seconds']):.2f} seconds")
    print(f"Video rate: {rate:.2f} videos/sec")
    print(f"Dry run: {'Yes' if stats['dry_run'] else 'No'}")
    print(f"Interrupted: {'Yes' if stats['interrupted'] else 'No'}")


@contextmanager
def _graceful_shutdown_signals(stop_event: Event):
    """Translate supported process signals into cooperative shutdown requests."""
    previous_handlers = {}

    def request_shutdown(signum, frame) -> None:
        del signum, frame
        stop_event.set()

    for signal_name in ("SIGINT", "SIGTERM"):
        signal_value = getattr(signal, signal_name, None)
        if signal_value is None:
            continue
        try:
            previous_handlers[signal_value] = signal.getsignal(signal_value)
            signal.signal(signal_value, request_shutdown)
        except (OSError, ValueError):
            previous_handlers.pop(signal_value, None)

    try:
        yield
    finally:
        for signal_value, previous_handler in previous_handlers.items():
            signal.signal(signal_value, previous_handler)


def run_all_command(config: AppConfig, *, workers: int | None) -> int:
    """Run the complete resumable pipeline with graceful process signals."""
    stop_event = Event()
    try:
        with _graceful_shutdown_signals(stop_event):
            summary = run_all_pipeline(
                config,
                workers=workers,
                stop_event=stop_event,
            )
    except KeyboardInterrupt:
        print("Run interrupted; completed index records were preserved.")
        return 130
    except Exception:
        print(
            "Run failed because of an unexpected local error; "
            "no secret values were displayed."
        )
        return 1

    if summary.interrupted:
        return 130
    if summary.fatal_error is not None:
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the requested command and return its process exit code."""
    args = build_parser().parse_args(argv)

    try:
        config = load_config()
    except ValueError as error:
        print(f"Configuration validation failed: {error}")
        return 2

    if args.command == "status":
        print_status(config)
        return 0

    if args.command == "hash-references":
        hash_references(config)
        return 0

    if args.command == "import-hash-references":
        return import_hash_references_command(config)

    if args.command == "index-reference-videos":
        return index_reference_videos_command(config)

    if args.command == "reference-stats":
        print_reference_stats(config)
        return 0

    if args.command == "match":
        return match_images(
            config,
            phash_strong_max=args.phash_strong_max,
            phash_review_max=args.phash_review_max,
        )

    if args.command == "export-reports":
        return export_reports_command(config)

    if args.command == "b2-test":
        return test_b2_connection(config)

    if args.command == "index-b2":
        return index_b2_command(
            config,
            limit=args.limit,
            workers=args.workers,
            dry_run=args.dry_run,
        )

    if args.command == "index-stats":
        print_index_stats(config)
        return 0

    if args.command == "index-b2-videos":
        return index_b2_videos_command(
            config, limit=args.limit, workers=args.workers, dry_run=args.dry_run
        )

    if args.command == "video-index-stats":
        print_video_index_stats(config)
        return 0

    if args.command == "run-all":
        return run_all_command(config, workers=args.workers)

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
