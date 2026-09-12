"""Persistent indexing of local reference videos."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Callable

from app.database import (
    ReferenceVideoRecord,
    get_reference_video,
    open_database,
    upsert_reference_video,
)
from app.hashing import calculate_sha256
from app.video_processing import VideoAnalysis, analyze_video
from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    NORMALIZATION_VERSION,
    serialized_algorithm_metadata,
)
from app.fingerprint_package import validate_runtime_compatibility


SUPPORTED_VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".mkv", ".webm"})
MAX_ERROR_LENGTH = 200


@dataclass(frozen=True, slots=True)
class VideoIndexFailure:
    file_path: str
    error: str


@dataclass(frozen=True, slots=True)
class ReferenceVideoIndexSummary:
    found: int
    indexed: int
    skipped: int
    failures: tuple[VideoIndexFailure, ...]
    frames_indexed: int
    decode_seconds: float
    interrupted: bool = False

    @property
    def failed(self) -> int:
        return len(self.failures)


def discover_reference_videos(reference_dir: str | Path) -> list[Path]:
    root = Path(reference_dir)
    if not root.exists():
        return []
    return sorted(
        (
            path for path in root.rglob("*")
            if path.is_file() and path.suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS
        ),
        key=lambda path: path.as_posix().casefold(),
    )


def index_reference_videos(
    reference_dir: str | Path,
    database_path: str | Path,
    *,
    frame_interval: float = 0.25,
    stop_event: Event | None = None,
    analyzer: Callable[..., VideoAnalysis] = analyze_video,
) -> ReferenceVideoIndexSummary:
    if frame_interval <= 0:
        raise ValueError("frame_interval must be greater than zero")
    validate_runtime_compatibility()
    root = Path(reference_dir)
    root.mkdir(parents=True, exist_ok=True)
    candidates = discover_reference_videos(root)
    indexed = 0
    skipped = 0
    frames_indexed = 0
    decode_seconds = 0.0
    interrupted = False
    failures: list[VideoIndexFailure] = []

    with open_database(database_path) as connection:
        for path in candidates:
            if stop_event is not None and stop_event.is_set():
                interrupted = True
                break
            relative_path = path.relative_to(root).as_posix()
            sha256: str | None = None
            try:
                sha256 = calculate_sha256(path)
                existing = get_reference_video(connection, relative_path)
                if (
                    existing is not None
                    and str(existing["status"]).casefold() == "indexed"
                    and existing["sha256"] == sha256
                    and float(existing["frame_interval"]) == frame_interval
                    and existing["fingerprint_upgrade_status"] == "complete"
                ):
                    skipped += 1
                    continue
                analysis = analyzer(
                    path, frame_interval, stop_event=stop_event
                )
                if not analysis.frames:
                    raise ValueError("no sampled frames were produced")
                probe = analysis.probe
                compatible = bool(
                    probe.fps is not None
                    and all(frame.whash is not None for frame in analysis.frames)
                )
                upsert_reference_video(
                    connection,
                    ReferenceVideoRecord(
                        file_path=relative_path, filename=path.name,
                        file_size=analysis.file_size, sha256=analysis.sha256,
                        duration=probe.duration, width=probe.width,
                        height=probe.height, codec_name=probe.codec_name,
                        container_name=probe.container_name,
                        metadata_json=probe.metadata_json,
                        frame_interval=frame_interval, status="indexed",
                        indexed_at=datetime.now(timezone.utc).isoformat(),
                        fps=probe.fps,
                        fingerprint_spec_version=(
                            FINGERPRINT_SCHEMA_VERSION if compatible else None
                        ),
                        fingerprint_schema_version=(
                            FINGERPRINT_SCHEMA_VERSION if compatible else None
                        ),
                        normalization_version=(
                            NORMALIZATION_VERSION if compatible else None
                        ),
                        algorithm_metadata_json=(
                            serialized_algorithm_metadata() if compatible else None
                        ),
                        fingerprint_upgrade_status=(
                            "complete" if compatible else "pending"
                        ),
                    ),
                    analysis.frames,
                )
                connection.commit()
                indexed += 1
                frames_indexed += len(analysis.frames)
                decode_seconds += analysis.decode_seconds
            except InterruptedError:
                interrupted = True
                break
            except Exception:
                message = "Video probing, decoding, or hashing failed."
                failures.append(VideoIndexFailure(relative_path, message))
                try:
                    upsert_reference_video(
                        connection,
                        ReferenceVideoRecord(
                            file_path=relative_path, filename=path.name,
                            file_size=path.stat().st_size,
                            sha256=sha256, duration=None,
                            width=None, height=None, codec_name=None,
                            container_name=None, metadata_json=None,
                            frame_interval=frame_interval, status="error",
                            indexed_at=datetime.now(timezone.utc).isoformat(),
                            error_message=message[:MAX_ERROR_LENGTH],
                        ),
                    )
                    connection.commit()
                except OSError:
                    connection.rollback()
    return ReferenceVideoIndexSummary(
        found=len(candidates), indexed=indexed, skipped=skipped,
        failures=tuple(failures), frames_indexed=frames_indexed,
        decode_seconds=decode_seconds, interrupted=interrupted,
    )
