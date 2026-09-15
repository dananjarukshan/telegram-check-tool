"""Strict import of generator-produced reference fingerprint packages."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.database import open_database
from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    GENERATOR_VERSION,
    NORMALIZATION_VERSION,
    REQUIRED_LIBRARY_VERSIONS,
    algorithm_metadata,
    hash_library_versions,
    incompatible_runtime_versions,
)


HEX_16 = re.compile(r"^[0-9a-f]{16}$")
HEX_64 = re.compile(r"^[0-9a-f]{64}$")
REFERENCE_LABEL = re.compile(r"^reference_[0-9]{3,}$")
CASE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
LOGGER = logging.getLogger(__name__)


class FingerprintPackageError(ValueError):
    """The reference package cannot be consumed without compatibility risk."""


@dataclass(frozen=True, slots=True)
class PackageImportSummary:
    package_id: int
    case_id: str
    source_path: Path
    images: int
    videos: int
    video_frames: int
    unchanged: bool


def _require_mapping(value: Any, location: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise FingerprintPackageError(f"{location} must be a JSON object")
    return value


def _require_fields(value: dict[str, Any], fields: set[str], location: str) -> None:
    missing = sorted(fields - value.keys())
    if missing:
        raise FingerprintPackageError(
            f"{location} is missing required fields: {', '.join(missing)}"
        )


def _require_hash(value: Any, pattern: re.Pattern[str], location: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise FingerprintPackageError(f"{location} has an invalid lowercase hexadecimal value")
    return value


def _validate_embedding(value: Any, location: str) -> None:
    if value is None:
        return
    if not isinstance(value, list) or not value:
        raise FingerprintPackageError(f"{location} must be a non-empty numeric array")
    if any(
        isinstance(item, bool)
        or not isinstance(item, (int, float))
        or not math.isfinite(float(item))
        for item in value
    ):
        raise FingerprintPackageError(f"{location} must contain only finite numbers")


def _validate_label(value: Any, location: str, labels: set[str]) -> str:
    if not isinstance(value, str) or REFERENCE_LABEL.fullmatch(value) is None:
        raise FingerprintPackageError(f"{location}.reference_label is invalid")
    if value in labels:
        raise FingerprintPackageError(f"duplicate reference_label: {value}")
    labels.add(value)
    return value


def _validate_filename_policy(
    record: dict[str, Any], location: str, include_original_filenames: bool
) -> None:
    has_filename = "original_filename" in record
    if has_filename != include_original_filenames:
        expected = "present" if include_original_filenames else "absent"
        raise FingerprintPackageError(
            f"{location}.original_filename must be {expected}"
        )
    if not has_filename:
        return
    filename = record["original_filename"]
    if (
        not isinstance(filename, str)
        or not filename
        or "/" in filename
        or "\\" in filename
    ):
        raise FingerprintPackageError(
            f"{location}.original_filename must be a basename without directory paths"
        )


def _validate_root_versions(package: dict[str, Any]) -> None:
    expected = {
        "generator_version": GENERATOR_VERSION,
        "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
        "normalization_version": NORMALIZATION_VERSION,
    }
    for field, required in expected.items():
        actual = package.get(field)
        if actual != required:
            raise FingerprintPackageError(
                f"incompatible {field}: received {actual!r}; required {required!r}"
            )
    if package.get("algorithm_metadata") != algorithm_metadata():
        raise FingerprintPackageError(
            "incompatible algorithm_metadata; the package was not generated with the required hash settings"
        )
    versions = _require_mapping(package.get("hash_library_versions"), "hash_library_versions")
    package_mismatches = [
        f"{name}={versions.get(name, 'missing')} (required {required})"
        for name, required in REQUIRED_LIBRARY_VERSIONS.items()
        if versions.get(name) != required
    ]
    if package_mismatches:
        raise FingerprintPackageError(
            "incompatible package library versions: " + "; ".join(package_mismatches)
        )
    python_parts = str(versions.get("python", "")).split(".")
    try:
        python_minor = (int(python_parts[0]), int(python_parts[1]))
    except (IndexError, ValueError) as exc:
        raise FingerprintPackageError("hash_library_versions.python is invalid") from exc
    if python_minor < (3, 10) or python_minor > (3, 13):
        raise FingerprintPackageError(
            f"incompatible package Python version: {versions.get('python')}"
        )


def validate_runtime_compatibility(package: dict[str, Any] | None = None) -> None:
    """Reject production hashing when local libraries differ from the contract."""
    actual = hash_library_versions(
        include_embedding=bool(
            package
            and isinstance(package.get("settings"), dict)
            and isinstance(package["settings"].get("embedding"), dict)
            and package["settings"]["embedding"].get("enabled")
        )
    )
    mismatches = incompatible_runtime_versions(actual)
    if mismatches:
        raise FingerprintPackageError(
            "checker runtime is incompatible with FINGERPRINT_SPEC.md: "
            + "; ".join(mismatches)
        )
    if package is not None:
        package_versions = package["hash_library_versions"]
        package_ffmpeg = package_versions.get("ffmpeg")
        if package_ffmpeg != actual.get("ffmpeg"):
            LOGGER.warning(
                "WARNING: Reference package FFmpeg runtime differs from checker "
                "runtime (package=%r, checker=%r). Compatibility accepted because "
                "the fingerprint specification and canonical self-test are compatible.",
                package_ffmpeg,
                actual.get("ffmpeg"),
            )
        embedding = package["settings"]["embedding"]
        if embedding.get("enabled"):
            if package_versions.get("onnxruntime") != actual.get("onnxruntime"):
                raise FingerprintPackageError(
                    "incompatible onnxruntime version for package visual embeddings"
                )


def validate_fingerprint_package(package: dict[str, Any]) -> None:
    """Validate the canonical schema and all compatibility-sensitive values."""
    _require_fields(
        package,
        {
            "generator_version", "fingerprint_schema_version",
            "normalization_version", "algorithm_metadata",
            "hash_library_versions", "settings", "images", "videos", "errors",
        },
        "package",
    )
    _validate_root_versions(package)
    settings = _require_mapping(package["settings"], "settings")
    _require_fields(
        settings,
        {"video_frame_interval_seconds", "embedding", "include_original_filenames"},
        "settings",
    )
    include_original_filenames = settings["include_original_filenames"]
    if not isinstance(include_original_filenames, bool):
        raise FingerprintPackageError(
            "settings.include_original_filenames must be boolean"
        )
    try:
        video_interval = float(settings["video_frame_interval_seconds"])
    except (TypeError, ValueError) as exc:
        raise FingerprintPackageError(
            "settings.video_frame_interval_seconds must be a number"
        ) from exc
    if not math.isfinite(video_interval) or video_interval <= 0:
        raise FingerprintPackageError(
            "settings.video_frame_interval_seconds must be finite and positive"
        )
    embedding_settings = _require_mapping(settings["embedding"], "settings.embedding")
    if embedding_settings.get("enabled") not in (True, False):
        raise FingerprintPackageError("settings.embedding.enabled must be boolean")
    if embedding_settings["enabled"]:
        _require_fields(
            embedding_settings,
            {"enabled", "runtime", "model_sha256", "preprocessing_version"},
            "settings.embedding",
        )
        _require_hash(embedding_settings["model_sha256"], HEX_64, "settings.embedding.model_sha256")
        if embedding_settings["runtime"] != "onnxruntime-cpu":
            raise FingerprintPackageError("unsupported embedding runtime")
        if embedding_settings["preprocessing_version"] != "imagenet-rgb-224-v1":
            raise FingerprintPackageError("incompatible embedding preprocessing version")

    images = package["images"]
    videos = package["videos"]
    errors = package["errors"]
    if not isinstance(images, list) or not isinstance(videos, list) or not isinstance(errors, list):
        raise FingerprintPackageError("images, videos, and errors must be arrays")
    seen_labels: set[str] = set()
    common_versions = package["hash_library_versions"]

    for index, raw_image in enumerate(images):
        location = f"images[{index}]"
        image = _require_mapping(raw_image, location)
        _require_fields(
            image,
            {
                "reference_id", "reference_label", "sha256", "phash", "dhash",
                "whash", "ahash", "crop_resistant_phash", "original_width",
                "original_height", "width", "height", "aspect_ratio", "file_size",
                "format", "fingerprint_schema_version", "hash_library_versions",
                "normalization_version",
            },
            location,
        )
        _validate_label(image["reference_label"], location, seen_labels)
        _validate_filename_policy(image, location, include_original_filenames)
        sha256 = _require_hash(image["sha256"], HEX_64, f"{location}.sha256")
        if image["reference_id"] != f"image_sha256:{sha256}":
            raise FingerprintPackageError(f"{location}.reference_id does not match sha256")
        for field in ("phash", "dhash", "whash", "ahash"):
            _require_hash(image[field], HEX_16, f"{location}.{field}")
        crop_hashes = image["crop_resistant_phash"]
        if not isinstance(crop_hashes, list) or not crop_hashes:
            raise FingerprintPackageError(f"{location}.crop_resistant_phash must be non-empty")
        for crop_index, value in enumerate(crop_hashes):
            _require_hash(value, HEX_16, f"{location}.crop_resistant_phash[{crop_index}]")
        if crop_hashes != sorted(crop_hashes):
            raise FingerprintPackageError(f"{location}.crop_resistant_phash must be sorted")
        _validate_record_versions(image, common_versions, location)
        _validate_embedding(image.get("visual_embedding"), f"{location}.visual_embedding")

    for index, raw_video in enumerate(videos):
        location = f"videos[{index}]"
        video = _require_mapping(raw_video, location)
        _require_fields(
            video,
            {
                "reference_id", "reference_label", "sha256", "duration", "width",
                "height", "fps", "file_size", "format", "frame_interval_seconds",
                "frames", "fingerprint_schema_version", "hash_library_versions",
                "normalization_version",
            },
            location,
        )
        _validate_label(video["reference_label"], location, seen_labels)
        _validate_filename_policy(video, location, include_original_filenames)
        sha256 = _require_hash(video["sha256"], HEX_64, f"{location}.sha256")
        if video["reference_id"] != f"video_sha256:{sha256}":
            raise FingerprintPackageError(f"{location}.reference_id does not match sha256")
        _validate_record_versions(video, common_versions, location)
        frames = video["frames"]
        if not isinstance(frames, list) or not frames:
            raise FingerprintPackageError(f"{location}.frames must be non-empty")
        prior_timestamp = -1.0
        for frame_index, raw_frame in enumerate(frames):
            frame_location = f"{location}.frames[{frame_index}]"
            frame = _require_mapping(raw_frame, frame_location)
            _require_fields(frame, {"timestamp", "phash", "dhash", "whash"}, frame_location)
            timestamp = float(frame["timestamp"])
            if not math.isfinite(timestamp) or timestamp < 0 or timestamp <= prior_timestamp:
                raise FingerprintPackageError(
                    f"{frame_location}.timestamp must be finite and strictly increasing"
                )
            prior_timestamp = timestamp
            for field in ("phash", "dhash", "whash"):
                _require_hash(frame[field], HEX_16, f"{frame_location}.{field}")
            _validate_embedding(frame.get("visual_embedding"), f"{frame_location}.visual_embedding")

    for index, raw_error in enumerate(errors):
        location = f"errors[{index}]"
        error = _require_mapping(raw_error, location)
        _require_fields(error, {"reference_label", "message"}, location)
        _validate_label(error["reference_label"], location, seen_labels)
        _validate_filename_policy(error, location, include_original_filenames)
        if not isinstance(error["message"], str) or not error["message"]:
            raise FingerprintPackageError(f"{location}.message must be a non-empty string")

    try:
        json.dumps(package, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise FingerprintPackageError(f"package is not finite JSON: {exc}") from exc


def _validate_record_versions(
    record: dict[str, Any], root_versions: dict[str, Any], location: str
) -> None:
    if record["fingerprint_schema_version"] != FINGERPRINT_SCHEMA_VERSION:
        raise FingerprintPackageError(f"incompatible {location}.fingerprint_schema_version")
    if record["normalization_version"] != NORMALIZATION_VERSION:
        raise FingerprintPackageError(f"incompatible {location}.normalization_version")
    if record["hash_library_versions"] != root_versions:
        raise FingerprintPackageError(f"{location}.hash_library_versions differs from package root")


def load_fingerprint_package(
    package_path: str | Path,
    *,
    check_runtime: bool = True,
) -> tuple[dict[str, Any], bytes]:
    """Load UTF-8 JSON, validate it, and optionally verify local production runtime."""
    path = Path(package_path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise FingerprintPackageError(f"cannot read fingerprint package: {path}") from exc
    try:
        package = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FingerprintPackageError("reference_fingerprints.json is not valid UTF-8 JSON") from exc
    package = _require_mapping(package, "package")
    validate_fingerprint_package(package)
    if check_runtime:
        validate_runtime_compatibility(package)
    return package, raw


def import_fingerprint_package(
    package_path: str | Path,
    database_path: str | Path,
    *,
    check_runtime: bool = True,
    source_identity: str | None = None,
    case_id: str | None = None,
    package_filename: str | None = None,
) -> PackageImportSummary:
    """Atomically replace one source package's imported reference records."""
    path = Path(package_path).resolve(strict=False)
    package, raw = load_fingerprint_package(path, check_runtime=check_runtime)
    source_sha256 = hashlib.sha256(raw).hexdigest()
    source_path = source_identity.strip() if source_identity else str(path)
    requested_case_id = _normalize_case_id(case_id) if case_id is not None else None
    video_frame_count = sum(len(video["frames"]) for video in package["videos"])
    with open_database(database_path) as connection:
        existing = connection.execute(
            "SELECT * FROM fingerprint_packages WHERE source_path = ?", (source_path,)
        ).fetchone()
        if existing is not None and existing["source_sha256"] == source_sha256:
            case = connection.execute(
                "SELECT * FROM customer_cases WHERE package_id = ?",
                (existing["id"],),
            ).fetchone()
            if case is None:
                raise FingerprintPackageError(
                    "imported package is missing its customer case record"
                )
            if requested_case_id is not None and case["case_id"] != requested_case_id:
                raise FingerprintPackageError(
                    "the unchanged package is already attached to a different case"
                )
            return PackageImportSummary(
                int(existing["id"]), str(case["case_id"]), path, len(package["images"]),
                len(package["videos"]), video_frame_count, True,
            )
        if existing is not None:
            archived_source_path = (
                f"{source_path}#superseded:{existing['id']}:"
                f"{str(existing['source_sha256'])[:12]}"
            )
            connection.execute(
                "UPDATE fingerprint_packages SET source_path = ? WHERE id = ?",
                (archived_source_path, existing["id"]),
            )
            existing = None
        imported_at = datetime.now(timezone.utc).isoformat()
        cursor = connection.execute(
            """
            INSERT INTO fingerprint_packages (
                source_path, source_sha256, generator_version,
                fingerprint_schema_version, normalization_version,
                algorithm_metadata_json, library_versions_json,
                embedding_settings_json, include_original_filenames, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            _package_values(source_path, source_sha256, package, imported_at),
        )
        package_id = int(cursor.lastrowid)
        for image in package["images"]:
            connection.execute(
                """
                INSERT INTO package_image_references (
                    package_id, reference_id, reference_label, original_filename,
                    filename, sha256, width, height,
                    aspect_ratio, phash, dhash, whash, ahash,
                    crop_resistant_phash_json, visual_embedding_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    package_id, image["reference_id"], image["reference_label"],
                    image.get("original_filename"),
                    image.get("original_filename", image["reference_label"]),
                    image.get("sha256"), image["width"], image["height"],
                    image["aspect_ratio"], image["phash"], image["dhash"],
                    image["whash"], image["ahash"],
                    json.dumps(image["crop_resistant_phash"], separators=(",", ":")),
                    _json_optional(image.get("visual_embedding")),
                ),
            )
        for video in package["videos"]:
            cursor = connection.execute(
                """
                INSERT INTO package_video_references (
                    package_id, reference_id, reference_label, original_filename,
                    filename, sha256, duration,
                    width, height, fps, frame_interval
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    package_id, video["reference_id"], video["reference_label"],
                    video.get("original_filename"),
                    video.get("original_filename", video["reference_label"]),
                    video.get("sha256"), video["duration"], video["width"],
                    video["height"], video["fps"], video["frame_interval_seconds"],
                ),
            )
            package_video_id = int(cursor.lastrowid)
            connection.executemany(
                """
                INSERT INTO package_video_frames (
                    package_video_id, frame_index, timestamp, phash, dhash,
                    whash, visual_embedding_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (
                        package_video_id, frame_index, frame["timestamp"],
                        frame["phash"], frame["dhash"], frame["whash"],
                        _json_optional(frame.get("visual_embedding")),
                    )
                    for frame_index, frame in enumerate(video["frames"])
                ),
            )
        if requested_case_id is None:
            next_case_number = int(
                connection.execute(
                    "SELECT COALESCE(MAX(id), 0) + 1 FROM customer_cases"
                ).fetchone()[0]
            )
            resolved_case_id = f"CASE_{next_case_number:03d}"
            existing_case = None
        else:
            resolved_case_id = requested_case_id
            existing_case = connection.execute(
                "SELECT * FROM customer_cases WHERE case_id = ?",
                (resolved_case_id,),
            ).fetchone()
        resolved_filename = package_filename or path.name
        if existing_case is None:
            connection.execute(
                """
                INSERT INTO customer_cases (
                    case_id, package_id, package_filename, package_sha256,
                    imported_at, active, image_reference_count,
                    video_reference_count, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, 'ACTIVE', ?)
                """,
                (
                    resolved_case_id, package_id, resolved_filename,
                    source_sha256, imported_at, len(package["images"]),
                    len(package["videos"]), imported_at,
                ),
            )
        else:
            customer_case_id = int(existing_case["id"])
            connection.execute(
                """
                UPDATE customer_cases
                SET package_id = ?, package_filename = ?, package_sha256 = ?,
                    imported_at = ?, active = 1,
                    image_reference_count = ?, video_reference_count = ?,
                    status = 'ACTIVE', last_error = NULL, updated_at = ?
                WHERE id = ?
                """,
                (
                    package_id, resolved_filename, source_sha256, imported_at,
                    len(package["images"]), len(package["videos"]),
                    imported_at, customer_case_id,
                ),
            )
            connection.execute(
                "DELETE FROM case_archive_comparisons WHERE customer_case_id = ?",
                (customer_case_id,),
            )
            connection.execute(
                "UPDATE case_matches SET is_current = 0, updated_at = ? WHERE customer_case_id = ?",
                (imported_at, customer_case_id),
            )
        return PackageImportSummary(
            package_id, resolved_case_id, path, len(package["images"]), len(package["videos"]),
            video_frame_count, False,
        )


def list_customer_cases(database_path: str | Path) -> list[dict[str, Any]]:
    """Return persisted customer cases in creation order."""

    with open_database(database_path) as connection:
        return [dict(row) for row in connection.execute(
            "SELECT * FROM customer_cases ORDER BY id"
        )]


def set_customer_case_active(
    database_path: str | Path, case_id: str, *, active: bool
) -> bool:
    """Enable or disable one case without deleting its package or results."""

    with open_database(database_path) as connection:
        cursor = connection.execute(
            """
            UPDATE customer_cases
            SET active = ?, status = ?, updated_at = ?
            WHERE case_id = ?
            """,
            (
                int(active), "ACTIVE" if active else "DISABLED",
                datetime.now(timezone.utc).isoformat(), case_id,
            ),
        )
        return cursor.rowcount > 0


def get_customer_case(database_path: str | Path, case_id: str) -> dict[str, Any] | None:
    with open_database(database_path) as connection:
        row = connection.execute(
            "SELECT * FROM customer_cases WHERE case_id = ?", (case_id,)
        ).fetchone()
        return None if row is None else dict(row)


def _package_values(
    source_path: str, source_sha256: str, package: dict[str, Any], imported_at: str
) -> tuple[Any, ...]:
    return (
        source_path, source_sha256, package["generator_version"],
        package["fingerprint_schema_version"], package["normalization_version"],
        json.dumps(package["algorithm_metadata"], sort_keys=True, separators=(",", ":")),
        json.dumps(package["hash_library_versions"], sort_keys=True, separators=(",", ":")),
        json.dumps(package["settings"]["embedding"], sort_keys=True, separators=(",", ":")),
        int(package["settings"]["include_original_filenames"]),
        imported_at,
    )


def _json_optional(value: Any) -> str | None:
    return None if value is None else json.dumps(value, separators=(",", ":"))


def _normalize_case_id(value: str) -> str:
    normalized = value.strip().upper()
    if (
        not normalized
        or normalized in {".", ".."}
        or CASE_ID_PATTERN.fullmatch(normalized) is None
    ):
        raise FingerprintPackageError(
            "case_id must use only letters, numbers, dot, underscore, or hyphen"
        )
    return normalized
