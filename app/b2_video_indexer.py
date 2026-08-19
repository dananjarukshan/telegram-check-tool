"""Resumable, read-only Backblaze B2 video indexing."""

from __future__ import annotations

import tempfile
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from app.b2_client import (
    B2AuthenticationError, B2ConfigurationError, B2ConnectionError, B2Error,
    B2ObjectInfo, B2RequestError, create_s3_client, iter_archive_objects,
    raise_safe_b2_error, validate_b2_configuration,
)
from app.b2_indexer import (
    extract_message_id, format_last_modified, normalize_etag,
)
from app.config import AppConfig
from app.database import (
    ArchiveVideoRecord, VideoFrameRecord, finish_video_index_run,
    get_archive_video, open_database, start_video_index_run,
    upsert_archive_video,
)
from app.reference_video_indexer import SUPPORTED_VIDEO_EXTENSIONS
from app.video_processing import VideoAnalysis, analyze_video


MAX_ERROR_LENGTH = 200


@dataclass(frozen=True, slots=True)
class VideoObjectOutcome:
    record: ArchiveVideoRecord
    frames: tuple[VideoFrameRecord, ...]
    bytes_processed: int


@dataclass(frozen=True, slots=True)
class B2VideoIndexSummary:
    run_id: int
    objects_scanned: int
    total_seen: int
    indexed: int
    skipped_unchanged: int
    errors: int
    bytes_processed: int
    decode_seconds: float
    elapsed_seconds: float
    dry_run: bool
    interrupted: bool
    would_process: tuple[B2ObjectInfo, ...]
    fatal_error: str | None = None

    @property
    def videos_per_second(self) -> float:
        return self.indexed / self.elapsed_seconds if self.elapsed_seconds > 0 else 0.0

    @property
    def megabytes_downloaded(self) -> float:
        return self.bytes_processed / (1024 * 1024)


@dataclass(frozen=True, slots=True)
class B2VideoIndexProgress:
    objects_scanned: int
    eligible_videos: int
    indexed: int
    skipped_unchanged: int
    errors: int
    bytes_processed: int
    decode_seconds: float
    elapsed_seconds: float


def is_supported_video_key(object_key: str) -> bool:
    return PurePosixPath(object_key).suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS


def extract_video_channel_name(object_key: str) -> str | None:
    parts = PurePosixPath(object_key).parts
    for index in range(len(parts) - 1, 0, -1):
        if parts[index].casefold() == "videos":
            return parts[index - 1]
    return None


def is_unchanged_indexed_video(
    existing: Any, obj: B2ObjectInfo, frame_interval: float
) -> bool:
    return bool(
        existing is not None
        and str(existing["status"]).casefold() == "indexed"
        and normalize_etag(existing["etag"]) == normalize_etag(obj.etag)
        and normalize_etag(obj.etag) is not None
        and existing["file_size"] is not None
        and int(existing["file_size"]) == obj.size
        and float(existing["frame_interval"]) == frame_interval
    )


def _base_record(
    obj: B2ObjectInfo, frame_interval: float, *, status: str,
    error_message: str | None = None,
) -> ArchiveVideoRecord:
    return ArchiveVideoRecord(
        object_key=obj.key, channel_name=extract_video_channel_name(obj.key),
        message_id=extract_message_id(obj.key), file_size=obj.size,
        etag=normalize_etag(obj.etag),
        last_modified=format_last_modified(obj.last_modified), sha256=None,
        duration=None, width=None, height=None, codec_name=None,
        container_name=None, metadata_json=None, frame_interval=frame_interval,
        status=status, indexed_at=datetime.now(timezone.utc).isoformat(),
        error_message=error_message[:MAX_ERROR_LENGTH] if error_message else None,
    )


def _error_outcome(
    obj: B2ObjectInfo, frame_interval: float, message: str,
    *, bytes_processed: int = 0,
) -> VideoObjectOutcome:
    return VideoObjectOutcome(
        _base_record(obj, frame_interval, status="error", error_message=message),
        (), bytes_processed,
    )


def _download_and_analyze(
    config: AppConfig, client: Any, obj: B2ObjectInfo,
    analyzer: Callable[..., VideoAnalysis], stop_event: Event | None,
) -> VideoObjectOutcome:
    if config.b2_bucket_name is None:
        raise B2ConfigurationError("B2 configuration is incomplete; check the local connection settings.")
    temporary_path: Path | None = None
    download_complete = False
    try:
        with tempfile.NamedTemporaryFile(
            dir=config.temp_dir, prefix="b2_video_",
            suffix=PurePosixPath(obj.key).suffix.lower(), delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
        client.download_file(config.b2_bucket_name, obj.key, str(temporary_path))
        download_complete = True
        analysis = analyzer(
            temporary_path, config.video_frame_interval_sec,
            stop_event=stop_event,
        )
        if not analysis.frames:
            raise ValueError("no sampled frames were produced")
        probe = analysis.probe
        return VideoObjectOutcome(
            ArchiveVideoRecord(
                object_key=obj.key,
                channel_name=extract_video_channel_name(obj.key),
                message_id=extract_message_id(obj.key), file_size=obj.size,
                etag=normalize_etag(obj.etag),
                last_modified=format_last_modified(obj.last_modified),
                sha256=analysis.sha256, duration=probe.duration,
                width=probe.width, height=probe.height,
                codec_name=probe.codec_name,
                container_name=probe.container_name,
                metadata_json=probe.metadata_json,
                frame_interval=config.video_frame_interval_sec,
                status="indexed", indexed_at=datetime.now(timezone.utc).isoformat(),
                decode_seconds=analysis.decode_seconds,
            ),
            analysis.frames, analysis.file_size,
        )
    except (B2AuthenticationError, B2ConfigurationError, B2ConnectionError):
        raise
    except InterruptedError:
        raise
    except B2RequestError as error:
        return _error_outcome(obj, config.video_frame_interval_sec, str(error))
    except (BotoCoreError, ClientError) as error:
        try:
            raise_safe_b2_error(error)
        except (B2AuthenticationError, B2ConfigurationError, B2ConnectionError):
            raise
        except B2Error as safe_error:
            return _error_outcome(obj, config.video_frame_interval_sec, str(safe_error))
    except Exception:
        message = (
            "Video probing, decoding, or hashing failed."
            if download_complete else "Object download failed."
        )
        return _error_outcome(
            obj, config.video_frame_interval_sec, message,
            bytes_processed=obj.size if download_complete else 0,
        )
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def index_b2_videos(
    config: AppConfig, *, limit: int | None = None, workers: int | None = None,
    dry_run: bool = False, client: Any | None = None,
    stop_event: Event | None = None,
    progress_callback: Callable[[B2VideoIndexProgress], None] | None = None,
    progress_interval: int = 100,
    analyzer: Callable[..., VideoAnalysis] = analyze_video,
) -> B2VideoIndexSummary:
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")
    active_workers = config.video_workers if workers is None else workers
    if active_workers < 1:
        raise ValueError("workers must be at least 1")
    if progress_interval < 1:
        raise ValueError("progress_interval must be at least 1")
    validate_b2_configuration(config)
    config.create_directories()
    started_at = datetime.now(timezone.utc).isoformat()
    started_timer = time.perf_counter()
    counters = {
        "objects_scanned": 0, "total_seen": 0, "indexed": 0,
        "skipped": 0, "errors": 0, "bytes": 0,
    }
    decode_seconds = 0.0
    candidates = 0
    interrupted = False
    fatal_error: str | None = None
    would_process: list[B2ObjectInfo] = []
    pending: dict[Future[VideoObjectOutcome], B2ObjectInfo] = {}
    executor: ThreadPoolExecutor | None = None

    def stopped() -> bool:
        return stop_event is not None and stop_event.is_set()

    def emit(force: bool = False) -> None:
        if progress_callback is None:
            return
        if not force and counters["objects_scanned"] % progress_interval:
            return
        try:
            progress_callback(B2VideoIndexProgress(
                objects_scanned=counters["objects_scanned"],
                eligible_videos=counters["total_seen"], indexed=counters["indexed"],
                skipped_unchanged=counters["skipped"], errors=counters["errors"],
                bytes_processed=counters["bytes"], decode_seconds=decode_seconds,
                elapsed_seconds=time.perf_counter() - started_timer,
            ))
        except Exception:
            return

    with open_database(config.database_path) as connection:
        run_id = start_video_index_run(connection, started_at=started_at, dry_run=dry_run)
        connection.commit()

        def persist(block: bool) -> None:
            nonlocal decode_seconds, fatal_error, interrupted
            if not pending:
                return
            completed = wait(tuple(pending), return_when=FIRST_COMPLETED)[0] if block else {
                future for future in pending if future.done()
            }
            for future in completed:
                obj = pending.pop(future)
                if future.cancelled():
                    continue
                try:
                    outcome = future.result()
                except InterruptedError:
                    interrupted = True
                    continue
                except (B2AuthenticationError, B2ConfigurationError, B2ConnectionError) as error:
                    fatal_error = str(error)
                    continue
                except Exception:
                    outcome = _error_outcome(
                        obj, config.video_frame_interval_sec,
                        "Object download or video processing failed.",
                    )
                upsert_archive_video(connection, outcome.record, outcome.frames)
                connection.commit()
                counters["bytes"] += outcome.bytes_processed
                decode_seconds += outcome.record.decode_seconds
                if outcome.record.status == "indexed":
                    counters["indexed"] += 1
                else:
                    counters["errors"] += 1

        try:
            s3_client = client if client is not None else create_s3_client(config)
            if not dry_run:
                executor = ThreadPoolExecutor(
                    max_workers=active_workers, thread_name_prefix="b2-video-indexer"
                )
            for obj in iter_archive_objects(config, client=s3_client):
                if stopped():
                    interrupted = True
                    break
                counters["objects_scanned"] += 1
                if not is_supported_video_key(obj.key):
                    emit()
                    continue
                counters["total_seen"] += 1
                existing = get_archive_video(connection, obj.key)
                if is_unchanged_indexed_video(
                    existing, obj, config.video_frame_interval_sec
                ):
                    counters["skipped"] += 1
                    emit()
                    continue
                if limit is not None and candidates >= limit:
                    break
                candidates += 1
                if dry_run:
                    would_process.append(obj)
                    emit()
                    continue
                assert executor is not None
                future = executor.submit(
                    _download_and_analyze, config, s3_client, obj, analyzer, stop_event
                )
                pending[future] = obj
                if len(pending) >= active_workers:
                    persist(True)
                    if fatal_error is not None or interrupted:
                        break
                emit()
            while pending and fatal_error is None and not interrupted:
                if stopped():
                    interrupted = True
                    break
                persist(True)
        except KeyboardInterrupt:
            interrupted = True
        except B2Error as error:
            fatal_error = str(error)
        finally:
            if executor is not None:
                for future in pending:
                    future.cancel()
                executor.shutdown(wait=True, cancel_futures=True)
                persist(False)
            elapsed_seconds = time.perf_counter() - started_timer
            emit(True)
            finish_video_index_run(
                connection, run_id=run_id,
                finished_at=datetime.now(timezone.utc).isoformat(),
                interrupted=interrupted, objects_scanned=counters["objects_scanned"],
                total_seen=counters["total_seen"], indexed=counters["indexed"],
                skipped_unchanged=counters["skipped"], errors=counters["errors"],
                bytes_processed=counters["bytes"], decode_seconds=decode_seconds,
                elapsed_seconds=elapsed_seconds,
            )
            connection.commit()
    return B2VideoIndexSummary(
        run_id=run_id, objects_scanned=counters["objects_scanned"],
        total_seen=counters["total_seen"], indexed=counters["indexed"],
        skipped_unchanged=counters["skipped"], errors=counters["errors"],
        bytes_processed=counters["bytes"], decode_seconds=decode_seconds,
        elapsed_seconds=elapsed_seconds, dry_run=dry_run,
        interrupted=interrupted, would_process=tuple(would_process),
        fatal_error=fatal_error,
    )
