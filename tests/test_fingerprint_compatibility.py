from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import logging
import re
from pathlib import Path
from unittest.mock import Mock

import imagehash
import pytest
from PIL import Image

from app.database import (
    ArchiveVideoRecord,
    MediaObjectRecord,
    VideoFrameRecord,
    open_database,
    upsert_archive_video,
    upsert_media_object,
)
from app.fingerprint_package import (
    FingerprintPackageError,
    import_fingerprint_package,
    list_customer_cases,
    set_customer_case_active,
    validate_fingerprint_package,
    validate_runtime_compatibility,
)
from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    GENERATOR_VERSION,
    NORMALIZATION_VERSION,
    algorithm_metadata,
    hash_library_versions,
    serialized_algorithm_metadata,
)
from app.fingerprint_test_vector import (
    TEST_VECTOR_CROP_HASHES,
    TEST_VECTOR_HASHES,
    TEST_VECTOR_SHA256,
    TEST_VECTOR_VIDEO_HASHES,
    TEST_VECTOR_VIDEO_TIMESTAMPS,
    build_test_image,
    load_canonical_test_image_bytes,
    write_canonical_test_video,
)
from app.hashing import analyze_image, analyze_image_bytes, normalize_pil_image
from app.video_processing import analyze_video
from app.package_matcher import match_fingerprint_package
from app.b2_indexer import index_b2_images
from app.config import load_config


HEX_16 = re.compile(r"^[0-9a-f]{16}$")


def _png_bytes(image: Image.Image) -> bytes:
    from io import BytesIO

    output = BytesIO()
    image.save(output, format="PNG", compress_level=9, optimize=False)
    return output.getvalue()


def _distance(first: str, second: str) -> int:
    return imagehash.hex_to_hash(first) - imagehash.hex_to_hash(second)


def test_shared_canonical_image_vector_is_byte_exact() -> None:
    data = load_canonical_test_image_bytes()
    result = analyze_image_bytes(data, filename_suffix=".png")

    assert hashlib.sha256(data).hexdigest() == TEST_VECTOR_SHA256
    assert result.sha256 == TEST_VECTOR_SHA256
    assert result.phash == TEST_VECTOR_HASHES["phash"]
    assert result.dhash == TEST_VECTOR_HASHES["dhash"]
    assert result.whash == TEST_VECTOR_HASHES["whash"]
    assert result.ahash == TEST_VECTOR_HASHES["ahash"]
    assert list(result.crop_resistant_phash) == TEST_VECTOR_CROP_HASHES
    assert all(HEX_16.fullmatch(value) for value in (
        result.phash, result.dhash, result.whash, result.ahash,
        *result.crop_resistant_phash,
    ))


def test_exif_transpose_and_transparency_normalization() -> None:
    pattern = build_test_image()
    stored = pattern.transpose(Image.Transpose.ROTATE_90)
    exif = stored.getexif()
    exif[274] = 6
    from io import BytesIO

    encoded = BytesIO()
    stored.save(encoded, format="PNG", exif=exif)
    oriented = analyze_image_bytes(encoded.getvalue(), filename_suffix=".png")
    assert (oriented.original_width, oriented.original_height) == (72, 96)
    assert (oriented.width, oriented.height) == (96, 72)
    assert oriented.phash == TEST_VECTOR_HASHES["phash"]

    transparent = Image.new("RGBA", (3, 2), (12, 34, 56, 0))
    transparent.putpixel((2, 1), (7, 8, 9, 255))
    normalized = normalize_pil_image(transparent)
    assert normalized.mode == "RGB"
    assert normalized.getpixel((0, 0)) == (255, 255, 255)
    assert normalized.getpixel((2, 1)) == (7, 8, 9)


def test_resize_jpeg_and_crop_candidates_follow_reference_boundaries(tmp_path: Path) -> None:
    pattern = build_test_image()
    original_path = tmp_path / "original.png"
    resized_path = tmp_path / "resized.png"
    first_jpeg = tmp_path / "quality-95.jpg"
    second_jpeg = tmp_path / "quality-55.jpg"
    pattern.save(original_path, format="PNG", compress_level=9, optimize=False)
    pattern.resize((384, 288), Image.Resampling.LANCZOS).save(resized_path)
    pattern.save(first_jpeg, format="JPEG", quality=95, subsampling=0)
    with Image.open(first_jpeg) as image:
        image.save(second_jpeg, format="JPEG", quality=55, subsampling=2)

    original = analyze_image(original_path)
    resized = analyze_image(resized_path)
    assert original.sha256 != resized.sha256
    assert _distance(original.phash, resized.phash) <= 6
    assert _distance(original.dhash, resized.dhash) <= 6
    assert _distance(original.whash, resized.whash) <= 6

    jpeg_95 = analyze_image(first_jpeg)
    jpeg_55 = analyze_image(second_jpeg)
    assert jpeg_95.sha256 != jpeg_55.sha256
    assert _distance(jpeg_95.phash, jpeg_55.phash) <= 8
    assert _distance(jpeg_95.dhash, jpeg_55.dhash) <= 8
    assert _distance(jpeg_95.whash, jpeg_55.whash) <= 8

    large = pattern.resize((480, 360), Image.Resampling.NEAREST)
    large_path = tmp_path / "large.png"
    crop_path = tmp_path / "crop.png"
    large.save(large_path)
    large.crop((12, 9, 468, 351)).save(crop_path)
    whole = analyze_image(large_path)
    cropped = analyze_image(crop_path)
    assert min(
        _distance(first, second)
        for first in whole.crop_resistant_phash
        for second in cropped.crop_resistant_phash
    ) <= 10


def test_video_timestamps_and_frame_hashes_match_reference_vector(tmp_path: Path) -> None:
    path = tmp_path / "short.mp4"
    write_canonical_test_video(path)
    result = analyze_video(path, 0.25)
    assert (result.probe.duration, result.probe.width, result.probe.height, result.probe.fps) == (
        1.0, 96, 64, 8.0,
    )
    assert [frame.timestamp for frame in result.frames] == TEST_VECTOR_VIDEO_TIMESTAMPS
    assert [
        (frame.phash, frame.dhash, frame.whash) for frame in result.frames
    ] == TEST_VECTOR_VIDEO_HASHES


def _privacy_package() -> dict[str, object]:
    result = analyze_image_bytes(load_canonical_test_image_bytes(), filename_suffix=".png")
    versions = hash_library_versions()
    image = {
        "reference_id": f"image_sha256:{result.sha256}",
        "reference_label": "reference_001",
        "sha256": result.sha256,
        "phash": result.phash,
        "dhash": result.dhash,
        "whash": result.whash,
        "ahash": result.ahash,
        "crop_resistant_phash": list(result.crop_resistant_phash),
        "original_width": result.original_width,
        "original_height": result.original_height,
        "width": result.width,
        "height": result.height,
        "aspect_ratio": result.aspect_ratio,
        "file_size": result.file_size,
        "format": result.image_format,
        "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
        "hash_library_versions": versions,
        "normalization_version": NORMALIZATION_VERSION,
    }
    duplicate = {**image, "reference_label": "reference_002"}
    return {
        "generator_version": GENERATOR_VERSION,
        "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
        "normalization_version": NORMALIZATION_VERSION,
        "algorithm_metadata": algorithm_metadata(),
        "hash_library_versions": versions,
        "settings": {
            "video_frame_interval_seconds": 0.25,
            "embedding": {"enabled": False},
            "include_original_filenames": False,
        },
        "images": [image, duplicate],
        "videos": [],
        "errors": [],
    }


def test_windows_generator_ffmpeg_build_imports_on_linux_checker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _privacy_package()
    package_versions = package["hash_library_versions"]
    assert isinstance(package_versions, dict)
    package_versions["ffmpeg"] = "7.1-essentials_build-www.gyan.dev"
    checker_versions = deepcopy(package_versions)
    checker_versions["ffmpeg"] = "7.0.2-static"
    monkeypatch.setattr(
        "app.fingerprint_package.hash_library_versions",
        lambda include_embedding=False: checker_versions,
    )
    path = tmp_path / "reference_fingerprints.json"
    path.write_text(json.dumps(package), encoding="utf-8")

    summary = import_fingerprint_package(path, tmp_path / "media_index.db")

    assert summary.images == 2
    assert summary.case_id == "CASE_001"


def test_identical_fingerprint_schema_and_spec_are_accepted() -> None:
    validate_fingerprint_package(_privacy_package())


def test_wrong_fingerprint_schema_version_is_rejected() -> None:
    package = _privacy_package()
    package["fingerprint_schema_version"] = "1.1.0"

    with pytest.raises(FingerprintPackageError, match="fingerprint_schema_version"):
        validate_fingerprint_package(package)


def test_wrong_normalization_version_is_rejected() -> None:
    package = _privacy_package()
    package["normalization_version"] = "different-normalization-v1"

    with pytest.raises(FingerprintPackageError, match="normalization_version"):
        validate_fingerprint_package(package)


def test_wrong_hash_size_is_rejected() -> None:
    package = _privacy_package()
    package["algorithm_metadata"]["phash"]["hash_size"] = 16

    with pytest.raises(FingerprintPackageError, match="algorithm_metadata"):
        validate_fingerprint_package(package)


@pytest.mark.parametrize(
    ("algorithm", "setting", "incompatible_value"),
    [
        ("phash", "highfreq_factor", 8),
        ("dhash", "algorithm", "ImageHash.dhash_vertical"),
        ("whash", "mode", "db4"),
    ],
)
def test_wrong_perceptual_hash_settings_are_rejected(
    algorithm: str, setting: str, incompatible_value: object
) -> None:
    package = _privacy_package()
    package["algorithm_metadata"][algorithm][setting] = incompatible_value

    with pytest.raises(FingerprintPackageError, match="algorithm_metadata"):
        validate_fingerprint_package(package)


def test_incompatible_video_frame_sampling_specification_is_rejected() -> None:
    package = _privacy_package()
    package["algorithm_metadata"]["video_frames"]["sampling_filter"] = (
        "fps=fps=N/M:start_time=0:round=down"
    )

    with pytest.raises(FingerprintPackageError, match="algorithm_metadata"):
        validate_fingerprint_package(package)


def test_different_ffmpeg_build_string_is_accepted_with_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    package = _privacy_package()
    package_versions = package["hash_library_versions"]
    assert isinstance(package_versions, dict)
    package_versions["ffmpeg"] = "7.1-essentials_build-www.gyan.dev"
    checker_versions = deepcopy(package_versions)
    checker_versions["ffmpeg"] = "7.0.2-static"
    monkeypatch.setattr(
        "app.fingerprint_package.hash_library_versions",
        lambda include_embedding=False: checker_versions,
    )
    caplog.set_level(logging.WARNING, logger="app.fingerprint_package")

    validate_runtime_compatibility(package)

    assert "Reference package FFmpeg runtime differs" in caplog.text
    assert "Compatibility accepted" in caplog.text


def test_privacy_package_imports_without_embeddings_or_filenames(tmp_path: Path) -> None:
    path = tmp_path / "reference_fingerprints.json"
    path.write_text(json.dumps(_privacy_package()), encoding="utf-8")
    database_path = tmp_path / "media_index.db"
    summary = import_fingerprint_package(path, database_path)
    assert summary.images == 2
    assert summary.case_id == "CASE_001"
    with open_database(database_path) as connection:
        rows = connection.execute(
            "SELECT reference_label, original_filename FROM package_image_references ORDER BY id"
        ).fetchall()
    assert [(row["reference_label"], row["original_filename"]) for row in rows] == [
        ("reference_001", None), ("reference_002", None),
    ]
    customer_case = list_customer_cases(database_path)[0]
    assert customer_case["case_id"] == "CASE_001"
    assert customer_case["package_filename"] == "reference_fingerprints.json"
    assert customer_case["package_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert customer_case["active"] == 1
    assert customer_case["image_reference_count"] == 2
    assert customer_case["video_reference_count"] == 0


def test_changed_package_at_same_path_creates_a_new_case(tmp_path: Path) -> None:
    path = tmp_path / "reference_fingerprints.json"
    first_package = _privacy_package()
    path.write_text(json.dumps(first_package), encoding="utf-8")
    database_path = tmp_path / "media_index.db"
    first = import_fingerprint_package(path, database_path)
    unchanged = import_fingerprint_package(path, database_path)
    second_package = _privacy_package()
    second_package["settings"]["video_frame_interval_seconds"] = 0.5
    path.write_text(json.dumps(second_package), encoding="utf-8")
    second = import_fingerprint_package(path, database_path)

    assert first.case_id == "CASE_001"
    assert unchanged.case_id == "CASE_001"
    assert unchanged.unchanged is True
    assert second.case_id == "CASE_002"
    assert second.package_id != first.package_id
    assert [case["case_id"] for case in list_customer_cases(database_path)] == [
        "CASE_001", "CASE_002",
    ]


def test_no_match_diagnostic_distinguishes_incomplete_index(tmp_path: Path) -> None:
    path = tmp_path / "reference_fingerprints.json"
    path.write_text(json.dumps(_privacy_package()), encoding="utf-8")
    database_path = tmp_path / "media_index.db"
    imported = import_fingerprint_package(path, database_path)
    with open_database(database_path) as connection:
        upsert_media_object(
            connection,
            MediaObjectRecord(
                object_key="archive/far.png",
                file_size=10,
                etag="far-etag",
                sha256="0" * 64,
                phash="0" * 16,
                dhash="0" * 16,
                whash="0" * 16,
                ahash="0" * 16,
                crop_resistant_phash_json="[]",
                status="indexed",
                fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
                fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
                normalization_version=NORMALIZATION_VERSION,
                algorithm_metadata_json=serialized_algorithm_metadata(),
                fingerprint_upgrade_status="complete",
            ),
        )
    summary = match_fingerprint_package(database_path, imported.package_id)
    assert summary.no_confident_matches == 2
    with open_database(database_path) as connection:
        rows = connection.execute(
            """
            SELECT reference_label, closest_phash_candidate,
                   closest_dhash_candidate, index_coverage_complete, reason
            FROM fingerprint_no_match_diagnostics ORDER BY reference_label
            """
        ).fetchall()
    assert [row["reference_label"] for row in rows] == [
        "reference_001", "reference_002",
    ]
    assert all(row["index_coverage_complete"] == 0 for row in rows)
    assert all(row["closest_phash_candidate"] == "image:archive/far.png" for row in rows)
    assert all(row["closest_dhash_candidate"] == "image:archive/far.png" for row in rows)
    assert all(str(row["reason"]).startswith("INCOMPLETE_INDEX:") for row in rows)
    assert set_customer_case_active(database_path, "CASE_001", active=False)
    try:
        match_fingerprint_package(database_path, imported.package_id)
    except ValueError as error:
        assert "inactive" in str(error)
    else:
        raise AssertionError("inactive case was matched")


def test_incompatible_persisted_fingerprint_is_marked_pending(tmp_path: Path) -> None:
    database_path = tmp_path / "media_index.db"
    with open_database(database_path) as connection:
        upsert_media_object(
            connection,
            MediaObjectRecord(
                object_key="archive/image.png",
                file_size=10,
                etag="etag",
                status="indexed",
                fingerprint_spec_version="1.1.0",
                fingerprint_schema_version="1.1.0",
                normalization_version=NORMALIZATION_VERSION,
                algorithm_metadata_json=serialized_algorithm_metadata(),
                fingerprint_upgrade_status="complete",
            ),
        )
    with open_database(database_path) as connection:
        row = connection.execute(
            "SELECT fingerprint_upgrade_status FROM media_objects"
        ).fetchone()
    assert row["fingerprint_upgrade_status"] == "pending"


def test_customer_video_exact_and_clip_categories_require_sha_or_multiple_frames(
    tmp_path: Path,
) -> None:
    versions = hash_library_versions()
    hashes = [f"{index:016x}" for index in range(4)]
    video_sha = "a" * 64
    package = {
        "generator_version": GENERATOR_VERSION,
        "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
        "normalization_version": NORMALIZATION_VERSION,
        "algorithm_metadata": algorithm_metadata(),
        "hash_library_versions": versions,
        "settings": {
            "video_frame_interval_seconds": 0.25,
            "embedding": {"enabled": False},
            "include_original_filenames": False,
        },
        "images": [],
        "videos": [{
            "reference_id": f"video_sha256:{video_sha}",
            "reference_label": "reference_001",
            "sha256": video_sha,
            "duration": 1.0,
            "width": 96,
            "height": 64,
            "fps": 8.0,
            "file_size": 100,
            "format": "MP4",
            "frame_interval_seconds": 0.25,
            "frames": [
                {"timestamp": index * 0.25, "phash": value,
                 "dhash": value, "whash": value}
                for index, value in enumerate(hashes)
            ],
            "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
            "hash_library_versions": versions,
            "normalization_version": NORMALIZATION_VERSION,
        }],
        "errors": [],
    }
    package_path = tmp_path / "video_fingerprints.json"
    package_path.write_text(json.dumps(package), encoding="utf-8")
    database_path = tmp_path / "media_index.db"
    imported = import_fingerprint_package(package_path, database_path)
    frames = tuple(
        VideoFrameRecord(
            index,
            index * 0.25,
            value,
            value,
            value,
            fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
            fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
            normalization_version=NORMALIZATION_VERSION,
            algorithm_metadata_json=serialized_algorithm_metadata(),
        )
        for index, value in enumerate(hashes)
    )

    def archive(key: str, sha256: str) -> ArchiveVideoRecord:
        return ArchiveVideoRecord(
            object_key=key,
            channel_name="Example Channel",
            message_id=7,
            file_size=100,
            etag=key,
            last_modified=None,
            sha256=sha256,
            duration=1.0,
            width=96,
            height=64,
            codec_name="h264",
            container_name="mp4",
            metadata_json="{}",
            frame_interval=0.25,
            status="indexed",
            indexed_at="now",
            fps=8.0,
            fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
            fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
            normalization_version=NORMALIZATION_VERSION,
            algorithm_metadata_json=serialized_algorithm_metadata(),
            fingerprint_upgrade_status="complete",
        )

    with open_database(database_path) as connection:
        upsert_archive_video(connection, archive("exact.mp4", video_sha), frames)
        upsert_archive_video(connection, archive("clip.mp4", "b" * 64), frames)
    match_fingerprint_package(database_path, imported.package_id)
    with open_database(database_path) as connection:
        categories = {
            row[0] for row in connection.execute(
                "SELECT match_category FROM fingerprint_match_results"
            )
        }
    assert categories == {"EXACT_VIDEO_MATCH", "VIDEO_CLIP_MATCH"}


def test_incompatible_supplied_package_blocks_b2_before_listing(tmp_path: Path) -> None:
    config = load_config(
        project_root=tmp_path,
        environ={
            "B2_ENDPOINT_URL": "https://example.invalid",
            "B2_KEY_ID": "dummy",
            "B2_APPLICATION_KEY": "dummy",
            "B2_BUCKET_NAME": "bucket",
            "B2_ARCHIVE_PREFIX": "telegram-media/",
        },
    )
    config.reference_fingerprints_path.parent.mkdir(parents=True)
    incompatible = _privacy_package()
    incompatible["fingerprint_schema_version"] = "1.1.0"
    config.reference_fingerprints_path.write_text(
        json.dumps(incompatible), encoding="utf-8"
    )
    client = Mock()
    with pytest.raises(FingerprintPackageError, match="fingerprint_schema_version"):
        index_b2_images(config, client=client)
    client.get_paginator.assert_not_called()
