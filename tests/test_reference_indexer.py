"""Offline tests for SQLite-backed reference image indexing."""

from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

from app.database import get_reference_image, get_reference_stats, open_database
from app.hashing import calculate_sha256
from app.reference_indexer import index_reference_images


def save_image(path: Path, color: str = "blue") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (48, 32), color).save(path)


def test_identical_file_is_not_duplicated(tmp_path: Path) -> None:
    reference_dir = tmp_path / "references"
    database_path = tmp_path / "data" / "media_index.db"
    save_image(reference_dir / "nested" / "photo.png")

    first = index_reference_images(reference_dir, database_path)
    second = index_reference_images(reference_dir, database_path)

    assert (first.found, first.indexed, first.skipped, first.failed) == (1, 1, 0, 0)
    assert (second.found, second.indexed, second.skipped, second.failed) == (1, 0, 1, 0)
    with open_database(database_path) as connection:
        stats = get_reference_stats(connection)
        row = get_reference_image(connection, "nested/photo.png")
    assert stats.total_images == 1
    assert row is not None
    assert row["filename"] == "photo.png"
    assert row["file_size"] == (reference_dir / "nested" / "photo.png").stat().st_size
    assert (row["width"], row["height"]) == (48, 32)
    assert row["image_format"] == "PNG"
    assert row["sha256"] == calculate_sha256(reference_dir / "nested" / "photo.png")
    assert len(row["sha256"]) == 64
    assert len(row["phash"]) == 16
    assert len(row["dhash"]) == 16
    assert datetime.fromisoformat(row["indexed_at"]).tzinfo is not None


def test_modified_file_is_reindexed_without_duplicate(tmp_path: Path) -> None:
    reference_dir = tmp_path / "references"
    database_path = tmp_path / "data" / "media_index.db"
    image_path = reference_dir / "photo.png"
    save_image(image_path, "blue")
    index_reference_images(reference_dir, database_path)

    with open_database(database_path) as connection:
        original = get_reference_image(connection, "photo.png")
        original_id = original["id"]
        original_sha256 = original["sha256"]

    save_image(image_path, "orange")
    summary = index_reference_images(reference_dir, database_path)

    with open_database(database_path) as connection:
        updated = get_reference_image(connection, "photo.png")
        stats = get_reference_stats(connection)
    assert (summary.indexed, summary.skipped, summary.failed) == (1, 0, 0)
    assert updated["id"] == original_id
    assert updated["sha256"] != original_sha256
    assert stats.total_images == 1


def test_corrupt_image_does_not_crash_batch(tmp_path: Path) -> None:
    reference_dir = tmp_path / "references"
    database_path = tmp_path / "data" / "media_index.db"
    save_image(reference_dir / "valid.png")
    (reference_dir / "broken.jpg").write_bytes(b"not a real image")

    summary = index_reference_images(reference_dir, database_path)

    assert (summary.found, summary.indexed, summary.skipped, summary.failed) == (2, 1, 0, 1)
    assert summary.failures[0].file_path == "broken.jpg"
    with open_database(database_path) as connection:
        assert get_reference_stats(connection).total_images == 1


def test_unsupported_files_are_ignored(tmp_path: Path) -> None:
    reference_dir = tmp_path / "references"
    reference_dir.mkdir()
    (reference_dir / "notes.txt").write_text("not an image", encoding="utf-8")
    database_path = tmp_path / "data" / "media_index.db"

    summary = index_reference_images(reference_dir, database_path)

    assert (summary.found, summary.indexed, summary.failed) == (0, 0, 0)


@pytest.mark.parametrize("extension", [".jpg", ".jpeg", ".png", ".webp", ".bmp"])
def test_supported_image_type_is_indexed(tmp_path: Path, extension: str) -> None:
    reference_dir = tmp_path / "references"
    image_path = reference_dir / f"sample{extension}"
    save_image(image_path)

    summary = index_reference_images(
        reference_dir, tmp_path / "data" / "media_index.db"
    )

    assert (summary.found, summary.indexed, summary.failed) == (1, 1, 0)


def test_database_schema_contains_required_columns(tmp_path: Path) -> None:
    database_path = tmp_path / "data" / "media_index.db"

    with open_database(database_path) as connection:
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(reference_images)")
        }

    assert {
        "id",
        "file_path",
        "filename",
        "file_size",
        "width",
        "height",
        "image_format",
        "sha256",
        "phash",
        "dhash",
        "indexed_at",
        "fingerprint_schema_version",
        "normalization_version",
        "algorithm_metadata_json",
        "fingerprint_upgrade_status",
    } <= columns
