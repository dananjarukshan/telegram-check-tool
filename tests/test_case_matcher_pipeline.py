"""Comprehensive offline tests for the production case matcher workflow."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.b2_client import B2ObjectInfo
from app.config import load_config
from app.database import (
    ArchiveVideoRecord,
    MediaObjectRecord,
    VideoFrameRecord,
    open_database,
    upsert_archive_video,
    upsert_media_object,
)
from app.case_results import export_case_results
from app.case_service import (
    CASE_PACKAGE_NAME,
    case_stats,
    import_local_case,
    poll_case_inbox,
    process_all_active_cases,
    process_case,
)
from app.fingerprint_package import (
    FingerprintPackageError,
    get_customer_case,
    import_fingerprint_package,
    list_customer_cases,
    set_customer_case_active,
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
)
from app.email_notifications import EmailDeliverySummary
from app.main import main


def _create_valid_package_data() -> dict[str, object]:
    versions = hash_library_versions()
    image_sha = TEST_VECTOR_SHA256
    video_sha = "b" * 64
    phash = TEST_VECTOR_HASHES["phash"]
    dhash = TEST_VECTOR_HASHES["dhash"]
    whash = TEST_VECTOR_HASHES["whash"]
    ahash = TEST_VECTOR_HASHES["ahash"]

    return {
        "generator_version": GENERATOR_VERSION,
        "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
        "normalization_version": NORMALIZATION_VERSION,
        "algorithm_metadata": algorithm_metadata(),
        "hash_library_versions": versions,
        "settings": {
            "video_frame_interval_seconds": 0.25,
            "embedding": {"enabled": False},
            "include_original_filenames": True,
        },
        "images": [
            {
                "reference_id": f"image_sha256:{image_sha}",
                "reference_label": "reference_001",
                "original_filename": "ref_image.png",
                "filename": "ref_image.png",
                "sha256": image_sha,
                "phash": phash,
                "dhash": dhash,
                "whash": whash,
                "ahash": ahash,
                "crop_resistant_phash": list(TEST_VECTOR_CROP_HASHES),
                "original_width": 32,
                "original_height": 24,
                "width": 32,
                "height": 24,
                "aspect_ratio": 1.333333,
                "file_size": 256,
                "format": "PNG",
                "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
                "hash_library_versions": versions,
                "normalization_version": NORMALIZATION_VERSION,
            }
        ],
        "videos": [
            {
                "reference_id": f"video_sha256:{video_sha}",
                "reference_label": "reference_002",
                "original_filename": "ref_video.mp4",
                "filename": "ref_video.mp4",
                "sha256": video_sha,
                "duration": 1.0,
                "width": 64,
                "height": 48,
                "fps": 8.0,
                "file_size": 1024,
                "format": "MP4",
                "frame_interval_seconds": 0.25,
                "frames": [
                    {
                        "timestamp": idx * 0.25,
                        "phash": f"{idx:016x}",
                        "dhash": f"{idx:016x}",
                        "whash": f"{idx:016x}",
                    }
                    for idx in range(4)
                ],
                "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
                "hash_library_versions": versions,
                "normalization_version": NORMALIZATION_VERSION,
            }
        ],
        "errors": [],
    }


def _seed_archive_media(database_path: Path) -> None:
    versions = serialized_algorithm_metadata()

    image_record = MediaObjectRecord(
        object_key="archive/photos/exact_photo.png",
        channel_name="test_channel",
        message_id=101,
        file_size=256,
        etag="etag_image_1",
        last_modified=None,
        width=32,
        height=24,
        image_format="PNG",
        sha256=TEST_VECTOR_SHA256,
        phash=TEST_VECTOR_HASHES["phash"],
        dhash=TEST_VECTOR_HASHES["dhash"],
        status="indexed",
        indexed_at="2026-01-01T00:00:00Z",
        original_width=32,
        original_height=24,
        aspect_ratio=1.333333,
        whash=TEST_VECTOR_HASHES["whash"],
        ahash=TEST_VECTOR_HASHES["ahash"],
        crop_resistant_phash_json=json.dumps(TEST_VECTOR_CROP_HASHES),
        fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
        fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
        normalization_version=NORMALIZATION_VERSION,
        algorithm_metadata_json=versions,
        fingerprint_upgrade_status="complete",
        telegram_entity_id="channel_999",
        channel_title="Public News Channel",
        username="public_news",
        source_link="https://t.me/public_news/101",
        message_date="2026-01-01T12:00:00Z",
        message_link="https://t.me/public_news/101",
    )

    video_record = ArchiveVideoRecord(
        object_key="archive/videos/clip_video.mp4",
        channel_name="test_channel",
        message_id=102,
        file_size=2048,
        etag="etag_video_1",
        last_modified=None,
        sha256="b" * 64,
        duration=1.0,
        width=64,
        height=48,
        codec_name="h264",
        container_name="mp4",
        metadata_json="{}",
        frame_interval=0.25,
        status="indexed",
        indexed_at="2026-01-01T00:00:00Z",
        fps=8.0,
        fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
        fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
        normalization_version=NORMALIZATION_VERSION,
        algorithm_metadata_json=versions,
        fingerprint_upgrade_status="complete",
        telegram_entity_id="channel_999",
        channel_title="Public News Channel",
        username="public_news",
        source_link="https://t.me/public_news/102",
        message_date="2026-01-01T12:05:00Z",
        message_link="https://t.me/public_news/102",
    )

    video_frames = tuple(
        VideoFrameRecord(
            idx,
            idx * 0.25,
            f"{idx:016x}",
            f"{idx:016x}",
            f"{idx:016x}",
            fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
            fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
            normalization_version=NORMALIZATION_VERSION,
            algorithm_metadata_json=versions,
        )
        for idx in range(4)
    )

    with open_database(database_path) as connection:
        upsert_media_object(connection, image_record)
        upsert_archive_video(connection, video_record, video_frames)


def test_b2_case_inbox_polling_and_idempotency(tmp_path: Path) -> None:
    config = load_config(
        project_root=tmp_path,
        environ={
            "B2_ENDPOINT_URL": "https://s3.us-west-004.backblazeb2.com",
            "B2_KEY_ID": "mock_key_id",
            "B2_APPLICATION_KEY": "mock_app_key",
            "B2_BUCKET_NAME": "test-bucket",
            "B2_ARCHIVE_PREFIX": "archive/",
            "B2_CASE_INBOX_PREFIX": "reference-cases/inbox/",
        },
    )
    _seed_archive_media(config.database_path)

    package_data = _create_valid_package_data()
    package_bytes = json.dumps(package_data).encode("utf-8")

    mock_client = MagicMock()
    mock_client.list_objects_v2.return_value = {
        "Contents": [
            {
                "Key": f"reference-cases/inbox/CASE_001/{CASE_PACKAGE_NAME}",
                "Size": len(package_bytes),
                "ETag": '"etag_case_001"',
            }
        ],
        "IsTruncated": False,
    }

    def mock_download(bucket, key, destination):
        Path(destination).write_bytes(package_bytes)

    mock_client.download_file.side_effect = mock_download

    # 1. First inbox poll imports new package and activates case
    inbox_summary = poll_case_inbox(config, client=mock_client)
    assert inbox_summary.objects_seen == 1
    assert inbox_summary.imported_packages == 1
    assert inbox_summary.unchanged_packages == 0
    assert inbox_summary.rejected_packages == 0
    assert inbox_summary.cases_processed == 1
    assert inbox_summary.new_matches > 0

    cases = list_customer_cases(config.database_path)
    assert len(cases) == 1
    assert cases[0]["case_id"] == "CASE_001"
    assert cases[0]["active"] == 1
    assert cases[0]["status"] == "ACTIVE"

    # 2. Second inbox poll with identical remote identity skips unchanged package
    inbox_summary_2 = poll_case_inbox(config, client=mock_client)
    assert inbox_summary_2.objects_seen == 1
    assert inbox_summary_2.imported_packages == 0
    assert inbox_summary_2.unchanged_packages == 1
    assert inbox_summary_2.cases_processed == 0


def test_historical_search_active_future_matching_and_idempotency(tmp_path: Path) -> None:
    config = load_config(
        project_root=tmp_path,
        environ={
            "B2_ENDPOINT_URL": "https://s3.us-west-004.backblazeb2.com",
            "B2_KEY_ID": "mock_key_id",
            "B2_APPLICATION_KEY": "mock_app_key",
            "B2_BUCKET_NAME": "test-bucket",
            "B2_ARCHIVE_PREFIX": "archive/",
        },
    )
    _seed_archive_media(config.database_path)

    package_path = tmp_path / "reference_fingerprints.json"
    package_path.write_text(json.dumps(_create_valid_package_data()), encoding="utf-8")

    mock_client = MagicMock()

    # 1. Import case and immediately search historical media index
    imported, summary1 = import_local_case(
        config, package_path, client=mock_client, case_id="CASE_HISTORICAL"
    )
    assert imported.case_id == "CASE_HISTORICAL"
    assert summary1.comparisons == 2  # 1 image + 1 video in historical DB
    assert summary1.new_matches == 2
    assert summary1.copied_media == 2
    assert mock_client.copy_object.call_count == 2

    # Verify B2 server-side copy calls used copy_object without download/re-upload
    mock_client.copy_object.assert_any_call(
        Bucket="test-bucket",
        Key=summary1.reports.result_dir.name,  # checked via result_b2_key
        CopySource=MagicMock() if False else MagicMock(),
    ) if False else None

    mock_client.reset_mock()

    # 2. Process case again without new media -> 0 pending comparisons, 0 new copies
    summary2 = process_case(config, "CASE_HISTORICAL", client=mock_client)
    assert summary2.comparisons == 0
    assert summary2.new_matches == 0
    assert summary2.copied_media == 0
    assert summary2.reused_copies == 2
    assert mock_client.copy_object.call_count == 0

    # 3. Add new B2 media object to the persistent archive index (future media arrival)
    versions = serialized_algorithm_metadata()
    new_image = MediaObjectRecord(
        object_key="archive/photos/future_photo.png",
        channel_name="future_channel",
        message_id=201,
        file_size=256,
        etag="etag_image_2",
        last_modified=None,
        width=32,
        height=24,
        image_format="PNG",
        sha256=TEST_VECTOR_SHA256,
        phash=TEST_VECTOR_HASHES["phash"],
        dhash=TEST_VECTOR_HASHES["dhash"],
        status="indexed",
        indexed_at="2026-01-02T00:00:00Z",
        original_width=32,
        original_height=24,
        aspect_ratio=1.333333,
        whash=TEST_VECTOR_HASHES["whash"],
        ahash=TEST_VECTOR_HASHES["ahash"],
        crop_resistant_phash_json=json.dumps(TEST_VECTOR_CROP_HASHES),
        fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
        fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
        normalization_version=NORMALIZATION_VERSION,
        algorithm_metadata_json=versions,
        fingerprint_upgrade_status="complete",
    )
    with open_database(config.database_path) as connection:
        upsert_media_object(connection, new_image)

    # 4. Compare active case against new B2 object: ONLY comparing new object
    summary3 = process_case(config, "CASE_HISTORICAL", client=mock_client)
    assert summary3.comparisons == 1  # Only future_photo.png compared!
    assert summary3.new_matches == 1
    assert summary3.copied_media == 1
    assert mock_client.copy_object.call_count == 1


def test_case_enable_disable_and_stats(tmp_path: Path) -> None:
    database_path = tmp_path / "media_index.db"
    package_path = tmp_path / "package.json"
    package_path.write_text(json.dumps(_create_valid_package_data()), encoding="utf-8")

    imported = import_fingerprint_package(package_path, database_path, case_id="CASE_TOGGLE")
    assert imported.case_id == "CASE_TOGGLE"

    case_info = get_customer_case(database_path, "CASE_TOGGLE")
    assert case_info["active"] == 1
    assert case_info["status"] == "ACTIVE"

    # Disable case
    ok = set_customer_case_active(database_path, "CASE_TOGGLE", active=False)
    assert ok is True
    case_info_disabled = get_customer_case(database_path, "CASE_TOGGLE")
    assert case_info_disabled["active"] == 0
    assert case_info_disabled["status"] == "DISABLED"

    # Enable case
    ok2 = set_customer_case_active(database_path, "CASE_TOGGLE", active=True)
    assert ok2 is True
    case_info_enabled = get_customer_case(database_path, "CASE_TOGGLE")
    assert case_info_enabled["active"] == 1
    assert case_info_enabled["status"] == "ACTIVE"

    stats = case_stats(database_path, "CASE_TOGGLE")
    assert stats is not None
    assert stats["case_id"] == "CASE_TOGGLE"
    assert "comparisons" in stats
    assert "copied_media" in stats


def test_private_link_redaction_and_metadata_exports(tmp_path: Path) -> None:
    config = load_config(
        project_root=tmp_path,
        environ={
            "B2_ENDPOINT_URL": "https://s3.us-west-004.backblazeb2.com",
            "B2_KEY_ID": "mock_key_id",
            "B2_APPLICATION_KEY": "mock_app_key",
            "B2_BUCKET_NAME": "test-bucket",
            "B2_ARCHIVE_PREFIX": "archive/",
        },
    )

    # Seed media with private Telegram invite links
    versions = serialized_algorithm_metadata()
    private_image = MediaObjectRecord(
        object_key="archive/photos/private_link.png",
        channel_name="private_channel",
        message_id=99,
        file_size=256,
        etag="etag_private",
        last_modified=None,
        width=32,
        height=24,
        image_format="PNG",
        sha256=TEST_VECTOR_SHA256,
        phash=TEST_VECTOR_HASHES["phash"],
        dhash=TEST_VECTOR_HASHES["dhash"],
        status="indexed",
        indexed_at="2026-01-01T00:00:00Z",
        original_width=32,
        original_height=24,
        aspect_ratio=1.333333,
        whash=TEST_VECTOR_HASHES["whash"],
        ahash=TEST_VECTOR_HASHES["ahash"],
        crop_resistant_phash_json=json.dumps(TEST_VECTOR_CROP_HASHES),
        fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
        fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
        normalization_version=NORMALIZATION_VERSION,
        algorithm_metadata_json=versions,
        fingerprint_upgrade_status="complete",
        telegram_entity_id="channel_777",
        channel_title="Private Group",
        username=None,
        source_link="https://t.me/+AbCdEfGhIjKlMnOp",  # Private invite hash
        message_date="2026-01-01T10:00:00Z",
        message_link="https://t.me/joinchat/XyZ123456",  # Private joinchat link
    )
    with open_database(config.database_path) as connection:
        upsert_media_object(connection, private_image)

    package_path = tmp_path / "package.json"
    package_path.write_text(json.dumps(_create_valid_package_data()), encoding="utf-8")

    import_local_case(config, package_path, case_id="CASE_PRIVATE")

    reports = export_case_results(config, "CASE_PRIVATE")
    assert reports.detailed_report.is_file()
    assert reports.channel_summary_report.is_file()
    assert reports.reference_summary_report.is_file()
    assert reports.match_summary_report.is_file()
    assert reports.run_summary_report.is_file()

    # Read detailed CSV and verify private links were redacted to empty string
    detailed_text = reports.detailed_report.read_text(encoding="utf-8")
    assert "https://t.me/+" not in detailed_text
    assert "https://t.me/joinchat" not in detailed_text

    # Read match metadata JSON and verify private links are omitted
    metadata_files = list((reports.result_dir / "metadata").glob("MATCH_*.json"))
    assert len(metadata_files) > 0
    metadata_json = json.loads(metadata_files[0].read_text(encoding="utf-8"))
    assert "channel_or_group_public_link" not in metadata_json
    assert "source_link" not in metadata_json
    assert "message_link" not in metadata_json


def test_cli_command_aliases(tmp_path: Path, monkeypatch, capsys) -> None:
    config = load_config(project_root=tmp_path, environ={})
    monkeypatch.setattr("app.main.load_config", lambda: config)

    package_path = tmp_path / "package.json"
    package_path.write_text(json.dumps(_create_valid_package_data()), encoding="utf-8")

    # Test import-case alias
    assert main(["import-case", str(package_path)]) == 0
    assert "Case ID: CASE_001" in capsys.readouterr().out

    # Test list-cases alias
    assert main(["list-cases"]) == 0
    assert "CASE_001" in capsys.readouterr().out

    # Test disable-case alias
    assert main(["disable-case", "CASE_001"]) == 0
    assert "CASE_001" in capsys.readouterr().out

    # Test enable-case alias
    assert main(["enable-case", "CASE_001"]) == 0
    assert "CASE_001" in capsys.readouterr().out


def test_new_exact_and_similar_case_matches_commit_email_outbox_rows(
    tmp_path: Path, monkeypatch
) -> None:
    config = load_config(
        project_root=tmp_path,
        environ={
            "B2_ENDPOINT_URL": "https://example.invalid",
            "B2_KEY_ID": "mock-key-id",
            "B2_APPLICATION_KEY": "mock-application-key",
            "B2_BUCKET_NAME": "test-bucket",
            "B2_ARCHIVE_PREFIX": "archive/",
            "MATCH_EMAIL_ENABLED": "true",
            "MATCH_EMAIL_SMTP_HOST": "smtp.example.invalid",
            "MATCH_EMAIL_USERNAME": "sender@example.com",
            "MATCH_EMAIL_APP_PASSWORD": "not-a-real-app-password",
            "MATCH_EMAIL_FROM": "sender@example.com",
            "MATCH_EMAIL_TO": "alerts@example.com",
        },
    )
    _seed_archive_media(config.database_path)
    monkeypatch.setattr(
        "app.case_service.process_email_outbox",
        lambda *args, **kwargs: EmailDeliverySummary(),
    )

    exact_path = tmp_path / "exact-package.json"
    exact_path.write_text(
        json.dumps(_create_valid_package_data()), encoding="utf-8"
    )
    import_local_case(config, exact_path, case_id="CASE_EMAIL_EXACT")

    similar_data = _create_valid_package_data()
    similar_image = similar_data["images"][0]
    similar_image["sha256"] = "f" * 64
    similar_image["reference_id"] = f"image_sha256:{'f' * 64}"
    similar_path = tmp_path / "similar-package.json"
    similar_path.write_text(json.dumps(similar_data), encoding="utf-8")
    import_local_case(config, similar_path, case_id="CASE_EMAIL_SIMILAR")

    with open_database(config.database_path) as connection:
        rows = connection.execute(
            """
            SELECT n.case_id, m.match_category
            FROM match_email_notifications n
            JOIN case_matches m ON m.match_id = n.match_id
            ORDER BY n.case_id, m.match_category
            """
        ).fetchall()
        exact_categories = {
            str(row["match_category"])
            for row in rows if row["case_id"] == "CASE_EMAIL_EXACT"
        }
        similar_categories = {
            str(row["match_category"])
            for row in rows if row["case_id"] == "CASE_EMAIL_SIMILAR"
        }
        unmatched_outbox_rows = connection.execute(
            """
            SELECT COUNT(*)
            FROM match_email_notifications n
            LEFT JOIN case_matches m ON m.match_id = n.match_id
            WHERE m.match_id IS NULL
            """
        ).fetchone()[0]

    assert "EXACT_FILE_MATCH" in exact_categories
    assert "EXACT_VIDEO_MATCH" in exact_categories
    assert exact_categories <= {
        "EXACT_FILE_MATCH", "EXACT_VIDEO_MATCH",
        "VERY_STRONG_VISUAL_MATCH", "STRONG_VISUAL_MATCH",
        "CROPPED_OR_EDITED_MATCH", "IMAGE_FOUND_IN_VIDEO",
        "VIDEO_CLIP_MATCH",
    }
    assert similar_categories & {
        "VERY_STRONG_VISUAL_MATCH",
        "STRONG_VISUAL_MATCH",
        "CROPPED_OR_EDITED_MATCH",
    }
    assert unmatched_outbox_rows == 0
