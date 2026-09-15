"""Environment-backed, platform-independent application configuration."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from email.utils import parseaddr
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
    image_workers: int
    run_mode: str
    continuous_mode: bool
    b2_scan_interval_minutes: float
    video_frame_interval_sec: float
    video_workers: int
    video_frame_phash_max: int
    video_min_ordered_frames: int
    video_min_match_ratio: float
    reference_fingerprints_path: Path
    embedding_model_path: Path | None
    hash_candidate_max: int
    dhash_support_max: int
    whash_support_max: int
    ahash_support_max: int
    aspect_ratio_max_difference: float
    crop_strong_min: float
    crop_review_min: float
    embedding_strong_min: float
    embedding_review_min: float
    score_very_strong_min: float
    score_strong_min: float
    score_review_min: float
    match_candidate_limit: int
    b2_case_inbox_prefix: str
    b2_case_results_prefix: str
    copy_review_candidates: bool
    match_email_enabled: bool
    match_email_smtp_host: str | None
    match_email_smtp_port: int
    match_email_smtp_security: str
    match_email_username: str | None = field(repr=False)
    match_email_app_password: str | None = field(repr=False)
    match_email_from: str | None
    match_email_to: tuple[str, ...]
    match_email_review_candidates: bool
    match_email_attach_max_mb: float
    match_email_link_expiry_seconds: int
    match_email_max_retries: int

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

    def boolean(name: str, default: bool) -> bool:
        raw_value = values.get(name, "true" if default else "false").strip().casefold()
        if raw_value in {"1", "true", "yes", "on"}:
            return True
        if raw_value in {"0", "false", "no", "off"}:
            return False
        raise ValueError(f"{name} must be true or false")

    def unit_float(name: str, default: float, *, allow_zero: bool = False) -> float:
        raw_value = values.get(name, str(default)).strip()
        try:
            value = float(raw_value)
        except ValueError as exc:
            raise ValueError(f"{name} must be a number") from exc
        minimum_ok = value >= 0 if allow_zero else value > 0
        if not minimum_ok or value > 1:
            boundary = "between zero and one" if allow_zero else "in (0, 1]"
            raise ValueError(f"{name} must be {boundary}")
        return value

    def email_address(name: str) -> str | None:
        value = optional(name)
        if value is None:
            return None
        if "\r" in value or "\n" in value:
            raise ValueError(f"{name} must be a single email address")
        _, parsed = parseaddr(value)
        if not parsed or "@" not in parsed or parsed.startswith("@") or parsed.endswith("@"):
            raise ValueError(f"{name} must be a valid email address")
        return value

    def email_recipients(name: str) -> tuple[str, ...]:
        raw_value = values.get(name, "").strip()
        if not raw_value:
            return ()
        recipients: list[str] = []
        for item in re.split(r"[,;]", raw_value):
            value = item.strip()
            if not value:
                continue
            if "\r" in value or "\n" in value:
                raise ValueError(f"{name} contains an invalid email address")
            _, parsed = parseaddr(value)
            if (
                not parsed
                or "@" not in parsed
                or parsed.startswith("@")
                or parsed.endswith("@")
            ):
                raise ValueError(f"{name} contains an invalid email address")
            normalized = parsed.casefold()
            if normalized not in recipients:
                recipients.append(normalized)
        return tuple(recipients)

    phash_strong_max = non_negative_integer("PHASH_STRONG_MAX", 6)
    phash_review_max = non_negative_integer("PHASH_REVIEW_MAX", 10)
    if phash_review_max < phash_strong_max:
        raise ValueError("PHASH_REVIEW_MAX must be greater than or equal to PHASH_STRONG_MAX")
    # IMAGE_WORKERS is the public setting. B2_INDEX_WORKERS remains a supported
    # alias so existing Render deployments keep working after an additive update.
    image_worker_setting = (
        "IMAGE_WORKERS" if "IMAGE_WORKERS" in values else "B2_INDEX_WORKERS"
    )
    b2_index_workers = non_negative_integer(image_worker_setting, 1)
    if b2_index_workers < 1:
        raise ValueError(f"{image_worker_setting} must be at least 1")
    video_workers = non_negative_integer("VIDEO_WORKERS", 1)
    if video_workers < 1:
        raise ValueError("VIDEO_WORKERS must be at least 1")
    video_frame_interval_sec = positive_float("VIDEO_FRAME_INTERVAL_SEC", 0.25)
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
    continuous_mode = boolean("CONTINUOUS_MODE", False)
    b2_scan_interval_minutes = positive_float("B2_SCAN_INTERVAL_MINUTES", 10.0)
    hash_candidate_max = non_negative_integer("HASH_CANDIDATE_MAX", 18)
    match_candidate_limit = non_negative_integer("MATCH_CANDIDATE_LIMIT", 500)
    if match_candidate_limit < 1:
        raise ValueError("MATCH_CANDIDATE_LIMIT must be at least 1")
    dhash_support_max = non_negative_integer("DHASH_SUPPORT_MAX", 10)
    whash_support_max = non_negative_integer("WHASH_SUPPORT_MAX", 10)
    ahash_support_max = non_negative_integer("AHASH_SUPPORT_MAX", 10)
    aspect_ratio_max_difference = unit_float(
        "ASPECT_RATIO_MAX_DIFFERENCE", 0.08, allow_zero=True
    )
    crop_strong_min = unit_float("CROP_STRONG_MIN", 0.82)
    crop_review_min = unit_float("CROP_REVIEW_MIN", 0.65)
    embedding_strong_min = unit_float("EMBEDDING_STRONG_MIN", 0.92)
    embedding_review_min = unit_float("EMBEDDING_REVIEW_MIN", 0.82)
    score_very_strong_min = unit_float("SCORE_VERY_STRONG_MIN", 0.90)
    score_strong_min = unit_float("SCORE_STRONG_MIN", 0.78)
    score_review_min = unit_float("SCORE_REVIEW_MIN", 0.62)
    if crop_review_min > crop_strong_min:
        raise ValueError("CROP_REVIEW_MIN must not exceed CROP_STRONG_MIN")
    if embedding_review_min > embedding_strong_min:
        raise ValueError("EMBEDDING_REVIEW_MIN must not exceed EMBEDDING_STRONG_MIN")
    if not score_review_min <= score_strong_min <= score_very_strong_min:
        raise ValueError(
            "score thresholds must satisfy REVIEW <= STRONG <= VERY_STRONG"
        )
    match_email_smtp_port = non_negative_integer(
        "MATCH_EMAIL_SMTP_PORT", 465
    )
    if not 1 <= match_email_smtp_port <= 65_535:
        raise ValueError("MATCH_EMAIL_SMTP_PORT must be between 1 and 65535")
    match_email_smtp_security = values.get(
        "MATCH_EMAIL_SMTP_SECURITY", "ssl"
    ).strip().casefold()
    match_email_smtp_security = {
        "ssl/tls": "ssl",
        "tls": "starttls",
    }.get(match_email_smtp_security, match_email_smtp_security)
    if match_email_smtp_security not in {"ssl", "starttls"}:
        raise ValueError(
            "MATCH_EMAIL_SMTP_SECURITY must be either 'ssl' or 'starttls'"
        )
    match_email_link_expiry_seconds = non_negative_integer(
        "MATCH_EMAIL_LINK_EXPIRY_SECONDS", 86_400
    )
    if match_email_link_expiry_seconds < 1:
        raise ValueError("MATCH_EMAIL_LINK_EXPIRY_SECONDS must be at least 1")
    match_email_max_retries = non_negative_integer(
        "MATCH_EMAIL_MAX_RETRIES", 5
    )
    if match_email_max_retries < 1:
        raise ValueError("MATCH_EMAIL_MAX_RETRIES must be at least 1")
    reference_dir = _resolve_path(values.get("REFERENCE_DIR", "reference_media"), root)
    reference_fingerprints_path = _resolve_path(
        values.get(
            "REFERENCE_FINGERPRINTS_PATH",
            str(reference_dir / "reference_fingerprints.json"),
        ),
        root,
    )
    embedding_model_value = optional("EMBEDDING_MODEL_PATH")
    case_inbox_prefix = values.get(
        "B2_CASE_INBOX_PREFIX", "reference-cases/inbox/"
    ).strip().lstrip("/")
    case_results_prefix = values.get(
        "B2_CASE_RESULTS_PREFIX", "case-results/"
    ).strip().lstrip("/")
    if not case_inbox_prefix:
        raise ValueError("B2_CASE_INBOX_PREFIX must not be empty")
    if not case_results_prefix:
        raise ValueError("B2_CASE_RESULTS_PREFIX must not be empty")
    case_inbox_prefix = case_inbox_prefix.rstrip("/") + "/"
    case_results_prefix = case_results_prefix.rstrip("/") + "/"

    return AppConfig(
        project_root=root,
        reference_dir=reference_dir,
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
        image_workers=b2_index_workers,
        run_mode=run_mode,
        continuous_mode=continuous_mode,
        b2_scan_interval_minutes=b2_scan_interval_minutes,
        video_frame_interval_sec=video_frame_interval_sec,
        video_workers=video_workers,
        video_frame_phash_max=video_frame_phash_max,
        video_min_ordered_frames=video_min_ordered_frames,
        video_min_match_ratio=video_min_match_ratio,
        reference_fingerprints_path=reference_fingerprints_path,
        embedding_model_path=(
            _resolve_path(embedding_model_value, root)
            if embedding_model_value is not None else None
        ),
        hash_candidate_max=hash_candidate_max,
        dhash_support_max=dhash_support_max,
        whash_support_max=whash_support_max,
        ahash_support_max=ahash_support_max,
        aspect_ratio_max_difference=aspect_ratio_max_difference,
        crop_strong_min=crop_strong_min,
        crop_review_min=crop_review_min,
        embedding_strong_min=embedding_strong_min,
        embedding_review_min=embedding_review_min,
        score_very_strong_min=score_very_strong_min,
        score_strong_min=score_strong_min,
        score_review_min=score_review_min,
        match_candidate_limit=match_candidate_limit,
        b2_case_inbox_prefix=case_inbox_prefix,
        b2_case_results_prefix=case_results_prefix,
        copy_review_candidates=boolean("COPY_REVIEW_CANDIDATES", False),
        match_email_enabled=boolean("MATCH_EMAIL_ENABLED", False),
        match_email_smtp_host=optional("MATCH_EMAIL_SMTP_HOST"),
        match_email_smtp_port=match_email_smtp_port,
        match_email_smtp_security=match_email_smtp_security,
        match_email_username=optional("MATCH_EMAIL_USERNAME"),
        match_email_app_password=optional("MATCH_EMAIL_APP_PASSWORD"),
        match_email_from=email_address("MATCH_EMAIL_FROM"),
        match_email_to=email_recipients("MATCH_EMAIL_TO"),
        match_email_review_candidates=boolean(
            "MATCH_EMAIL_REVIEW_CANDIDATES", False
        ),
        match_email_attach_max_mb=positive_float(
            "MATCH_EMAIL_ATTACH_MAX_MB", 20.0
        ),
        match_email_link_expiry_seconds=match_email_link_expiry_seconds,
        match_email_max_retries=match_email_max_retries,
    )
