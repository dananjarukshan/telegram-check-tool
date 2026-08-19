"""Environment-backed, platform-independent application configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from dotenv import dotenv_values


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _resolve_path(value: str, project_root: Path) -> Path:
    """Resolve a configured directory relative to the selected project root."""
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = project_root / path
    return path.resolve(strict=False)


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Runtime settings loaded from the environment and an optional .env file."""

    project_root: Path
    reference_dir: Path
    data_dir: Path
    report_dir: Path
    temp_dir: Path
    log_dir: Path
    b2_endpoint_url: str | None
    b2_key_id: str | None = field(repr=False)
    b2_application_key: str | None = field(repr=False)
    b2_bucket_name: str | None
    b2_archive_prefix: str | None
    phash_strong_max: int
    phash_review_max: int
    b2_index_workers: int
    run_mode: str
    video_frame_interval_sec: float
    video_workers: int
    video_frame_phash_max: int
    video_min_ordered_frames: int
    video_min_match_ratio: float

    @property
    def b2_configured(self) -> bool:
        """Return whether all settings required for the B2 client exist."""
        required = (
            self.b2_endpoint_url,
            self.b2_key_id,
            self.b2_application_key,
            self.b2_bucket_name,
            self.b2_archive_prefix,
        )
        return all(value is not None and value.strip() for value in required)

    @property
    def database_path(self) -> Path:
        """Path to the persistent local media hash index."""
        return self.data_dir / "media_index.db"

    def create_directories(self) -> None:
        """Create local application directories safely and idempotently."""
        for directory in self.local_directories:
            directory.mkdir(parents=True, exist_ok=True)

    @property
    def local_directories(self) -> tuple[Path, ...]:
        """Directories managed locally by the application."""
        return (
            self.reference_dir,
            self.data_dir,
            self.report_dir,
            self.temp_dir,
            self.log_dir,
        )


def load_config(
    project_root: str | Path | None = None,
    env_file: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> AppConfig:
    """Load settings without creating directories or connecting to services.

    Process environment values take precedence over values in the .env file.
    Passing ``environ`` makes tests and embedding deterministic.
    """
    root = Path(project_root or PROJECT_ROOT).expanduser().resolve(strict=False)

    dotenv_path = Path(env_file) if env_file is not None else root / ".env"
    if not dotenv_path.is_absolute():
        dotenv_path = root / dotenv_path

    file_values = {
        key: value
        for key, value in dotenv_values(dotenv_path).items()
        if value is not None
    }
    environment_values = dict(os.environ if environ is None else environ)
    values = {**file_values, **environment_values}

    def optional(name: str) -> str | None:
        value = values.get(name, "").strip()
        return value or None

    def non_negative_integer(name: str, default: int) -> int:
        raw_value = values.get(name, str(default)).strip()
        try:
            value = int(raw_value)
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer") from exc
        if value < 0:
            raise ValueError(f"{name} must be zero or greater")
        return value

    def positive_float(name: str, default: float) -> float:
        raw_value = values.get(name, str(default)).strip()
        try:
            value = float(raw_value)
        except ValueError as exc:
            raise ValueError(f"{name} must be a number") from exc
        if value <= 0:
            raise ValueError(f"{name} must be greater than zero")
        return value

    phash_strong_max = non_negative_integer("PHASH_STRONG_MAX", 6)
    phash_review_max = non_negative_integer("PHASH_REVIEW_MAX", 10)
    if phash_review_max < phash_strong_max:
        raise ValueError("PHASH_REVIEW_MAX must be greater than or equal to PHASH_STRONG_MAX")
    b2_index_workers = non_negative_integer("B2_INDEX_WORKERS", 2)
    if b2_index_workers < 1:
        raise ValueError("B2_INDEX_WORKERS must be at least 1")
    video_workers = non_negative_integer("VIDEO_WORKERS", 1)
    if video_workers < 1:
        raise ValueError("VIDEO_WORKERS must be at least 1")
    video_frame_interval_sec = positive_float("VIDEO_FRAME_INTERVAL_SEC", 0.5)
    video_frame_phash_max = non_negative_integer("VIDEO_FRAME_PHASH_MAX", 6)
    video_min_ordered_frames = non_negative_integer(
        "VIDEO_MIN_ORDERED_FRAMES", 3
    )
    if video_min_ordered_frames < 1:
        raise ValueError("VIDEO_MIN_ORDERED_FRAMES must be at least 1")
    video_min_match_ratio = positive_float("VIDEO_MIN_MATCH_RATIO", 0.6)
    if video_min_match_ratio > 1:
        raise ValueError("VIDEO_MIN_MATCH_RATIO must be no greater than 1")
    run_mode = values.get("RUN_MODE", "full").strip().casefold()
    if run_mode not in {"idle", "full"}:
        raise ValueError("RUN_MODE must be either 'idle' or 'full'")

    return AppConfig(
        project_root=root,
        reference_dir=_resolve_path(
            values.get("REFERENCE_DIR", "reference_media"), root
        ),
        data_dir=_resolve_path(values.get("DATA_DIR", "data"), root),
        report_dir=_resolve_path(values.get("REPORT_DIR", "reports"), root),
        temp_dir=_resolve_path(values.get("TEMP_DIR", "temp"), root),
        log_dir=_resolve_path(values.get("LOG_DIR", "logs"), root),
        b2_endpoint_url=optional("B2_ENDPOINT_URL"),
        b2_key_id=optional("B2_KEY_ID"),
        b2_application_key=optional("B2_APPLICATION_KEY"),
        b2_bucket_name=optional("B2_BUCKET_NAME"),
        b2_archive_prefix=optional("B2_ARCHIVE_PREFIX"),
        phash_strong_max=phash_strong_max,
        phash_review_max=phash_review_max,
        b2_index_workers=b2_index_workers,
        run_mode=run_mode,
        video_frame_interval_sec=video_frame_interval_sec,
        video_workers=video_workers,
        video_frame_phash_max=video_frame_phash_max,
        video_min_ordered_frames=video_min_ordered_frames,
        video_min_match_ratio=video_min_match_ratio,
    )
