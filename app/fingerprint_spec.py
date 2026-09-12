"""Compatibility contract shared with ReferenceFingerprintGenerator 1.2.0."""

from __future__ import annotations

import json
import platform
from importlib.metadata import PackageNotFoundError, version
from typing import Any


GENERATOR_VERSION = "1.2.0"
FINGERPRINT_SCHEMA_VERSION = "1.2.0"
NORMALIZATION_VERSION = "exif-transpose-rgb-white-v1"
EMBEDDING_PREPROCESSING_VERSION = "imagenet-rgb-224-v1"

HASH_SIZE = 8
PHASH_HIGHFREQ_FACTOR = 4
WHASH_MODE = "haar"
WHASH_REMOVE_MAX_HAAR_LL = True

CROP_LIMIT_SEGMENTS = None
CROP_SEGMENT_THRESHOLD = 128
CROP_MIN_SEGMENT_SIZE = 500
CROP_SEGMENTATION_IMAGE_SIZE = 300

DEFAULT_VIDEO_INTERVAL_SECONDS = 0.25

REQUIRED_LIBRARY_VERSIONS = {
    "Pillow": "12.3.0",
    "ImageHash": "4.3.2",
    "numpy": "2.2.6",
    "scipy": "1.15.3",
    "PyWavelets": "1.8.0",
    "imageio-ffmpeg": "0.6.0",
}


def algorithm_metadata() -> dict[str, Any]:
    """Return the exact normative generator algorithm metadata."""
    return {
        "sha256": {
            "algorithm": "SHA-256",
            "scope": "exact_file_bytes",
            "hex_characters": 64,
            "serialization": "lowercase_hex_no_prefix",
        },
        "phash": {
            "algorithm": "ImageHash.phash",
            "bits": 64,
            "hash_size": HASH_SIZE,
            "highfreq_factor": PHASH_HIGHFREQ_FACTOR,
            "hex_characters": 16,
            "serialization": "lowercase_hex_no_prefix",
        },
        "dhash": {
            "algorithm": "ImageHash.dhash_horizontal",
            "bits": 64,
            "hash_size": HASH_SIZE,
            "hex_characters": 16,
            "serialization": "lowercase_hex_no_prefix",
        },
        "whash": {
            "algorithm": "ImageHash.whash",
            "bits": 64,
            "hash_size": HASH_SIZE,
            "image_scale": None,
            "mode": WHASH_MODE,
            "remove_max_haar_ll": WHASH_REMOVE_MAX_HAAR_LL,
            "hex_characters": 16,
            "serialization": "lowercase_hex_no_prefix",
        },
        "ahash": {
            "algorithm": "ImageHash.average_hash",
            "bits": 64,
            "hash_size": HASH_SIZE,
            "hex_characters": 16,
            "serialization": "lowercase_hex_no_prefix",
        },
        "crop_resistant_phash": {
            "algorithm": "ImageHash.crop_resistant_hash_with_phash",
            "segment_hash_bits": 64,
            "limit_segments": CROP_LIMIT_SEGMENTS,
            "segment_threshold": CROP_SEGMENT_THRESHOLD,
            "min_segment_size": CROP_MIN_SEGMENT_SIZE,
            "segmentation_image_size": CROP_SEGMENTATION_IMAGE_SIZE,
            "serialization": "ascending_array_of_lowercase_16_character_hex",
        },
        "video_frames": {
            "decoder_pixel_format": "rgb24",
            "timestamp_origin_seconds": 0,
            "sampling_filter": "fps=fps=N/M:start_time=0:round=near:eof_action=pass",
            "frame_hashes": ["phash", "dhash", "whash"],
        },
    }


def serialized_algorithm_metadata() -> str:
    """Return the canonical compact form persisted with local index rows."""

    return json.dumps(algorithm_metadata(), sort_keys=True, separators=(",", ":"))


def _installed_version(distribution: str) -> str:
    try:
        return version(distribution)
    except PackageNotFoundError:
        return "not-installed"


def hash_library_versions(include_embedding: bool = False) -> dict[str, str]:
    """Return library metadata using the generator's exact field names."""
    versions = {
        "python": platform.python_version(),
        **{
            distribution: _installed_version(distribution)
            for distribution in REQUIRED_LIBRARY_VERSIONS
        },
    }
    try:
        import imageio_ffmpeg

        versions["ffmpeg"] = imageio_ffmpeg.get_ffmpeg_version()
    except Exception:
        versions["ffmpeg"] = "unavailable"
    if include_embedding:
        versions["onnxruntime"] = _installed_version("onnxruntime")
    return versions


def incompatible_runtime_versions(actual: dict[str, str]) -> list[str]:
    """Describe dependency mismatches that change generated fingerprints."""
    return [
        f"{name}={actual.get(name, 'missing')} (required {required})"
        for name, required in REQUIRED_LIBRARY_VERSIONS.items()
        if actual.get(name) != required
    ]
