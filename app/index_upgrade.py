"""Checkpointed additive upgrades for unchanged legacy B2 fingerprints."""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Any, Callable

from app.b2_client import (
    B2ConfigurationError,
    B2ObjectInfo,
    create_s3_client,
    iter_archive_objects,
    validate_b2_configuration,
)
from app.b2_indexer import (
    extract_channel_name,
    extract_message_id,
    format_last_modified,
    is_supported_image_key,
    is_unchanged_indexed_object,
    normalize_etag,
)
from app.b2_video_indexer import (
    extract_video_channel_name,
    is_supported_video_key,
    is_unchanged_indexed_video,
)
from app.config import AppConfig
from app.database import (
    ArchiveVideoRecord,
    MediaObjectRecord,
    get_archive_video,
    get_media_object,
    open_database,
    upsert_archive_video,
    upsert_media_object,
)
from app.embedding import OnnxImageEmbedder
from app.fingerprint_package import load_fingerprint_package, validate_runtime_compatibility
from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    NORMALIZATION_VERSION,
    serialized_algorithm_metadata,
)
from app.hashing import ImageHashResult, analyze_image
from app.video_processing import VideoAnalysis, analyze_video


@dataclass(frozen=True, slots=True)
class IndexUpgradeSummary:
    run_id: int
    media_type: str
    scanned: int
    eligible: int
    upgraded: int
    skipped_unchanged: int
    errors: int
    bytes_processed: int
    interrupted: bool
    would_process: tuple[B2ObjectInfo, ...] = ()


def upgrade_image_index(
    config: AppConfig,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    client: Any | None = None,
    stop_event: Event | None = None,
    analyzer: Callable[..., ImageHashResult] = analyze_image,
) -> IndexUpgradeSummary:
    """Upgrade unchanged legacy image rows once, committing after each object."""
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")
    validate_b2_configuration(config)
    validate_runtime_compatibility()
    if config.reference_fingerprints_path.is_file():
        load_fingerprint_package(config.reference_fingerprints_path)
    config.create_directories()
    embedder = (
        OnnxImageEmbedder(config.embedding_model_path)
        if config.embedding_model_path is not None else None
    )
    counters = {"scanned": 0, "eligible": 0, "upgraded": 0, "skipped": 0, "errors": 0, "bytes": 0}
    interrupted = False
    would_process: list[B2ObjectInfo] = []
    with open_database(config.database_path) as connection:
        run_id = _start_upgrade_run(connection, "image")
        connection.commit()
        s3_client = client if client is not None else create_s3_client(config)
        for obj in iter_archive_objects(config, client=s3_client):
            if stop_event is not None and stop_event.is_set():
                interrupted = True
                break
            counters["scanned"] += 1
            if not is_supported_image_key(obj.key):
                continue
            existing = get_media_object(connection, obj.key)
            if existing is None or str(existing["status"]).casefold() != "indexed":
                continue
            if existing["fingerprint_upgrade_status"] == "complete":
                counters["skipped"] += 1
                continue
            if not is_unchanged_indexed_object(existing, obj):
                continue
            if limit is not None and counters["eligible"] >= limit:
                break
            counters["eligible"] += 1
            if dry_run:
                would_process.append(obj)
                continue
            temporary_path: Path | None = None
            try:
                temporary_path = _download_temp(config, s3_client, obj, "b2_image_upgrade_")
                result = analyzer(temporary_path, embedder=embedder)
                connection.execute(
                    """
                    UPDATE media_objects SET
                        legacy_phash = COALESCE(legacy_phash, phash),
                        legacy_dhash = COALESCE(legacy_dhash, dhash)
                    WHERE id = ?
                    """,
                    (existing["id"],),
                )
                upsert_media_object(
                    connection,
                    MediaObjectRecord(
                        object_key=obj.key,
                        channel_name=extract_channel_name(obj.key),
                        message_id=extract_message_id(obj.key),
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
                        embedding_model_sha256=(
                            embedder.model_sha256 if embedder is not None else None
                        ),
                        fingerprint_upgrade_status="complete",
                        object_version_id=obj.version_id or existing["object_version_id"],
                        telegram_entity_id=existing["telegram_entity_id"],
                        channel_title=existing["channel_title"],
                        username=existing["username"],
                        source_link=existing["source_link"],
                        message_date=existing["message_date"],
                        message_link=existing["message_link"],
                        b2_metadata_json=existing["b2_metadata_json"],
                    ),
                )
                counters["upgraded"] += 1
                counters["bytes"] += obj.size
            except Exception:
                connection.execute(
                    """
                    UPDATE media_objects
                    SET fingerprint_upgrade_status = 'error',
                        fingerprint_upgrade_error = ?
                    WHERE id = ?
                    """,
                    ("download, decoding, or compatibility hashing failed", existing["id"]),
                )
                counters["errors"] += 1
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)
                connection.commit()
        _finish_upgrade_run(connection, run_id, counters, interrupted)
        connection.commit()
    return IndexUpgradeSummary(
        run_id, "image", counters["scanned"], counters["eligible"],
        counters["upgraded"], counters["skipped"], counters["errors"],
        counters["bytes"], interrupted, tuple(would_process),
    )


def upgrade_video_index(
    config: AppConfig,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    client: Any | None = None,
    stop_event: Event | None = None,
    analyzer: Callable[..., VideoAnalysis] = analyze_video,
) -> IndexUpgradeSummary:
    """Upgrade unchanged archive videos and frame wHashes with checkpoints."""
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")
    validate_b2_configuration(config)
    validate_runtime_compatibility()
    if config.reference_fingerprints_path.is_file():
        load_fingerprint_package(config.reference_fingerprints_path)
    config.create_directories()
    embedder = (
        OnnxImageEmbedder(config.embedding_model_path)
        if config.embedding_model_path is not None else None
    )
    counters = {"scanned": 0, "eligible": 0, "upgraded": 0, "skipped": 0, "errors": 0, "bytes": 0}
    interrupted = False
    would_process: list[B2ObjectInfo] = []
    with open_database(config.database_path) as connection:
        run_id = _start_upgrade_run(connection, "video")
        connection.commit()
        s3_client = client if client is not None else create_s3_client(config)
        for obj in iter_archive_objects(config, client=s3_client):
            if stop_event is not None and stop_event.is_set():
                interrupted = True
                break
            counters["scanned"] += 1
            if not is_supported_video_key(obj.key):
                continue
            existing = get_archive_video(connection, obj.key)
            if existing is None or str(existing["status"]).casefold() != "indexed":
                continue
            if existing["fingerprint_upgrade_status"] == "complete":
                counters["skipped"] += 1
                continue
            interval = float(existing["frame_interval"])
            if not is_unchanged_indexed_video(existing, obj, interval):
                continue
            if limit is not None and counters["eligible"] >= limit:
                break
            counters["eligible"] += 1
            if dry_run:
                would_process.append(obj)
                continue
            temporary_path: Path | None = None
            try:
                temporary_path = _download_temp(config, s3_client, obj, "b2_video_upgrade_")
                analysis = analyzer(
                    temporary_path, interval, stop_event=stop_event, embedder=embedder
                )
                connection.execute(
                    """
                    INSERT OR IGNORE INTO legacy_archive_video_frame_fingerprints (
                        archive_video_id, frame_index, timestamp, phash, dhash,
                        preserved_at
                    )
                    SELECT archive_video_id, frame_index, timestamp, phash, dhash, ?
                    FROM archive_video_frames WHERE archive_video_id = ?
                    """,
                    (datetime.now(timezone.utc).isoformat(), existing["id"]),
                )
                probe = analysis.probe
                upsert_archive_video(
                    connection,
                    ArchiveVideoRecord(
                        object_key=obj.key,
                        channel_name=extract_video_channel_name(obj.key),
                        message_id=extract_message_id(obj.key),
                        file_size=obj.size,
                        etag=normalize_etag(obj.etag),
                        last_modified=format_last_modified(obj.last_modified),
                        sha256=analysis.sha256,
                        duration=probe.duration,
                        width=probe.width,
                        height=probe.height,
                        codec_name=probe.codec_name,
                        container_name=probe.container_name,
                        metadata_json=probe.metadata_json,
                        frame_interval=interval,
                        status="indexed",
                        indexed_at=datetime.now(timezone.utc).isoformat(),
                        decode_seconds=analysis.decode_seconds,
                        fps=probe.fps,
                        fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
                        fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
                        normalization_version=NORMALIZATION_VERSION,
                        algorithm_metadata_json=serialized_algorithm_metadata(),
                        embedding_model_sha256=(
                            embedder.model_sha256 if embedder is not None else None
                        ),
                        fingerprint_upgrade_status="complete",
                        object_version_id=obj.version_id or existing["object_version_id"],
                        telegram_entity_id=existing["telegram_entity_id"],
                        channel_title=existing["channel_title"],
                        username=existing["username"],
                        source_link=existing["source_link"],
                        message_date=existing["message_date"],
                        message_link=existing["message_link"],
                        b2_metadata_json=existing["b2_metadata_json"],
                    ),
                    analysis.frames,
                )
                counters["upgraded"] += 1
                counters["bytes"] += obj.size
            except InterruptedError:
                interrupted = True
                break
            except Exception:
                connection.execute(
                    """
                    UPDATE archive_videos
                    SET fingerprint_upgrade_status = 'error',
                        fingerprint_upgrade_error = ?
                    WHERE id = ?
                    """,
                    ("download, decoding, or compatibility frame hashing failed", existing["id"]),
                )
                counters["errors"] += 1
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)
                connection.commit()
        _finish_upgrade_run(connection, run_id, counters, interrupted)
        connection.commit()
    return IndexUpgradeSummary(
        run_id, "video", counters["scanned"], counters["eligible"],
        counters["upgraded"], counters["skipped"], counters["errors"],
        counters["bytes"], interrupted, tuple(would_process),
    )


def _download_temp(
    config: AppConfig, client: Any, obj: B2ObjectInfo, prefix: str
) -> Path:
    if config.b2_bucket_name is None:
        raise B2ConfigurationError("B2 configuration is incomplete")
    with tempfile.NamedTemporaryFile(
        dir=config.temp_dir,
        prefix=prefix,
        suffix=PurePosixPath(obj.key).suffix.lower(),
        delete=False,
    ) as temporary:
        path = Path(temporary.name)
    try:
        client.download_file(config.b2_bucket_name, obj.key, str(path))
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def _start_upgrade_run(connection, media_type: str) -> int:
    return int(
        connection.execute(
            "INSERT INTO fingerprint_upgrade_runs (media_type, started_at) VALUES (?, ?)",
            (media_type, datetime.now(timezone.utc).isoformat()),
        ).lastrowid
    )


def _finish_upgrade_run(
    connection, run_id: int, counters: dict[str, int], interrupted: bool
) -> None:
    connection.execute(
        """
        UPDATE fingerprint_upgrade_runs SET
            finished_at = ?, scanned = ?, upgraded = ?,
            skipped_unchanged = ?, errors = ?, bytes_processed = ?,
            interrupted = ? WHERE id = ?
        """,
        (
            datetime.now(timezone.utc).isoformat(), counters["scanned"],
            counters["upgraded"], counters["skipped"], counters["errors"],
            counters["bytes"], int(interrupted), run_id,
        ),
    )
