"""Exact and perceptual hashing for local image files."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import imagehash
from PIL import Image, ImageOps


HASH_CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True, slots=True)
class ImageHashResult:
    """Hashes and image metadata derived without changing the source file."""

    sha256: str
    phash: str
    dhash: str
    file_size: int
    width: int
    height: int
    image_format: str


def calculate_sha256(file_path: str | Path) -> str:
    """Calculate SHA-256 from the original file bytes."""
    digest = hashlib.sha256()
    with Path(file_path).open("rb") as source:
        for chunk in iter(lambda: source.read(HASH_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def analyze_image(
    file_path: str | Path, *, sha256: str | None = None
) -> ImageHashResult:
    """Calculate hashes and normalized metadata for one image.

    EXIF orientation is applied to an in-memory image before perceptual hashing.
    The source file is opened read-only and is never rewritten.
    """
    path = Path(file_path)
    exact_hash = sha256 if sha256 is not None else calculate_sha256(path)
    file_size = path.stat().st_size

    with Image.open(path) as source:
        image_format = (source.format or path.suffix.lstrip(".")).upper()
        with ImageOps.exif_transpose(source) as oriented:
            with oriented.convert("RGB") as normalized:
                width, height = normalized.size
                perceptual_hash = str(imagehash.phash(normalized))
                difference_hash = str(imagehash.dhash(normalized))

    return ImageHashResult(
        sha256=exact_hash,
        phash=perceptual_hash,
        dhash=difference_hash,
        file_size=file_size,
        width=width,
        height=height,
        image_format=image_format,
    )
