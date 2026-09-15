"""Command-line entry point for Telegram Check Tool."""

from __future__ import annotations

import argparse
import signal
from dataclasses import replace
from collections.abc import Sequence
from contextlib import contextmanager
from threading import Event

from app.b2_client import B2Error, create_s3_client, list_archive_objects
from app.b2_indexer import B2IndexSummary, index_b2_images
from app.b2_video_indexer import B2VideoIndexSummary, index_b2_videos
from app.config import AppConfig, load_config
from app.case_results import export_case_results
from app.case_service import case_stats, import_local_case, process_case
from app.continuous_index import ContinuousCycleSummary, continuous_index
from app.database import (
    get_latest_index_run, get_latest_video_index_run, get_reference_stats,
    open_database,
)
from app.email_notifications import (
    EmailConfigurationError,
    PermanentEmailError,
    RetryableEmailError,
    get_email_status,
    process_email_outbox,
    send_test_email,
)
from app.extended_matcher import match_extended_database
from app.hash_reference_importer import import_hash_references
from app.fingerprint_package import (
    FingerprintPackageError,
    get_customer_case,
    import_fingerprint_package,
    list_customer_cases,
    set_customer_case_active,
)
from app.fingerprint_self_test import run_fingerprint_self_test
from app.fingerprint_spec import FINGERPRINT_SCHEMA_VERSION, NORMALIZATION_VERSION
from app.index_upgrade import upgrade_image_index, upgrade_video_index
from app.matcher import MatchThresholds, match_database
from app.package_matcher import PackageMatchThresholds, match_fingerprint_package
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
    match_parser.add_argument(
        "--fingerprint-package",
        help="path to generator reference_fingerprints.json (defaults to configuration)",
    )
    match_parser.add_argument(
        "--legacy",
        action="store_true",
        help="use only direct-media/hash-manifest references for internal testing",
    )
    package_parser = subparsers.add_parser(
        "import-fingerprint-package",
        help="validate and import generator reference_fingerprints.json",
    )
    package_parser.add_argument("path", nargs="?")
    import_case_parser = subparsers.add_parser(
        "import-case",
        help="validate and import generator reference_fingerprints.json",
    )
    import_case_parser.add_argument("path", nargs="?")
    subparsers.add_parser("cases", help="list imported customer fingerprint cases")
    subparsers.add_parser("list-cases", help="list imported customer fingerprint cases")
    activate_parser = subparsers.add_parser(
        "activate-case", help="activate an imported customer case"
    )
    activate_parser.add_argument("case_id")
    enable_parser = subparsers.add_parser(
        "enable-case", help="enable an imported customer case"
    )
    enable_parser.add_argument("case_id")
    deactivate_parser = subparsers.add_parser(
        "deactivate-case", help="deactivate a customer case without deleting it"
    )
    deactivate_parser.add_argument("case_id")
    disable_parser = subparsers.add_parser(
        "disable-case", help="disable a customer case without deleting it"
    )
    disable_parser.add_argument("case_id")
    match_case_parser = subparsers.add_parser(
        "match-case", help="match one active customer case against the persistent index"
    )
    match_case_parser.add_argument("case_id")
    case_stats_parser = subparsers.add_parser(
        "case-stats", help="show persistent comparison, match, and copy totals"
    )
    case_stats_parser.add_argument("case_id")
    export_case_parser = subparsers.add_parser(
        "export-case", help="regenerate one case's metadata and reports"
    )
    export_case_parser.add_argument("case_id")
    subparsers.add_parser(
        "fingerprint-self-test",
        help="verify the shared canonical pHash/dHash/wHash/aHash/crop vector",
    )
    subparsers.add_parser(
        "email-test",
        help="send a simple SMTP test message without requiring a match",
    )
    subparsers.add_parser(
        "email-status",
        help="show durable match-email outbox counts",
    )
    subparsers.add_parser(
        "retry-emails",
        help="retry eligible pending and retryable match emails now",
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
    upgrade_parser = subparsers.add_parser(
        "upgrade-image-index",
        help="incrementally add compatible fingerprints to unchanged legacy B2 images",
    )
    upgrade_parser.add_argument("--limit", type=_positive_integer)
    upgrade_parser.add_argument("--dry-run", action="store_true")
    video_parser = subparsers.add_parser(
        "index-b2-videos", help="index changed B2 videos into the local database"
    )
    video_parser.add_argument("--limit", type=_positive_integer)
    video_parser.add_argument("--workers", type=_positive_integer)
    video_parser.add_argument("--dry-run", action="store_true")
    subparsers.add_parser(
        "video-index-stats", help="show the latest B2 video index-run stats"
    )
    video_upgrade_parser = subparsers.add_parser(
        "upgrade-video-index",
        help="incrementally add compatible wHash frame fingerprints to legacy videos",
    )
    video_upgrade_parser.add_argument("--limit", type=_positive_integer)
    video_upgrade_parser.add_argument("--dry-run", action="store_true")
    continuous_parser = subparsers.add_parser(
        "continuous-index",
        help="index historical B2 media, then poll for new or changed objects",
    )
    continuous_parser.add_argument(
        "--limit",
        type=_positive_integer,
        help="maximum changed images and videos per polling cycle",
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
    fingerprint_package: str | None = None,
    legacy: bool = False,
) -> int:
    """Run the provider-independent matching pass against the local index."""
    config.create_directories()
    package_path = (
        config.reference_fingerprints_path
        if fingerprint_package is None else config.project_root / fingerprint_package
    ).resolve(strict=False)
    if not legacy and package_path.is_file():
        try:
            imported = import_fingerprint_package(package_path, config.database_path)
            package_thresholds = PackageMatchThresholds.from_config(config)
            if phash_strong_max is not None:
                package_thresholds = replace(
                    package_thresholds, phash_strong_max=phash_strong_max
                )
            if phash_review_max is not None:
                package_thresholds = replace(
                    package_thresholds, phash_review_max=phash_review_max
                )
            summary = match_fingerprint_package(
                config.database_path, imported.package_id, package_thresholds
            )
        except (FingerprintPackageError, ValueError) as error:
            print(f"Fingerprint package search rejected: {error}")
            return 2
        print(f"Fingerprint package images: {summary.image_references}")
        print(f"Case ID: {imported.case_id}")
        print(f"Fingerprint package videos: {summary.video_references}")
        print(f"Archive images searched: {summary.archive_images}")
        print(f"Archive video frames searched: {summary.archive_video_frames}")
        print(f"Exact file matches: {summary.exact_matches}")
        print(f"Confident visual matches: {summary.confident_matches}")
        print(f"Review candidates: {summary.review_candidates}")
        print(f"References with no confident match: {summary.no_confident_matches}")
        return 130 if summary.interrupted else 0
    if fingerprint_package is not None and not package_path.is_file():
        print(f"Fingerprint package not found: {package_path}")
        return 2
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
    if summary.reference_summary_report is not None:
        print(f"Reference summary: {summary.reference_summary_report}")
    print(f"Total matches exported: {summary.total_matches}")
    return 0


def import_fingerprint_package_command(
    config: AppConfig, path_value: str | None
) -> int:
    path = (
        config.reference_fingerprints_path
        if path_value is None else (config.project_root / path_value).resolve(strict=False)
    )
    try:
        summary, processed = import_local_case(
            config, path, client=_case_client(config)
        )
    except (B2Error, FingerprintPackageError, ValueError) as error:
        print(f"Fingerprint package rejected: {error}")
        return 2
    print(f"Package ID: {summary.package_id}")
    print(f"Case ID: {summary.case_id}")
    print(f"Reference images imported: {summary.images}")
    print(f"Reference videos imported: {summary.videos}")
    print(f"Reference video frames imported: {summary.video_frames}")
    print(f"Unchanged package: {'Yes' if summary.unchanged else 'No'}")
    print(f"Archive objects compared: {processed.comparisons}")
    print(f"Case matches stored: {processed.new_matches}")
    print(f"Original media copied: {processed.copied_media}")
    print(f"Match emails sent: {processed.email_delivery.sent}")
    print(f"Case results: {processed.reports.result_dir}")
    return 0


def list_cases_command(config: AppConfig) -> int:
    cases = list_customer_cases(config.database_path)
    if not cases:
        print("No customer cases imported.")
        return 0
    for customer_case in cases:
        print(
            f"{customer_case['case_id']} | "
            f"active={'yes' if customer_case['active'] else 'no'} | "
            f"status={customer_case['status']} | "
            f"package={customer_case['package_filename']} | "
            f"sha256={customer_case['package_sha256']} | "
            f"images={customer_case['image_reference_count']} | "
            f"videos={customer_case['video_reference_count']} | "
            f"imported_at={customer_case['imported_at']}"
        )
    return 0


def set_case_active_command(
    config: AppConfig, case_id: str, *, active: bool
) -> int:
    normalized = case_id.strip().upper()
    if not set_customer_case_active(
        config.database_path, normalized, active=active
    ):
        print(f"Customer case not found: {normalized}")
        return 2
    print(f"Customer case {normalized} {'activated' if active else 'deactivated'}.")
    if active:
        try:
            processed = process_case(config, normalized, client=_case_client(config))
        except (B2Error, FingerprintPackageError, ValueError) as error:
            print(f"Customer case activation search failed: {error}")
            return 1
        print(f"Archive objects compared: {processed.comparisons}")
    return 0


def match_case_command(config: AppConfig, case_id: str) -> int:
    normalized = case_id.strip().upper()
    customer_case = get_customer_case(config.database_path, normalized)
    if customer_case is None:
        print(f"Customer case not found: {normalized}")
        return 2
    if not customer_case["active"]:
        print(f"Customer case is inactive: {normalized}")
        return 2
    try:
        processed = process_case(
            config, normalized, client=_case_client(config)
        )
    except (B2Error, FingerprintPackageError, ValueError) as error:
        print(f"Customer case search rejected: {error}")
        return 2
    print(f"Case ID: {normalized}")
    print(f"Archive objects compared: {processed.comparisons}")
    print(f"New result rows: {processed.new_matches}")
    print(f"Original media copied: {processed.copied_media}")
    print(f"Total current matches: {processed.reports.total_matches}")
    print(f"Match emails sent: {processed.email_delivery.sent}")
    return (
        130
        if processed.match_run is not None and processed.match_run.interrupted
        else 0
    )


def case_stats_command(config: AppConfig, case_id: str) -> int:
    stats = case_stats(config.database_path, case_id)
    if stats is None:
        print(f"Customer case not found: {case_id.strip().upper()}")
        return 2
    print(f"Case ID: {stats['case_id']}")
    print(f"Status: {stats['status']}")
    print(f"Active: {'Yes' if stats['active'] else 'No'}")
    print(f"Archive comparisons: {stats['comparisons']}")
    print(f"Current matches: {stats['matches']}")
    print(f"Copied original media: {stats['copied_media']}")
    for category, count in sorted(stats["match_categories"].items()):
        print(f"{category}: {count}")
    return 0


def export_case_command(config: AppConfig, case_id: str) -> int:
    try:
        summary = export_case_results(
            config, case_id, client=_case_client(config)
        )
    except (B2Error, ValueError) as error:
        print(f"Case export failed: {error}")
        return 2
    print(f"Case ID: {summary.case_id}")
    print(f"Detailed matches: {summary.detailed_report}")
    print(f"Channel summary: {summary.channel_summary_report}")
    print(f"Reference summary: {summary.reference_summary_report}")
    print(f"Match summary: {summary.match_summary_report}")
    print(f"Run summary: {summary.run_summary_report}")
    print(f"Metadata files: {summary.metadata_files}")
    return 0


def _case_client(config: AppConfig):
    return create_s3_client(config) if config.b2_configured else None


def fingerprint_self_test_command() -> int:
    result = run_fingerprint_self_test()
    if result.passed:
        print("FINGERPRINT SELF TEST PASSED")
        print(f"Checks completed: {len(result.checks)}")
        return 0
    print("FINGERPRINT SELF TEST FAILED")
    print(result.error)
    return 1


def email_test_command(config: AppConfig) -> int:
    """Send a credential-safe, match-independent SMTP test."""
    try:
        sent = send_test_email(config)
    except (EmailConfigurationError, RetryableEmailError, PermanentEmailError) as error:
        print(f"Email test failed: {error}")
        return 1
    except Exception:
        print(
            "Email test failed because of an unexpected local error; "
            "SMTP credentials were not displayed."
        )
        return 1
    print(f"Test email accepted by SMTP provider: {sent}")
    return 0


def email_status_command(config: AppConfig) -> int:
    """Print outbox totals without contacting B2 or SMTP."""
    summary = get_email_status(config.database_path)
    print(f"Pending: {summary.pending}")
    print(f"Sending: {summary.sending}")
    print(f"Sent: {summary.sent}")
    print(f"Retryable failures: {summary.retryable_failures}")
    print(f"Permanent failures: {summary.permanent_failures}")
    return 0


def retry_emails_command(config: AppConfig) -> int:
    """Immediately retry every eligible pending/retryable outbox row."""
    try:
        summary = process_email_outbox(
            config, client=_case_client(config), force=True
        )
    except B2Error as error:
        print(f"Email retry could not prepare matched media: {error}")
        return 1
    except Exception:
        print(
            "Email retry failed because of an unexpected local error; "
            "credentials were not displayed and the outbox was preserved."
        )
        return 1
    if summary.configuration_error is not None:
        print(f"Email retry not started: {summary.configuration_error}")
        return 2
    print(f"Attempted: {summary.attempted}")
    print(f"Sent: {summary.sent}")
    print(f"Retryable failures: {summary.retryable_failures}")
    print(f"Permanent failures: {summary.permanent_failures}")
    print(f"Skipped: {summary.skipped}")
    return 1 if summary.retryable_failures or summary.permanent_failures else 0


def upgrade_index_command(
    config: AppConfig, *, media_type: str, limit: int | None, dry_run: bool
) -> int:
    try:
        summary = (
            upgrade_image_index(config, limit=limit, dry_run=dry_run)
            if media_type == "image"
            else upgrade_video_index(config, limit=limit, dry_run=dry_run)
        )
    except (B2Error, FingerprintPackageError, ValueError) as error:
        print(f"Fingerprint index upgrade failed: {error}")
        return 1
    for item in summary.would_process:
        print(f"Would upgrade: {item.key} ({item.size} bytes)")
    print(f"B2 objects scanned: {summary.scanned}")
    print(f"Eligible unchanged {media_type} objects: {summary.eligible}")
    print(f"Upgraded: {summary.upgraded}")
    print(f"Already complete: {summary.skipped_unchanged}")
    print(f"Errors: {summary.errors}")
    print(f"Bytes processed: {summary.bytes_processed}")
    return 130 if summary.interrupted else 0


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
    print(f"Objects discovered: {summary.objects_scanned}")
    print(f"Total image objects seen: {summary.total_seen}")
    print(f"Indexed: {summary.indexed}")
    print(f"Skipped unchanged: {summary.skipped_unchanged}")
    print(f"Objects already indexed: {summary.skipped_unchanged}")
    print(f"New images indexed: {summary.indexed}")
    print(f"Errors: {summary.errors}")
    print(f"Bytes processed: {summary.bytes_processed}")
    print(f"GB downloaded: {summary.bytes_processed / (1024 ** 3):.6f}")
    print(f"Elapsed time: {summary.elapsed_seconds:.2f} seconds")
    print(f"Images/sec: {summary.images_per_second:.2f}")
    print(f"Fingerprint schema version: {FINGERPRINT_SCHEMA_VERSION}")
    print(f"Normalization version: {NORMALIZATION_VERSION}")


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
    except (B2Error, FingerprintPackageError, ValueError) as error:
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
    print(f"Objects already indexed: {stats['skipped_unchanged']}")
    print(f"Objects discovered: {stats['objects_scanned']}")
    print(f"New images indexed: {stats['indexed']}")
    print(f"Errors: {stats['errors']}")
    print(f"Bytes processed: {stats['bytes_processed']}")
    print(f"GB downloaded: {int(stats['bytes_processed']) / (1024 ** 3):.6f}")
    print(f"Elapsed time: {elapsed:.2f} seconds")
    print(f"Images/sec: {rate:.2f}")
    print(f"Dry run: {'Yes' if stats['dry_run'] else 'No'}")
    print(f"Interrupted: {'Yes' if stats['interrupted'] else 'No'}")
    print(f"Fatal error: {stats['fatal_error'] or 'None'}")
    print(f"Scan complete: {'Yes' if stats['scan_complete'] else 'No'}")
    print(f"Fingerprint schema version: {FINGERPRINT_SCHEMA_VERSION}")
    print(f"Normalization version: {NORMALIZATION_VERSION}")


def _print_b2_video_index_summary(summary: B2VideoIndexSummary) -> None:
    print(f"B2 objects scanned: {summary.objects_scanned}")
    print(f"Total video objects seen: {summary.total_seen}")
    print(f"B2 videos indexed: {summary.indexed}")
    print(f"New videos indexed: {summary.indexed}")
    print(f"Skipped unchanged videos: {summary.skipped_unchanged}")
    print(f"Objects already indexed: {summary.skipped_unchanged}")
    print(f"Failures: {summary.errors}")
    print(f"B2 MB downloaded: {summary.megabytes_downloaded:.2f}")
    print(f"GB downloaded: {summary.bytes_processed / (1024 ** 3):.6f}")
    print(f"Video decode/frame extraction time: {summary.decode_seconds:.2f} seconds")
    print(f"Elapsed time: {summary.elapsed_seconds:.2f} seconds")
    print(f"Video rate: {summary.videos_per_second:.2f} videos/sec")
    print(f"Fingerprint schema version: {FINGERPRINT_SCHEMA_VERSION}")
    print(f"Normalization version: {NORMALIZATION_VERSION}")


def index_b2_videos_command(
    config: AppConfig, *, limit: int | None, workers: int | None, dry_run: bool
) -> int:
    try:
        summary = index_b2_videos(
            config, limit=limit, workers=workers, dry_run=dry_run
        )
    except (B2Error, FingerprintPackageError, ValueError) as error:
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
    print(f"Fatal error: {stats['fatal_error'] or 'None'}")
    print(f"Scan complete: {'Yes' if stats['scan_complete'] else 'No'}")
    print(f"Fingerprint schema version: {FINGERPRINT_SCHEMA_VERSION}")
    print(f"Normalization version: {NORMALIZATION_VERSION}")


def continuous_index_command(config: AppConfig, *, limit: int | None) -> int:
    """Run the persistent polling index until interrupted or a fatal B2 error."""

    stop_event = Event()

    def report(cycle: ContinuousCycleSummary) -> None:
        print(f"Continuous index cycle: {cycle.cycle_number}", flush=True)
        print(f"Objects discovered: {cycle.objects_discovered}", flush=True)
        print(
            f"Objects already indexed: {cycle.objects_already_indexed}",
            flush=True,
        )
        print(f"New images indexed: {cycle.new_images_indexed}", flush=True)
        print(f"New videos indexed: {cycle.new_videos_indexed}", flush=True)
        print(f"GB downloaded: {cycle.gigabytes_downloaded:.6f}", flush=True)
        print(f"Failures: {cycle.failures}", flush=True)
        if cycle.case_inbox is not None:
            print(
                "Case packages: "
                f"imported={cycle.case_inbox.imported_packages}, "
                f"unchanged={cycle.case_inbox.unchanged_packages}, "
                f"rejected={cycle.case_inbox.rejected_packages}",
                flush=True,
            )
        print(
            f"Active cases processed: {len(cycle.case_processing)}",
            flush=True,
        )
        print(
            "Match email delivery: "
            f"attempted={cycle.email_delivery.attempted}, "
            f"sent={cycle.email_delivery.sent}, "
            f"retryable_failures={cycle.email_delivery.retryable_failures}, "
            f"permanent_failures={cycle.email_delivery.permanent_failures}",
            flush=True,
        )
        print(f"Current rate: {cycle.objects_per_second:.2f} objects/sec", flush=True)
        print(f"Fingerprint schema version: {FINGERPRINT_SCHEMA_VERSION}", flush=True)
        print(f"Normalization version: {NORMALIZATION_VERSION}", flush=True)

    try:
        with _graceful_shutdown_signals(stop_event):
            summary = continuous_index(
                config,
                limit=limit,
                stop_event=stop_event,
                cycle_callback=report,
            )
    except KeyboardInterrupt:
        stop_event.set()
        print("Continuous indexing interrupted; completed rows were preserved.")
        return 130
    except (B2Error, FingerprintPackageError, ValueError) as error:
        print(f"Continuous B2 indexing failed: {error}")
        return 1
    if summary.fatal_error is not None:
        print(f"Continuous B2 indexing stopped: {summary.fatal_error}")
        return 1
    return 130 if summary.interrupted else 0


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

    if args.command in ("import-fingerprint-package", "import-case"):
        return import_fingerprint_package_command(config, args.path)

    if args.command in ("cases", "list-cases"):
        return list_cases_command(config)

    if args.command in ("activate-case", "enable-case"):
        return set_case_active_command(config, args.case_id, active=True)

    if args.command in ("deactivate-case", "disable-case"):
        return set_case_active_command(config, args.case_id, active=False)

    if args.command == "match-case":
        return match_case_command(config, args.case_id)

    if args.command == "case-stats":
        return case_stats_command(config, args.case_id)

    if args.command == "export-case":
        return export_case_command(config, args.case_id)

    if args.command == "fingerprint-self-test":
        return fingerprint_self_test_command()

    if args.command == "email-test":
        return email_test_command(config)

    if args.command == "email-status":
        return email_status_command(config)

    if args.command == "retry-emails":
        return retry_emails_command(config)

    if args.command == "match":
        return match_images(
            config,
            phash_strong_max=args.phash_strong_max,
            phash_review_max=args.phash_review_max,
            fingerprint_package=args.fingerprint_package,
            legacy=args.legacy,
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

    if args.command == "upgrade-image-index":
        return upgrade_index_command(
            config, media_type="image", limit=args.limit, dry_run=args.dry_run
        )

    if args.command == "index-b2-videos":
        return index_b2_videos_command(
            config, limit=args.limit, workers=args.workers, dry_run=args.dry_run
        )

    if args.command == "video-index-stats":
        print_video_index_stats(config)
        return 0

    if args.command == "upgrade-video-index":
        return upgrade_index_command(
            config, media_type="video", limit=args.limit, dry_run=args.dry_run
        )

    if args.command == "continuous-index":
        return continuous_index_command(config, limit=args.limit)

    if args.command == "run-all":
        return run_all_command(config, workers=args.workers)

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
