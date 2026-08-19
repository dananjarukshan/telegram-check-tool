"""Offline tests for exact and perceptual image hashing."""

from pathlib import Path

import imagehash
from PIL import Image, ImageDraw

from app.hashing import analyze_image, calculate_sha256


def create_pattern_image(path: Path, size: tuple[int, int] = (128, 96)) -> None:
    """Create a deterministic image with useful perceptual structure."""
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((8, 8, size[0] // 2, size[1] // 2), fill="navy")
    draw.ellipse(
        (size[0] // 2, size[1] // 3, size[0] - 8, size[1] - 8),
        fill="gold",
        outline="black",
        width=3,
    )
    draw.line((0, size[1] - 1, size[0] - 1, 0), fill="red", width=4)
    image.save(path)


def test_sha256_is_deterministic(tmp_path: Path) -> None:
    image_path = tmp_path / "pattern.png"
    create_pattern_image(image_path)

    assert calculate_sha256(image_path) == calculate_sha256(image_path)


def test_phash_is_deterministic(tmp_path: Path) -> None:
    image_path = tmp_path / "pattern.png"
    create_pattern_image(image_path)

    assert analyze_image(image_path).phash == analyze_image(image_path).phash


def test_dhash_is_deterministic(tmp_path: Path) -> None:
    image_path = tmp_path / "pattern.png"
    create_pattern_image(image_path)

    assert analyze_image(image_path).dhash == analyze_image(image_path).dhash


def test_resized_compressed_image_has_different_sha256(tmp_path: Path) -> None:
    original_path = tmp_path / "original.png"
    variant_path = tmp_path / "variant.jpg"
    create_pattern_image(original_path)

    with Image.open(original_path) as original:
        original.resize((96, 72)).save(variant_path, format="JPEG", quality=82)

    assert calculate_sha256(original_path) != calculate_sha256(variant_path)


def test_visually_similar_image_has_close_perceptual_hashes(tmp_path: Path) -> None:
    original_path = tmp_path / "original.png"
    variant_path = tmp_path / "variant.jpg"
    create_pattern_image(original_path)

    with Image.open(original_path) as original:
        original.resize((96, 72)).save(variant_path, format="JPEG", quality=82)

    original_result = analyze_image(original_path)
    variant_result = analyze_image(variant_path)
    phash_distance = imagehash.hex_to_hash(original_result.phash) - imagehash.hex_to_hash(
        variant_result.phash
    )
    dhash_distance = imagehash.hex_to_hash(original_result.dhash) - imagehash.hex_to_hash(
        variant_result.dhash
    )

    assert phash_distance <= 12
    assert dhash_distance <= 12


def test_exif_orientation_does_not_modify_source_file(tmp_path: Path) -> None:
    image_path = tmp_path / "oriented.jpg"
    image = Image.new("RGB", (40, 20), "purple")
    exif = Image.Exif()
    exif[274] = 6
    image.save(image_path, format="JPEG", exif=exif)
    original_bytes = image_path.read_bytes()

    result = analyze_image(image_path)

    assert image_path.read_bytes() == original_bytes
    assert (result.width, result.height) == (20, 40)
    assert result.sha256 == calculate_sha256(image_path)
