"""Continuous, resumable B2 image and video fingerprint indexing."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Event
from typing import Any

from app.b2_client import create_s3_client
from app.b2_indexer import B2IndexSummary, index_b2_images
from app.b2_video_indexer import B2VideoIndexSummary, index_b2_videos
from app.config import AppConfig
from app.case_service import (
    CaseInboxSummary,
    CaseProcessingSummary,
    poll_case_inbox,
    process_all_active_cases,
)
from app.database import open_database
from app.email_notifications import EmailDeliverySummary, process_email_outbox
from app.fingerprint_package import load_fingerprint_package, validate_runtime_compatibility
from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    NORMALIZATION_VERSION,
    serialized_algorithm_metadata,
)


@dataclass(frozen=True, slots=True)
class ContinuousCycleSummary:
    cycle_number: int
    objects_discovered: int
    objects_already_indexed: int
    new_images_indexed: int
    new_videos_indexed: int
    bytes_downloaded: int
    failures: int
    elapsed_seconds: float
    image_summary: B2IndexSummary
    video_summary: B2VideoIndexSummary | None
    fatal_error: str | None = None
    case_inbox: CaseInboxSummary | None = None
    case_processing: tuple[CaseProcessingSummary, ...] = ()
    email_delivery: EmailDeliverySummary = EmailDeliverySummary()

    @property
    def gigabytes_downloaded(self) -> float:
        return self.bytes_downloaded / (1024 ** 3)

    @property
    def objects_per_second(self) -> float:
        processed = self.new_images_indexed + self.new_videos_indexed
        return processed / self.elapsed_seconds if self.elapsed_seconds > 0 else 0.0


@dataclass(frozen=True, slots=True)
class ContinuousIndexSummary:
    cycles_completed: int
    last_cycle: ContinuousCycleSummary | None
    interrupted: bool
    fatal_error: str | None = None


def _persist_cycle(
    config: AppConfig,
    cycle: ContinuousCycleSummary,
    *,
    started_at: str,
    finished_at: str,
) -> None:
    with open_database(config.database_path) as connection:
        connection.execute(
            """
            INSERT INTO continuous_index_cycles (
                started_at, finished_at, objects_discovered,
                objects_already_indexed, new_images_indexed,
                new_videos_indexed, bytes_downloaded, failures,
                elapsed_seconds, fingerprint_schema_version,
                normalization_version, algorithm_metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                started_at,
                finished_at,
                cycle.objects_discovered,
                cycle.objects_already_indexed,
                cycle.new_images_indexed,
                cycle.new_videos_indexed,
                cycle.bytes_downloaded,
                cycle.failures,
                cycle.elapsed_seconds,
                FINGERPRINT_SCHEMA_VERSION,
                NORMALIZATION_VERSION,
                serialized_algorithm_metadata(),
            ),
        )


def continuous_index(
    config: AppConfig,
    *,
    limit: int | None = None,
    client: Any | None = None,
    stop_event: Event | None = None,
    cycle_callback: Callable[[ContinuousCycleSummary], None] | None = None,
    max_cycles: int | None = None,
) -> ContinuousIndexSummary:
    """Run an initial historical scan, then poll for only new/changed objects."""

    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")
    if max_cycles is not None and max_cycles < 1:
        raise ValueError("max_cycles must be at least 1")
    validate_runtime_compatibility()
    if config.reference_fingerprints_path.is_file():
        load_fingerprint_package(config.reference_fingerprints_path)
    config.create_directories()
    shutdown = stop_event or Event()
    s3_client = client if client is not None else create_s3_client(config)
    cycle_number = 0
    last_cycle: ContinuousCycleSummary | None = None

    while not shutdown.is_set():
        cycle_number += 1
        started_at = datetime.now(timezone.utc).isoformat()
        started_timer = time.perf_counter()
        case_inbox = poll_case_inbox(
            config, client=s3_client, stop_event=shutdown
        )
        image_summary = index_b2_images(
            config,
            limit=limit,
            workers=config.image_workers,
            client=s3_client,
            stop_event=shutdown,
        )
        video_summary: B2VideoIndexSummary | None = None
        fatal_error = image_summary.fatal_error
        if fatal_error is None and not image_summary.interrupted and not shutdown.is_set():
            video_summary = index_b2_videos(
                config,
                limit=limit,
                workers=config.video_workers,
                client=s3_client,
                stop_event=shutdown,
            )
            fatal_error = video_summary.fatal_error

        case_processing: tuple[CaseProcessingSummary, ...] = ()
        if fatal_error is None and not shutdown.is_set():
            case_processing = process_all_active_cases(
                config, client=s3_client, stop_event=shutdown
            )
        email_delivery = EmailDeliverySummary()
        if (
            fatal_error is None
            and not shutdown.is_set()
            and config.match_email_enabled
        ):
            try:
                email_delivery = process_email_outbox(
                    config, client=s3_client, stop_event=shutdown
                )
            except Exception:
                email_delivery = EmailDeliverySummary(
                    configuration_error=(
                        "Email delivery encountered an unexpected local error; "
                        "the notification outbox was preserved."
                    )
                )

        elapsed_seconds = time.perf_counter() - started_timer
        video_objects = 0 if video_summary is None else video_summary.objects_scanned
        video_skipped = 0 if video_summary is None else video_summary.skipped_unchanged
        video_indexed = 0 if video_summary is None else video_summary.indexed
        video_bytes = 0 if video_summary is None else video_summary.bytes_processed
        video_errors = 0 if video_summary is None else video_summary.errors
        last_cycle = ContinuousCycleSummary(
            cycle_number=cycle_number,
            # Both indexers stream the same prefix. max() reports bucket objects
            # discovered without double-counting the two media-type passes.
            objects_discovered=max(image_summary.objects_scanned, video_objects),
            objects_already_indexed=(
                image_summary.skipped_unchanged + video_skipped
            ),
            new_images_indexed=image_summary.indexed,
            new_videos_indexed=video_indexed,
            bytes_downloaded=image_summary.bytes_processed + video_bytes,
            failures=image_summary.errors + video_errors,
            elapsed_seconds=elapsed_seconds,
            image_summary=image_summary,
            video_summary=video_summary,
            fatal_error=fatal_error,
            case_inbox=case_inbox,
            case_processing=case_processing,
            email_delivery=email_delivery,
        )
        finished_at = datetime.now(timezone.utc).isoformat()
        _persist_cycle(
            config,
            last_cycle,
            started_at=started_at,
            finished_at=finished_at,
        )
        if cycle_callback is not None:
            cycle_callback(last_cycle)

        interrupted = (
            shutdown.is_set()
            or image_summary.interrupted
            or (video_summary is not None and video_summary.interrupted)
        )
        if fatal_error is not None or interrupted:
            return ContinuousIndexSummary(
                cycles_completed=cycle_number,
                last_cycle=last_cycle,
                interrupted=interrupted,
                fatal_error=fatal_error,
            )
        if max_cycles is not None and cycle_number >= max_cycles:
            break
        shutdown.wait(config.b2_scan_interval_minutes * 60.0)

    return ContinuousIndexSummary(
        cycles_completed=cycle_number,
        last_cycle=last_cycle,
        interrupted=shutdown.is_set(),
    )
