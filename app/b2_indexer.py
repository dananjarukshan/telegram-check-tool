"""Resumable, read-only indexing of image objects from Backblaze B2."""

from __future__ import annotations

import json
import re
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
    B2AuthenticationError,
    B2ConfigurationError,
    B2ConnectionError,
    B2Error,
    B2ObjectInfo,
    B2RequestError,
    create_s3_client,
    iter_archive_objects,
    raise_safe_b2_error,
    validate_b2_configuration,
)
from app.config import AppConfig
from app.b2_metadata import B2TelegramMetadata, read_b2_telegram_metadata
from app.database import (
    MediaObjectRecord,
    finish_index_run,
    get_media_object,
    open_database,
    start_index_run,
    upsert_media_object,
)
from app.hashing import analyze_image
from app.reference_indexer import SUPPORTED_IMAGE_EXTENSIONS
from app.fingerprint_package import load_fingerprint_package, validate_runtime_compatibility
from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    NORMALIZATION_VERSION,
    serialized_algorithm_metadata,
)


MAX_ERROR_LENGTH = 200
MESSAGE_ID_PATTERN = re.compile(r"(?:^|_)message_(\d+)(?=_|$)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ObjectIndexOutcome:
    """One worker result ready for serialized SQLite persistence."""

    record: MediaObjectRecord
    bytes_processed: int


@dataclass(frozen=True, slots=True)
class B2IndexSummary:
    """Statistics from one completed, failed, dry-run, or interrupted scan."""

    run_id: int
    total_seen: int
    indexed: int
    skipped_unchanged: int
    errors: int
    bytes_processed: int
    elapsed_seconds: float
    dry_run: bool
    interrupted: bool
    would_process: tuple[B2ObjectInfo, ...]
    fatal_error: str | None = None
    objects_scanned: int = 0

    @property
    def images_per_second(self) -> float:
        if self.elapsed_seconds <= 0:
            return 0.0
        return self.indexed / self.elapsed_seconds


@dataclass(frozen=True, slots=True)
class B2IndexProgress:
    """Credential-free live counters emitted by the archive scanner."""

    objects_scanned: int
    eligible_images: int
    indexed: int
    skipped_unchanged: int
    errors: int
    elapsed_seconds: float
    bytes_processed: int

    @property
    def images_per_second(self) -> float:
        if self.elapsed_seconds <= 0:
            return 0.0
        return self.indexed / self.elapsed_seconds


def is_supported_image_key(object_key: str) -> bool:
    """Return whether an object key has a supported image extension."""
    return PurePosixPath(object_key).suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS


def extract_channel_name(object_key: str) -> str | None:
    """Extract the folder immediately before a `photos` path component."""
    parts = PurePosixPath(object_key).parts
    for index in range(len(parts) - 1, 0, -1):
        if parts[index].casefold() == "photos":
            return parts[index - 1]
    return None


def extract_message_id(object_key: str) -> int | None:
    """Extract a numeric Telegram message ID from a compatible filename."""
    match = MESSAGE_ID_PATTERN.search(PurePosixPath(object_key).stem)
    return int(match.group(1)) if match is not None else None


def normalize_etag(etag: str | None) -> str | None:
    """Normalize the quoted ETag representation returned by S3 APIs."""
    normalized = (etag or "").strip().strip('"').strip()
    return normalized or None


def format_last_modified(value: datetime | None) -> str | None:
    """Serialize B2 modification timestamps for SQLite."""
    return value.isoformat() if value is not None else None


def is_unchanged_indexed_object(existing: Any, obj: B2ObjectInfo) -> bool:
    """Check resumability metadata without downloading object content."""
    if existing is None or str(existing["status"]).casefold() != "indexed":
        return False
    stored_size = existing["file_size"]
    if stored_size is None or int(stored_size) != obj.size:
        return False
    current_version = (obj.version_id or "").strip() or None
    stored_version = (existing["object_version_id"] or "").strip() or None
    if current_version is not None:
        return current_version == stored_version
    current_etag = normalize_etag(obj.etag)
    if current_etag is not None:
        return current_etag == normalize_etag(existing["etag"])
    current_modified = format_last_modified(obj.last_modified)
    return current_modified is not None and current_modified == existing["last_modified"]


def has_current_fingerprint(existing: Any) -> bool:
    """Return whether a row is safe to reuse in the current compatibility index."""

    return bool(
        existing is not None
        and existing["fingerprint_upgrade_status"] == "complete"
        and existing["fingerprint_schema_version"] == FINGERPRINT_SCHEMA_VERSION
        and existing["normalization_version"] == NORMALIZATION_VERSION
        and existing["algorithm_metadata_json"] == serialized_algorithm_metadata()
    )


def _source_fields(
    obj: B2ObjectInfo, source: B2TelegramMetadata
) -> dict[str, str | int | None]:
    return {
        "channel_name": source.channel_title or extract_channel_name(obj.key),
        "channel_title": source.channel_title,
        "message_id": source.message_id,
        "object_version_id": source.object_version_id or obj.version_id,
        "telegram_entity_id": source.telegram_entity_id,
        "username": source.username,
        "source_link": source.source_link,
        "message_date": source.message_date,
        "message_link": source.message_link,
        "b2_metadata_json": source.b2_metadata_json,
    }


def _base_record(
    obj: B2ObjectInfo,
    *,
    status: str,
    indexed_at: str,
    error_message: str | None = None,
    source: B2TelegramMetadata | None = None,
) -> MediaObjectRecord:
    resolved_source = source or B2TelegramMetadata(
        object_version_id=obj.version_id,
        channel_title=extract_channel_name(obj.key),
        message_id=extract_message_id(obj.key),
    )
    return MediaObjectRecord(
        object_key=obj.key,
        file_size=obj.size,
        etag=normalize_etag(obj.etag),
        last_modified=format_last_modified(obj.last_modified),
        status=status,
        indexed_at=indexed_at,
        error_message=(error_message[:MAX_ERROR_LENGTH] if error_message else None),
        **_source_fields(obj, resolved_source),
    )


def _error_outcome(
    obj: B2ObjectInfo, message: str, *, bytes_processed: int = 0
) -> ObjectIndexOutcome:
    return ObjectIndexOutcome(
        record=_base_record(
            obj,
            status="error",
            indexed_at=datetime.now(timezone.utc).isoformat(),
            error_message=message,
        ),
        bytes_processed=bytes_processed,
    )


def _download_and_hash(
    config: AppConfig, client: Any, obj: B2ObjectInfo
) -> ObjectIndexOutcome:
    """Download one object to a unique temp path, hash it, and always clean up."""
    bucket_name = config.b2_bucket_name
    if bucket_name is None:
        raise B2ConfigurationError(
            "B2 configuration is incomplete; check the local connection settings."
        )

    config.temp_dir.mkdir(parents=True, exist_ok=True)
    suffix = PurePosixPath(obj.key).suffix.lower()
    temporary_path: Path | None = None
    download_complete = False
    source = B2TelegramMetadata(
        object_version_id=obj.version_id,
        channel_title=extract_channel_name(obj.key),
        message_id=extract_message_id(obj.key),
    )

    try:
        source = read_b2_telegram_metadata(
            client,
            bucket_name,
            obj,
            fallback_channel_title=extract_channel_name(obj.key),
            fallback_message_id=extract_message_id(obj.key),
        )
        with tempfile.NamedTemporaryFile(
            dir=config.temp_dir,
            prefix="b2_image_",
            suffix=suffix,
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)

        client.download_file(bucket_name, obj.key, str(temporary_path))
        download_complete = True
        result = analyze_image(temporary_path)
        return ObjectIndexOutcome(
            record=MediaObjectRecord(
                object_key=obj.key,
                file_size=obj.size,
                etag=normalize_etag(obj.etag),
                last_modified=format_last_modified(obj.last_modified),
                width=result.width,
                height=result.height,
                image_format=result.image_format,
                sha256=result.sha256,
                phash=result.phash,
                dhash=result.dhash,
                status="indexed",
                indexed_at=datetime.now(timezone.utc).isoformat(),
                original_width=result.original_width,
                original_height=result.original_height,
                aspect_ratio=result.aspect_ratio,
                whash=result.whash,
                ahash=result.ahash,
                crop_resistant_phash_json=json.dumps(
                    result.crop_resistant_phash, separators=(",", ":")
                ),
                fingerprint_spec_version=result.fingerprint_spec_version,
                fingerprint_schema_version=result.fingerprint_schema_version,
                normalization_version=result.normalization_version,
                algorithm_metadata_json=result.algorithm_metadata_json,
                visual_embedding_json=(
                    json.dumps(result.visual_embedding, separators=(",", ":"))
                    if result.visual_embedding is not None else None
                ),
                fingerprint_upgrade_status="complete",
                **_source_fields(obj, source),
            ),
            bytes_processed=result.file_size,
        )
    except (B2AuthenticationError, B2ConfigurationError, B2ConnectionError):
        raise
    except B2RequestError as error:
        return ObjectIndexOutcome(
            _base_record(
                obj,
                status="error",
                indexed_at=datetime.now(timezone.utc).isoformat(),
                error_message=str(error),
                source=source,
            ),
            0,
        )
    except (BotoCoreError, ClientError) as error:
        try:
            raise_safe_b2_error(error)
        except (B2AuthenticationError, B2ConfigurationError, B2ConnectionError):
            raise
        except B2Error as safe_error:
            return _error_outcome(obj, str(safe_error))
    except Exception:
        message = (
            "Image decoding or hashing failed."
            if download_complete
            else "Object download failed."
        )
        return _error_outcome(
            obj,
            message,
            bytes_processed=obj.size if download_complete else 0,
        )
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def index_b2_images(
    config: AppConfig,
    *,
    limit: int | None = None,
    workers: int | None = None,
    dry_run: bool = False,
    client: Any | None = None,
    stop_event: Event | None = None,
    progress_callback: Callable[[B2IndexProgress], None] | None = None,
    progress_interval: int = 500,
) -> B2IndexSummary:
    """Index changed B2 images with bounded concurrency and durable progress."""
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")
    active_workers = workers if workers is not None else config.b2_index_workers
    if active_workers < 1:
        raise ValueError("workers must be at least 1")
    if progress_interval < 1:
        raise ValueError("progress_interval must be at least 1")
    validate_b2_configuration(config)
    validate_runtime_compatibility()
    if config.reference_fingerprints_path.is_file():
        load_fingerprint_package(config.reference_fingerprints_path)
    config.create_directories()

    started_at = datetime.now(timezone.utc).isoformat()
    started_timer = time.perf_counter()
    objects_scanned = 0
    total_seen = 0
    indexed = 0
    skipped_unchanged = 0
    errors = 0
    bytes_processed = 0
    candidates = 0
    interrupted = False
    scan_complete = True
    fatal_error: str | None = None
    would_process: list[B2ObjectInfo] = []
    executor: ThreadPoolExecutor | None = None
    pending: dict[Future[ObjectIndexOutcome], B2ObjectInfo] = {}

    def stop_requested() -> bool:
        return stop_event is not None and stop_event.is_set()

    def emit_progress(*, force: bool = False) -> None:
        if progress_callback is None:
            return
        if not force and objects_scanned % progress_interval != 0:
            return
        try:
            progress_callback(
                B2IndexProgress(
                    objects_scanned=objects_scanned,
                    eligible_images=total_seen,
                    indexed=indexed,
                    skipped_unchanged=skipped_unchanged,
                    errors=errors,
                elapsed_seconds=time.perf_counter() - started_timer,
                bytes_processed=bytes_processed,
                )
            )
        except Exception:
            # Progress output must never prevent a durable database checkpoint.
            return

    with open_database(config.database_path) as connection:
        run_id = start_index_run(
            connection, started_at=started_at, dry_run=dry_run
        )
        connection.commit()

        def persist_completed(*, block: bool) -> None:
            nonlocal indexed, errors, bytes_processed, fatal_error
            if not pending:
                return
            if block:
                completed, _ = wait(tuple(pending), return_when=FIRST_COMPLETED)
            else:
                completed = {future for future in pending if future.done()}

            for future in completed:
                obj = pending.pop(future)
                if future.cancelled():
                    continue
                try:
                    outcome = future.result()
                except KeyboardInterrupt:
                    raise
                except (B2AuthenticationError, B2ConfigurationError, B2ConnectionError) as error:
                    fatal_error = str(error)
                    continue
                except Exception:
                    outcome = _error_outcome(
                        obj, "Object download or image processing failed."
                    )

                upsert_media_object(connection, outcome.record)
                connection.commit()
                bytes_processed += outcome.bytes_processed
                if outcome.record.status == "indexed":
                    indexed += 1
                else:
                    errors += 1

        try:
            s3_client = client if client is not None else create_s3_client(config)
            if not dry_run:
                executor = ThreadPoolExecutor(
                    max_workers=active_workers,
                    thread_name_prefix="b2-image-indexer",
                )

            for obj in iter_archive_objects(config, client=s3_client):
                if stop_requested():
                    interrupted = True
                    scan_complete = False
                    break
                objects_scanned += 1
                if not is_supported_image_key(obj.key):
                    emit_progress()
                    continue
                total_seen += 1

                existing = get_media_object(connection, obj.key)
                if is_unchanged_indexed_object(existing, obj) and has_current_fingerprint(existing):
                    skipped_unchanged += 1
                    emit_progress()
                    continue
                if limit is not None and candidates >= limit:
                    scan_complete = False
                    emit_progress()
                    break
                candidates += 1

                if dry_run:
                    would_process.append(obj)
                    emit_progress()
                    continue

                assert executor is not None
                future = executor.submit(_download_and_hash, config, s3_client, obj)
                pending[future] = obj
                if len(pending) >= active_workers:
                    persist_completed(block=True)
                    if fatal_error is not None:
                        break
                    if stop_requested():
                        interrupted = True
                        break
                emit_progress()

            while pending and fatal_error is None:
                if stop_requested():
                    interrupted = True
                    break
                persist_completed(block=True)
                if stop_requested():
                    interrupted = True
                    break
        except KeyboardInterrupt:
            interrupted = True
            scan_complete = False
        except B2Error as error:
            fatal_error = str(error)
            scan_complete = False
        finally:
            if executor is not None:
                for future in pending:
                    future.cancel()
                executor.shutdown(wait=True, cancel_futures=True)
                try:
                    persist_completed(block=False)
                except KeyboardInterrupt:
                    interrupted = True

            elapsed_seconds = time.perf_counter() - started_timer
            emit_progress(force=True)
            finish_index_run(
                connection,
                run_id=run_id,
                finished_at=datetime.now(timezone.utc).isoformat(),
                interrupted=interrupted,
                total_seen=total_seen,
                indexed=indexed,
                skipped_unchanged=skipped_unchanged,
                errors=errors,
                bytes_processed=bytes_processed,
                elapsed_seconds=elapsed_seconds,
                objects_scanned=objects_scanned,
                fatal_error=fatal_error,
                scan_complete=(
                    scan_complete and not interrupted and fatal_error is None
                ),
            )
            connection.commit()

    return B2IndexSummary(
        run_id=run_id,
        total_seen=total_seen,
        indexed=indexed,
        skipped_unchanged=skipped_unchanged,
        errors=errors,
        bytes_processed=bytes_processed,
        elapsed_seconds=elapsed_seconds,
        dry_run=dry_run,
        interrupted=interrupted,
        would_process=tuple(would_process),
        fatal_error=fatal_error,
        objects_scanned=objects_scanned,
    )
