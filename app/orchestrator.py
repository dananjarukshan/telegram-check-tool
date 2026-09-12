"""Reliable end-to-end orchestration for the image and video pipeline."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Event
from typing import Any

from app.b2_client import B2Error, create_s3_client, validate_b2_configuration
from app.b2_indexer import B2IndexProgress, B2IndexSummary, index_b2_images
from app.b2_video_indexer import B2VideoIndexProgress, B2VideoIndexSummary, index_b2_videos
from app.config import AppConfig
from app.case_service import (
    CaseInboxSummary,
    CaseProcessingSummary,
    poll_case_inbox,
    process_all_active_cases,
)
from app.database import get_reference_stats, open_database
from app.matcher import MatchProgress, MatchRunSummary, MatchThresholds, match_database
from app.extended_matcher import ExtendedMatchSummary, match_extended_database
from app.hash_reference_importer import HashReferenceImportSummary, import_hash_references
from app.fingerprint_package import (
    FingerprintPackageError,
    import_fingerprint_package,
    load_fingerprint_package,
)
from app.package_matcher import (
    PackageMatchSummary,
    PackageMatchThresholds,
    match_fingerprint_package,
)
from app.reference_indexer import ReferenceIndexSummary, index_reference_images
from app.reference_video_indexer import ReferenceVideoIndexSummary, index_reference_videos
from app.reporting import ReportExportSummary, export_match_reports


LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3
PROGRESS_INTERVAL = 500
MATCH_PROGRESS_INTERVAL = 10_000


@dataclass(frozen=True, slots=True)
class RunAllSummary:
    """Outcome of a completed, interrupted, or failed orchestration run."""

    reference_index: ReferenceIndexSummary | None
    b2_index: B2IndexSummary | None
    matches: MatchRunSummary | None
    reports: ReportExportSummary | None
    reference_images: int
    elapsed_seconds: float
    interrupted: bool = False
    fatal_error: str | None = None
    hash_references: HashReferenceImportSummary | None = None
    reference_videos: ReferenceVideoIndexSummary | None = None
    b2_videos: B2VideoIndexSummary | None = None
    extended_matches: ExtendedMatchSummary | None = None
    package_matches: PackageMatchSummary | None = None
    case_inbox: CaseInboxSummary | None = None
    case_processing: tuple[CaseProcessingSummary, ...] = ()

    @property
    def succeeded(self) -> bool:
        return not self.interrupted and self.fatal_error is None


@contextmanager
def rotating_run_logger(log_dir: str | Path) -> Iterator[logging.Logger]:
    """Yield an isolated rotating logger and close its file handle afterward."""
    directory = Path(log_dir)
    directory.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("telegram_check_tool.run_all")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = RotatingFileHandler(
        directory / "run.log",
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    )
    logger.addHandler(handler)
    try:
        yield logger
    finally:
        logger.removeHandler(handler)
        handler.close()


def _emit(
    message: str,
    logger: logging.Logger,
    output: Callable[[str], None],
) -> None:
    output(message)
    logger.info(message)


def _reference_count(config: AppConfig) -> int:
    with open_database(config.database_path) as connection:
        return get_reference_stats(connection).total_images


def run_all_pipeline(
    config: AppConfig,
    *,
    workers: int | None = None,
    client: Any | None = None,
    stop_event: Event | None = None,
    output: Callable[[str], None] = print,
) -> RunAllSummary:
    """Run all stages in order using only read access to the archive provider."""
    started = time.perf_counter()
    shutdown_event = stop_event or Event()
    active_workers = config.b2_index_workers if workers is None else workers
    if active_workers < 1:
        raise ValueError("workers must be at least 1")

    config.create_directories()
    with rotating_run_logger(config.log_dir) as logger:
        try:
            validate_b2_configuration(config)
            if config.reference_fingerprints_path.is_file():
                load_fingerprint_package(config.reference_fingerprints_path)
            thresholds = MatchThresholds(
                phash_strong_max=config.phash_strong_max,
                phash_review_max=config.phash_review_max,
            )
        except (B2Error, FingerprintPackageError, ValueError) as error:
            message = str(error)
            _emit(f"Configuration validation failed: {message}", logger, output)
            return RunAllSummary(
                reference_index=None,
                b2_index=None,
                matches=None,
                reports=None,
                reference_images=0,
                elapsed_seconds=time.perf_counter() - started,
                fatal_error=message,
            )

        _emit("Configuration validated.", logger, output)
        _emit("Importing hash-only image references...", logger, output)
        hash_reference_summary = import_hash_references(
            config.reference_dir, config.database_path
        )
        _emit(
            "Hash-only references: "
            f"found={hash_reference_summary.found}, "
            f"imported={hash_reference_summary.imported}, "
            f"updated={hash_reference_summary.updated}, "
            f"skipped={hash_reference_summary.skipped}, "
            f"invalid={hash_reference_summary.failed}",
            logger,
            output,
        )
        _emit("Hashing reference images...", logger, output)
        reference_summary = index_reference_images(
            config.reference_dir,
            config.database_path,
            stop_event=shutdown_event,
        )
        _emit(
            "Reference images: "
            f"found={reference_summary.found}, "
            f"indexed={reference_summary.indexed}, "
            f"skipped={reference_summary.skipped}, "
            f"errors={reference_summary.failed}",
            logger,
            output,
        )
        reference_count = _reference_count(config)
        if reference_summary.interrupted or shutdown_event.is_set():
            _emit(
                "Run interrupted during reference indexing; completed rows were preserved.",
                logger,
                output,
            )
            return RunAllSummary(
                reference_index=reference_summary,
                b2_index=None,
                matches=None,
                reports=None,
                reference_images=reference_count,
                elapsed_seconds=time.perf_counter() - started,
                interrupted=True,
                hash_references=hash_reference_summary,
            )

        _emit("Indexing reference videos...", logger, output)
        reference_video_summary = index_reference_videos(
            config.reference_dir,
            config.database_path,
            frame_interval=config.video_frame_interval_sec,
            stop_event=shutdown_event,
        )
        _emit(
            "Reference videos: "
            f"found={reference_video_summary.found}, "
            f"indexed={reference_video_summary.indexed}, "
            f"skipped={reference_video_summary.skipped}, "
            f"frames={reference_video_summary.frames_indexed}, "
            f"failures={reference_video_summary.failed}, "
            f"decode_seconds={reference_video_summary.decode_seconds:.2f}",
            logger,
            output,
        )
        if reference_video_summary.interrupted or shutdown_event.is_set():
            _emit(
                "Run interrupted during reference video indexing; completed rows were preserved.",
                logger,
                output,
            )
            return RunAllSummary(
                reference_index=reference_summary, b2_index=None, matches=None,
                reports=None, reference_images=reference_count,
                elapsed_seconds=time.perf_counter() - started, interrupted=True,
                hash_references=hash_reference_summary,
                reference_videos=reference_video_summary,
            )

        _emit("Initializing read-only B2 client...", logger, output)
        try:
            s3_client = client if client is not None else create_s3_client(config)
        except B2Error as error:
            message = str(error)
            _emit(f"B2 connection failed: {message}", logger, output)
            return RunAllSummary(
                reference_index=reference_summary,
                b2_index=None,
                matches=None,
                reports=None,
                reference_images=reference_count,
                elapsed_seconds=time.perf_counter() - started,
                fatal_error=message,
            )
        _emit("B2 client initialized; scanning eligible images...", logger, output)

        def show_progress(progress: B2IndexProgress) -> None:
            _emit(
                "Progress: "
                f"Archive objects scanned: {progress.objects_scanned} | "
                f"Eligible images: {progress.eligible_images} | "
                f"Images indexed: {progress.indexed} | "
                f"Skipped unchanged objects: {progress.skipped_unchanged} | "
                f"Failures: {progress.errors} | "
                f"GB downloaded: {progress.bytes_processed / (1024 ** 3):.6f} | "
                f"Current processing rate: {progress.images_per_second:.2f} images/sec | "
                f"Elapsed time: {progress.elapsed_seconds:.2f} seconds",
                logger,
                output,
            )

        b2_summary = index_b2_images(
            config,
            workers=active_workers,
            client=s3_client,
            stop_event=shutdown_event,
            progress_callback=show_progress,
            progress_interval=PROGRESS_INTERVAL,
        )
        if b2_summary.fatal_error is not None:
            _emit(f"B2 indexing stopped: {b2_summary.fatal_error}", logger, output)
            return RunAllSummary(
                reference_index=reference_summary,
                b2_index=b2_summary,
                matches=None,
                reports=None,
                reference_images=reference_count,
                elapsed_seconds=time.perf_counter() - started,
                fatal_error=b2_summary.fatal_error,
            )
        if b2_summary.interrupted or shutdown_event.is_set():
            _emit(
                "Run interrupted during B2 indexing; completed rows were preserved.",
                logger,
                output,
            )
            return RunAllSummary(
                reference_index=reference_summary,
                b2_index=b2_summary,
                matches=None,
                reports=None,
                reference_images=reference_count,
                elapsed_seconds=time.perf_counter() - started,
                interrupted=True,
            )

        _emit("Scanning eligible B2 videos...", logger, output)

        def show_video_progress(progress: B2VideoIndexProgress) -> None:
            _emit(
                "Video progress: "
                f"B2 objects scanned: {progress.objects_scanned} | "
                f"Eligible videos: {progress.eligible_videos} | "
                f"B2 videos indexed: {progress.indexed} | "
                f"Skipped unchanged videos: {progress.skipped_unchanged} | "
                f"Failures: {progress.errors} | "
                f"B2 MB downloaded: {progress.bytes_processed / (1024 * 1024):.2f} | "
                f"Video decode/frame extraction time: {progress.decode_seconds:.2f} seconds",
                logger,
                output,
            )

        b2_video_summary = index_b2_videos(
            config,
            workers=config.video_workers,
            client=s3_client,
            stop_event=shutdown_event,
            progress_callback=show_video_progress,
        )
        if b2_video_summary.fatal_error is not None:
            _emit(
                f"B2 video indexing stopped: {b2_video_summary.fatal_error}",
                logger,
                output,
            )
            return RunAllSummary(
                reference_index=reference_summary, b2_index=b2_summary,
                matches=None, reports=None, reference_images=reference_count,
                elapsed_seconds=time.perf_counter() - started,
                fatal_error=b2_video_summary.fatal_error,
                hash_references=hash_reference_summary,
                reference_videos=reference_video_summary,
                b2_videos=b2_video_summary,
            )
        if b2_video_summary.interrupted or shutdown_event.is_set():
            _emit(
                "Run interrupted during B2 video indexing; completed rows were preserved.",
                logger,
                output,
            )
            return RunAllSummary(
                reference_index=reference_summary, b2_index=b2_summary,
                matches=None, reports=None, reference_images=reference_count,
                elapsed_seconds=time.perf_counter() - started, interrupted=True,
                hash_references=hash_reference_summary,
                reference_videos=reference_video_summary,
                b2_videos=b2_video_summary,
            )

        _emit("Checking the B2 customer-case inbox...", logger, output)
        case_inbox_summary = poll_case_inbox(
            config, client=s3_client, stop_event=shutdown_event
        )
        case_processing = process_all_active_cases(
            config, client=s3_client, stop_event=shutdown_event
        )
        _emit(
            "Customer cases: "
            f"packages_imported={case_inbox_summary.imported_packages}, "
            f"packages_unchanged={case_inbox_summary.unchanged_packages}, "
            f"packages_rejected={case_inbox_summary.rejected_packages}, "
            f"active_cases_processed={len(case_processing)}",
            logger,
            output,
        )

        _emit("Calculating exact and perceptual matches...", logger, output)

        def show_match_progress(progress: MatchProgress) -> None:
            _emit(
                "Matching progress: "
                f"References completed: {progress.references_completed}/"
                f"{progress.reference_count} | "
                f"Archive images: {progress.media_count} | "
                f"Comparisons: {progress.comparisons} | "
                f"Exact matches: {progress.exact_matches} | "
                f"Perceptual matches: {progress.perceptual_matches} | "
                f"Elapsed time: {progress.elapsed_seconds:.2f} seconds",
                logger,
                output,
            )

        match_summary = match_database(
            config.database_path,
            thresholds,
            stop_event=shutdown_event,
            progress_callback=show_match_progress,
            progress_interval=MATCH_PROGRESS_INTERVAL,
        )
        if match_summary.interrupted or shutdown_event.is_set():
            _emit(
                "Run interrupted during matching; the previous complete match set was preserved.",
                logger,
                output,
            )
            return RunAllSummary(
                reference_index=reference_summary,
                b2_index=b2_summary,
                matches=match_summary,
                reports=None,
                reference_images=reference_count,
                elapsed_seconds=time.perf_counter() - started,
                interrupted=True,
            )

        _emit("Calculating hash-only image and video matches...", logger, output)
        extended_match_summary = match_extended_database(
            config.database_path,
            thresholds,
            video_phash_max=config.video_frame_phash_max,
            video_min_ordered_frames=config.video_min_ordered_frames,
            video_min_match_ratio=config.video_min_match_ratio,
            stop_event=shutdown_event,
        )
        if extended_match_summary.interrupted or shutdown_event.is_set():
            _emit(
                "Run interrupted during extended matching; the previous complete extended match set was preserved.",
                logger,
                output,
            )
            return RunAllSummary(
                reference_index=reference_summary, b2_index=b2_summary,
                matches=match_summary, reports=None,
                reference_images=reference_count,
                elapsed_seconds=time.perf_counter() - started, interrupted=True,
                hash_references=hash_reference_summary,
                reference_videos=reference_video_summary,
                b2_videos=b2_video_summary,
                extended_matches=extended_match_summary,
            )

        package_match_summary: PackageMatchSummary | None = None
        if config.reference_fingerprints_path.is_file():
            _emit(
                "Validating and matching reference_fingerprints.json...",
                logger,
                output,
            )
            try:
                imported_package = import_fingerprint_package(
                    config.reference_fingerprints_path, config.database_path
                )
                package_match_summary = match_fingerprint_package(
                    config.database_path,
                    imported_package.package_id,
                    PackageMatchThresholds.from_config(config),
                    stop_event=shutdown_event,
                )
            except (FingerprintPackageError, ValueError) as error:
                message = str(error)
                _emit(f"Fingerprint package search rejected: {message}", logger, output)
                return RunAllSummary(
                    reference_index=reference_summary, b2_index=b2_summary,
                    matches=match_summary, reports=None,
                    reference_images=reference_count,
                    elapsed_seconds=time.perf_counter() - started,
                    fatal_error=message, hash_references=hash_reference_summary,
                    reference_videos=reference_video_summary,
                    b2_videos=b2_video_summary,
                    extended_matches=extended_match_summary,
                )
            if package_match_summary.interrupted or shutdown_event.is_set():
                _emit(
                    "Run interrupted during package matching; completed reference checkpoints were preserved.",
                    logger,
                    output,
                )
                return RunAllSummary(
                    reference_index=reference_summary, b2_index=b2_summary,
                    matches=match_summary, reports=None,
                    reference_images=reference_count,
                    elapsed_seconds=time.perf_counter() - started,
                    interrupted=True, hash_references=hash_reference_summary,
                    reference_videos=reference_video_summary,
                    b2_videos=b2_video_summary,
                    extended_matches=extended_match_summary,
                    package_matches=package_match_summary,
                )

        _emit("Generating match reports...", logger, output)
        report_summary = export_match_reports(config.database_path, config.report_dir)
        elapsed = time.perf_counter() - started
        similarity_candidates = (
            match_summary.strong_candidates + match_summary.review_candidates
        )
        total_errors = (
            hash_reference_summary.failed + reference_summary.failed
            + reference_video_summary.failed + b2_summary.errors
            + b2_video_summary.errors
        )

        final_lines = (
            "Run complete.",
            f"B2 objects scanned: {b2_summary.objects_scanned}",
            f"Images indexed: {b2_summary.indexed}",
            f"B2 videos indexed: {b2_video_summary.indexed}",
            f"Skipped unchanged videos: {b2_video_summary.skipped_unchanged}",
            f"Image rate: {b2_summary.images_per_second:.2f} images/sec",
            f"Video rate: {b2_video_summary.videos_per_second:.2f} videos/sec",
            f"B2 MB downloaded: {(b2_summary.bytes_processed + b2_video_summary.bytes_processed) / (1024 * 1024):.2f}",
            f"Video decode/frame extraction time: {b2_video_summary.decode_seconds + reference_video_summary.decode_seconds:.2f} seconds",
            f"Images skipped: {b2_summary.skipped_unchanged}",
            f"Skipped unchanged objects: {b2_summary.skipped_unchanged}",
            f"Errors: {total_errors}",
            f"Failures: {total_errors}",
            f"Reference images: {reference_count}",
            f"Exact matches: {match_summary.exact_matches}",
            f"Similarity candidates: {similarity_candidates}",
            f"Perceptual matches: {similarity_candidates}",
            f"Hash-only image candidates: {extended_match_summary.hash_image_matches}",
            f"Hash-only images found in videos: {extended_match_summary.hash_image_in_video_matches}",
            f"Exact video matches: {extended_match_summary.exact_video_matches}",
            f"Perceptual video matches: {extended_match_summary.perceptual_video_matches}",
            *(
                (
                    f"Package exact file matches: {package_match_summary.exact_matches}",
                    f"Package confident matches: {package_match_summary.confident_matches}",
                    f"Package review candidates: {package_match_summary.review_candidates}",
                    f"Package references with no confident match: {package_match_summary.no_confident_matches}",
                )
                if package_match_summary is not None else ()
            ),
            f"Channels containing matches: {report_summary.channels_with_matches}",
            f"Detailed report: {report_summary.detailed_report}",
            f"Channel summary report: {report_summary.channel_summary_report}",
            f"Run summary report: {report_summary.run_summary_report}",
            f"Elapsed time: {elapsed:.2f} seconds",
        )
        for line in final_lines:
            _emit(line, logger, output)

        return RunAllSummary(
            reference_index=reference_summary,
            b2_index=b2_summary,
            matches=match_summary,
            reports=report_summary,
            reference_images=reference_count,
            elapsed_seconds=elapsed,
            hash_references=hash_reference_summary,
            reference_videos=reference_video_summary,
            b2_videos=b2_video_summary,
            extended_matches=extended_match_summary,
            package_matches=package_match_summary,
            case_inbox=case_inbox_summary,
            case_processing=case_processing,
        )
