"""Reliable end-to-end orchestration for the image-only pipeline."""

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
from app.config import AppConfig
from app.database import get_reference_stats, open_database
from app.matcher import MatchProgress, MatchRunSummary, MatchThresholds, match_database
from app.reference_indexer import ReferenceIndexSummary, index_reference_images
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
            thresholds = MatchThresholds(
                phash_strong_max=config.phash_strong_max,
                phash_review_max=config.phash_review_max,
            )
        except (B2Error, ValueError) as error:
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
                "Videos indexed: 0 (image-only pipeline) | "
                f"Skipped unchanged objects: {progress.skipped_unchanged} | "
                f"Failures: {progress.errors} | "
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

        _emit("Generating match reports...", logger, output)
        report_summary = export_match_reports(config.database_path, config.report_dir)
        elapsed = time.perf_counter() - started
        similarity_candidates = (
            match_summary.strong_candidates + match_summary.review_candidates
        )
        total_errors = reference_summary.failed + b2_summary.errors

        final_lines = (
            "Run complete.",
            f"B2 objects scanned: {b2_summary.objects_scanned}",
            f"Images indexed: {b2_summary.indexed}",
            "Videos indexed: 0 (current pipeline is image-only)",
            f"Images skipped: {b2_summary.skipped_unchanged}",
            f"Skipped unchanged objects: {b2_summary.skipped_unchanged}",
            f"Errors: {total_errors}",
            f"Failures: {total_errors}",
            f"Reference images: {reference_count}",
            f"Exact matches: {match_summary.exact_matches}",
            f"Similarity candidates: {similarity_candidates}",
            f"Perceptual matches: {similarity_candidates}",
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
        )
