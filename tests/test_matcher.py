"""Offline tests for provider-independent image matching."""

import shutil
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw

from app.database import MediaObjectRecord, open_database, upsert_media_object
from app.hashing import ImageHashResult, analyze_image
from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    NORMALIZATION_VERSION,
    serialized_algorithm_metadata,
)
from app.matcher import (
    HashValues,
    MatchThresholds,
    MatchType,
    compare_hashes,
    hamming_distance,
    match_database,
)
from app.reference_indexer import index_reference_images


def create_reference_image(path: Path) -> None:
    image = Image.new("RGB", (160, 120), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((10, 10, 75, 65), fill="navy")
    draw.ellipse((85, 18, 145, 78), fill="gold", outline="black", width=4)
    draw.polygon(((25, 110), (80, 72), (130, 110)), fill="crimson")
    draw.line((0, 90, 159, 30), fill="lime", width=5)
    image.save(path)


def create_unrelated_image(path: Path) -> None:
    image = Image.new("RGB", (160, 120), "black")
    draw = ImageDraw.Draw(image)
    for x in range(0, 160, 16):
        draw.rectangle((x, 0, x + 7, 119), fill="white")
    draw.rectangle((45, 35, 115, 85), fill="cyan")
    image.save(path)


def current_fingerprint_fields() -> dict[str, str]:
    return {
        "fingerprint_spec_version": FINGERPRINT_SCHEMA_VERSION,
        "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
        "normalization_version": NORMALIZATION_VERSION,
        "algorithm_metadata_json": serialized_algorithm_metadata(),
        "fingerprint_upgrade_status": "complete",
    }


def hash_values(result: ImageHashResult) -> HashValues:
    return HashValues(
        sha256=result.sha256,
        phash=result.phash,
        dhash=result.dhash,
    )


def test_generated_exact_resized_recompressed_and_unrelated_images(
    tmp_path: Path,
) -> None:
    reference_path = tmp_path / "reference.png"
    exact_path = tmp_path / "exact.png"
    resized_path = tmp_path / "resized.png"
    recompressed_path = tmp_path / "recompressed.jpg"
    unrelated_path = tmp_path / "unrelated.png"
    create_reference_image(reference_path)
    shutil.copyfile(reference_path, exact_path)
    create_unrelated_image(unrelated_path)

    with Image.open(reference_path) as image:
        image.resize((120, 90)).save(resized_path)
        image.save(recompressed_path, format="JPEG", quality=78)

    reference = hash_values(analyze_image(reference_path))
    exact = compare_hashes(reference, hash_values(analyze_image(exact_path)))
    resized = compare_hashes(reference, hash_values(analyze_image(resized_path)))
    recompressed = compare_hashes(
        reference, hash_values(analyze_image(recompressed_path))
    )
    unrelated = compare_hashes(reference, hash_values(analyze_image(unrelated_path)))

    assert exact.match_type is MatchType.EXACT
    assert exact.sha256_exact is True
    assert resized.match_type in {
        MatchType.PERCEPTUAL_STRONG,
        MatchType.PERCEPTUAL_REVIEW,
    }
    assert resized.sha256_exact is False
    assert recompressed.match_type in {
        MatchType.PERCEPTUAL_STRONG,
        MatchType.PERCEPTUAL_REVIEW,
    }
    assert recompressed.sha256_exact is False
    assert unrelated.match_type is None
    assert unrelated.phash_distance > MatchThresholds().phash_review_max


def test_exact_sha256_overrides_perceptual_classification() -> None:
    reference = HashValues("same", "0000000000000000", "0000000000000000")
    media = HashValues("same", "ffffffffffffffff", "ffffffffffffffff")

    result = compare_hashes(reference, media)

    assert result.match_type is MatchType.EXACT
    assert result.phash_distance == 64
    assert result.dhash_distance == 64


def test_thresholds_are_configurable() -> None:
    reference = HashValues("reference", "0000000000000000", "0000000000000000")
    media = HashValues("media", "000000000000007f", "000000000000000f")

    default_result = compare_hashes(reference, media)
    relaxed_result = compare_hashes(
        reference, media, MatchThresholds(phash_strong_max=7, phash_review_max=10)
    )
    strict_result = compare_hashes(
        reference, media, MatchThresholds(phash_strong_max=3, phash_review_max=6)
    )

    assert default_result.phash_distance == 7
    assert default_result.dhash_distance == 4
    assert default_result.match_type is MatchType.PERCEPTUAL_REVIEW
    assert relaxed_result.match_type is MatchType.PERCEPTUAL_STRONG
    assert strict_result.match_type is None


def test_hamming_distance_uses_bits_not_hex_characters() -> None:
    assert hamming_distance("0000", "000f") == 4


def test_media_and_match_schema(tmp_path: Path) -> None:
    database_path = tmp_path / "media_index.db"

    with open_database(database_path) as connection:
        media_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(media_objects)")
        }
        match_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(matches)")
        }

    assert {
        "id",
        "object_key",
        "channel_name",
        "message_id",
        "file_size",
        "etag",
        "last_modified",
        "width",
        "height",
        "image_format",
        "sha256",
        "phash",
        "dhash",
        "status",
        "indexed_at",
        "error_message",
        "fingerprint_schema_version",
        "normalization_version",
        "algorithm_metadata_json",
        "fingerprint_upgrade_status",
        "object_version_id",
        "telegram_entity_id",
        "channel_title",
        "username",
        "source_link",
        "message_date",
        "message_link",
    } <= media_columns
    assert match_columns == {
        "id",
        "reference_id",
        "media_id",
        "match_type",
        "sha256_exact",
        "phash_distance",
        "dhash_distance",
        "created_at",
    }


def test_database_matching_stores_exact_pair_only_once(tmp_path: Path) -> None:
    reference_dir = tmp_path / "references"
    reference_dir.mkdir()
    reference_path = reference_dir / "reference.png"
    create_reference_image(reference_path)
    database_path = tmp_path / "data" / "media_index.db"
    index_reference_images(reference_dir, database_path)
    result = analyze_image(reference_path)
    indexed_at = datetime.now(timezone.utc).isoformat()

    with open_database(database_path) as connection:
        upsert_media_object(
            connection,
            MediaObjectRecord(
                object_key="archive/channel/reference.png",
                channel_name="Example Channel",
                message_id=123,
                file_size=result.file_size,
                etag="offline-fixture",
                last_modified=indexed_at,
                width=result.width,
                height=result.height,
                image_format=result.image_format,
                sha256=result.sha256,
                phash=result.phash,
                dhash=result.dhash,
                status="INDEXED",
                indexed_at=indexed_at,
                **current_fingerprint_fields(),
            ),
        )

    first = match_database(database_path)
    second = match_database(database_path)

    with open_database(database_path) as connection:
        rows = connection.execute("SELECT * FROM matches").fetchall()

    assert first.exact_matches == 1
    assert second.exact_matches == 1
    assert len(rows) == 1
    assert rows[0]["match_type"] == "EXACT"
    assert rows[0]["sha256_exact"] == 1
    assert rows[0]["phash_distance"] == 0
    assert rows[0]["dhash_distance"] == 0


def test_database_matching_with_no_archive_media_is_safe(tmp_path: Path) -> None:
    summary = match_database(tmp_path / "media_index.db")

    assert summary.media_count == 0
    assert summary.comparisons == 0
    assert summary.stored_matches == 0


def test_matching_progress_reports_exact_and_perceptual_counts(
    tmp_path: Path,
) -> None:
    reference_dir = tmp_path / "references"
    reference_dir.mkdir()
    reference_path = reference_dir / "reference.png"
    create_reference_image(reference_path)
    database_path = tmp_path / "data" / "media_index.db"
    index_reference_images(reference_dir, database_path)
    result = analyze_image(reference_path)
    indexed_at = datetime.now(timezone.utc).isoformat()
    with open_database(database_path) as connection:
        upsert_media_object(
            connection,
            MediaObjectRecord(
                object_key="archive/channel/reference.png",
                sha256=result.sha256,
                phash=result.phash,
                dhash=result.dhash,
                status="indexed",
                indexed_at=indexed_at,
                **current_fingerprint_fields(),
            ),
        )
    progress = []

    summary = match_database(
        database_path,
        progress_callback=progress.append,
        progress_interval=1,
    )

    assert summary.exact_matches == 1
    assert progress
    assert progress[-1].references_completed == 1
    assert progress[-1].exact_matches == 1
    assert progress[-1].perceptual_matches == 0
    assert progress[-1].elapsed_seconds >= 0
