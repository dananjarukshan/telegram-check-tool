"""Generator-compatible exact and perceptual hashing for image files."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

import imagehash
from PIL import Image, ImageOps

from app.fingerprint_spec import (
    CROP_LIMIT_SEGMENTS,
    CROP_MIN_SEGMENT_SIZE,
    CROP_SEGMENTATION_IMAGE_SIZE,
    CROP_SEGMENT_THRESHOLD,
    FINGERPRINT_SCHEMA_VERSION,
    HASH_SIZE,
    NORMALIZATION_VERSION,
    PHASH_HIGHFREQ_FACTOR,
    WHASH_MODE,
    WHASH_REMOVE_MAX_HAAR_LL,
    serialized_algorithm_metadata,
)


HASH_CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True, slots=True)
class ImageHashResult:
    """All compatibility fingerprints and normalized image metadata."""

    sha256: str
    phash: str
    dhash: str
    whash: str
    ahash: str
    crop_resistant_phash: tuple[str, ...]
    file_size: int
    original_width: int
    original_height: int
    width: int
    height: int
    aspect_ratio: float
    image_format: str
    fingerprint_spec_version: str = FINGERPRINT_SCHEMA_VERSION
    fingerprint_schema_version: str = FINGERPRINT_SCHEMA_VERSION
    normalization_version: str = NORMALIZATION_VERSION
    algorithm_metadata_json: str = serialized_algorithm_metadata()
    visual_embedding: tuple[float, ...] | None = None


def calculate_sha256(file_path: str | Path) -> str:
    """Calculate lowercase SHA-256 from exact original file bytes."""
    digest = hashlib.sha256()
    with Path(file_path).open("rb") as source:
        for chunk in iter(lambda: source.read(HASH_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_pil_image(image: Image.Image) -> Image.Image:
    """Apply the exact exif-transpose-rgb-white-v1 normalization."""
    oriented = ImageOps.exif_transpose(image)
    has_alpha = "A" in oriented.getbands() or "transparency" in oriented.info
    if has_alpha:
        rgba = oriented.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        rgb = Image.alpha_composite(background, rgba).convert("RGB")
    else:
        rgb = oriented.convert("RGB")
    rgb.load()
    return rgb


def basic_perceptual_hashes(image: Image.Image) -> dict[str, str]:
    """Hash a normalized still image or decoded RGB video frame."""
    return {
        "phash": str(
            imagehash.phash(
                image,
                hash_size=HASH_SIZE,
                highfreq_factor=PHASH_HIGHFREQ_FACTOR,
            )
        ).lower(),
        "dhash": str(imagehash.dhash(image, hash_size=HASH_SIZE)).lower(),
        "whash": str(
            imagehash.whash(
                image,
                hash_size=HASH_SIZE,
                image_scale=None,
                mode=WHASH_MODE,
                remove_max_haar_ll=WHASH_REMOVE_MAX_HAAR_LL,
            )
        ).lower(),
    }


def image_perceptual_hashes(image: Image.Image) -> dict[str, Any]:
    """Return the exact generator still-image fingerprint fields."""
    hashes: dict[str, Any] = basic_perceptual_hashes(image)
    hashes["ahash"] = str(
        imagehash.average_hash(image, hash_size=HASH_SIZE)
    ).lower()
    crop_hash = imagehash.crop_resistant_hash(
        image,
        hash_func=lambda segment: imagehash.phash(
            segment,
            hash_size=HASH_SIZE,
            highfreq_factor=PHASH_HIGHFREQ_FACTOR,
        ),
        limit_segments=CROP_LIMIT_SEGMENTS,
        segment_threshold=CROP_SEGMENT_THRESHOLD,
        min_segment_size=CROP_MIN_SEGMENT_SIZE,
        segmentation_image_size=CROP_SEGMENTATION_IMAGE_SIZE,
    )
    hashes["crop_resistant_phash"] = tuple(
        sorted(str(segment_hash).lower() for segment_hash in crop_hash.segment_hashes)
    )
    return hashes


def analyze_image_bytes(
    data: bytes,
    *,
    filename_suffix: str = "",
    sha256: str | None = None,
    embedder: Any | None = None,
) -> ImageHashResult:
    """Analyze one immutable byte snapshot with generator-compatible rules."""
    exact_hash = sha256 or hashlib.sha256(data).hexdigest()
    with Image.open(BytesIO(data)) as source:
        original_width, original_height = source.size
        image_format = (source.format or filename_suffix.lstrip(".")).upper()
        source.seek(0)
        normalized = normalize_pil_image(source)
    hashes = image_perceptual_hashes(normalized)
    embedding = None
    if embedder is not None:
        embedding = tuple(float(value) for value in embedder.embed(normalized))
    return ImageHashResult(
        sha256=exact_hash,
        phash=hashes["phash"],
        dhash=hashes["dhash"],
        whash=hashes["whash"],
        ahash=hashes["ahash"],
        crop_resistant_phash=hashes["crop_resistant_phash"],
        file_size=len(data),
        original_width=original_width,
        original_height=original_height,
        width=normalized.width,
        height=normalized.height,
        aspect_ratio=round(normalized.width / normalized.height, 9),
        image_format=image_format,
        visual_embedding=embedding,
    )


def analyze_image(
    file_path: str | Path,
    *,
    sha256: str | None = None,
    embedder: Any | None = None,
) -> ImageHashResult:
    """Read an image once, then calculate all compatible fingerprints."""
    path = Path(file_path)
    return analyze_image_bytes(
        path.read_bytes(),
        filename_suffix=path.suffix,
        sha256=sha256,
        embedder=embedder,
    )
