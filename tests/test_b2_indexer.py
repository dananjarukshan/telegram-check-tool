"""Offline tests for resumable B2 image indexing."""

from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

from botocore.exceptions import ClientError
from PIL import Image

from app.b2_indexer import (
    extract_channel_name,
    extract_message_id,
    index_b2_images,
)
from app.config import AppConfig, load_config
from app.database import (
    MediaObjectRecord,
    get_latest_index_run,
    get_media_object,
    open_database,
    upsert_media_object,
)
from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    NORMALIZATION_VERSION,
    serialized_algorithm_metadata,
)


def current_fingerprint_fields() -> dict[str, str]:
    return {
        "fingerprint_spec_version": FINGERPRINT_SCHEMA_VERSION,
        "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
        "normalization_version": NORMALIZATION_VERSION,
        "algorithm_metadata_json": serialized_algorithm_metadata(),
        "fingerprint_upgrade_status": "complete",
    }


def configured_b2(tmp_path: Path) -> AppConfig:
    return load_config(
        project_root=tmp_path,
        environ={
            "B2_ENDPOINT_URL": "https://example.invalid",
            "B2_KEY_ID": "dummy-key-id-value",
            "B2_APPLICATION_KEY": "dummy-application-key-value",
            "B2_BUCKET_NAME": "example-bucket",
            "B2_ARCHIVE_PREFIX": "telegram-media/",
            "B2_INDEX_WORKERS": "2",
        },
    )


def png_bytes(color: str = "blue") -> bytes:
    output = BytesIO()
    Image.new("RGB", (40, 30), color).save(output, format="PNG")
    return output.getvalue()


def object_item(key: str, data: bytes, etag: str) -> dict:
    return {
        "Key": key,
        "Size": len(data),
        "ETag": f'"{etag}"',
        "LastModified": datetime(2026, 1, 2, tzinfo=timezone.utc),
    }


def mock_client(pages: list[dict], downloads: dict[str, bytes] | None = None) -> Mock:
    paginator = Mock()
    paginator.paginate.return_value = pages
    client = Mock()
    client.get_paginator.return_value = paginator

    payloads = downloads or {}

    def download_file(bucket: str, key: str, filename: str) -> None:
        Path(filename).write_bytes(payloads[key])

    client.download_file.side_effect = download_file
    return client


def test_pagination_beyond_one_thousand_objects(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    data = png_bytes()
    first_page = {
        "Contents": [
            object_item(
                f"telegram-media/channel/photos/message_{number}.jpg",
                data,
                f"etag-{number}",
            )
            for number in range(1000)
        ]
    }
    second_page = {
        "Contents": [
            object_item(
                f"telegram-media/channel/photos/message_{number}.jpg",
                data,
                f"etag-{number}",
            )
            for number in range(1000, 1005)
        ]
    }
    client = mock_client([first_page, second_page])

    summary = index_b2_images(config, dry_run=True, client=client)

    assert summary.total_seen == 1005
    assert len(summary.would_process) == 1005
    paginator = client.get_paginator.return_value
    paginator.paginate.assert_called_once_with(
        Bucket="example-bucket", Prefix="telegram-media/"
    )
    client.download_file.assert_not_called()


def test_only_supported_images_are_discovered(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    data = png_bytes()
    keys = [
        "telegram-media/c/photos/a.jpg",
        "telegram-media/c/photos/b.JPEG",
        "telegram-media/c/photos/c.png",
        "telegram-media/c/photos/d.webp",
        "telegram-media/c/photos/e.bmp",
        "telegram-media/c/videos/f.mp4",
        "telegram-media/c/photos/readme.txt",
    ]
    client = mock_client(
        [{"Contents": [object_item(key, data, key) for key in keys]}]
    )

    summary = index_b2_images(config, dry_run=True, client=client)

    assert summary.total_seen == 5
    assert [item.key for item in summary.would_process] == keys[:5]
    client.download_file.assert_not_called()


def test_existing_indexed_object_is_skipped(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    data = png_bytes()
    key = "telegram-media/channel/photos/message_1.png"
    with open_database(config.database_path) as connection:
        upsert_media_object(
            connection,
            MediaObjectRecord(
                object_key=key,
                file_size=len(data),
                etag="same-etag",
                sha256="a" * 64,
                phash="0" * 16,
                dhash="0" * 16,
                status="indexed",
                **current_fingerprint_fields(),
            ),
        )
    client = mock_client(
        [{"Contents": [object_item(key, data, "same-etag")]}], {key: data}
    )

    summary = index_b2_images(config, client=client)

    assert summary.indexed == 0
    assert summary.skipped_unchanged == 1
    client.download_file.assert_not_called()


def test_changed_etag_is_reindexed(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    old_data = png_bytes("blue")
    new_data = png_bytes("orange")
    key = "telegram-media/channel/photos/message_22.png"
    with open_database(config.database_path) as connection:
        upsert_media_object(
            connection,
            MediaObjectRecord(
                object_key=key,
                file_size=len(old_data),
                etag="old-etag",
                sha256="a" * 64,
                phash="0" * 16,
                dhash="0" * 16,
                status="indexed",
                **current_fingerprint_fields(),
            ),
        )
        original_id = get_media_object(connection, key)["id"]
    client = mock_client(
        [{"Contents": [object_item(key, new_data, "new-etag")]}],
        {key: new_data},
    )

    summary = index_b2_images(config, client=client, workers=1)

    with open_database(config.database_path) as connection:
        updated = get_media_object(connection, key)
    assert summary.indexed == 1
    assert updated["id"] == original_id
    assert updated["etag"] == "new-etag"
    assert updated["sha256"] != "a" * 64
    assert updated["status"] == "indexed"
    assert updated["channel_name"] == "channel"
    assert updated["message_id"] == 22
    assert updated["last_modified"] == "2026-01-02T00:00:00+00:00"


def test_corrupt_image_is_marked_error_and_temp_file_removed(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    corrupt = b"not a valid image"
    key = "telegram-media/broken-channel/photos/message_7.jpg"
    client = mock_client(
        [{"Contents": [object_item(key, corrupt, "broken-etag")]}],
        {key: corrupt},
    )

    summary = index_b2_images(config, client=client, workers=1)

    with open_database(config.database_path) as connection:
        row = get_media_object(connection, key)
    assert summary.errors == 1
    assert summary.bytes_processed == len(corrupt)
    assert row["status"] == "error"
    assert row["error_message"] == "Image decoding or hashing failed."
    assert list(config.temp_dir.iterdir()) == []


def test_successful_index_removes_temporary_file(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    data = png_bytes()
    key = "telegram-media/channel/photos/message_8.png"
    client = mock_client(
        [{"Contents": [object_item(key, data, "etag-8")]}], {key: data}
    )

    summary = index_b2_images(config, client=client, workers=1)

    assert summary.indexed == 1
    assert list(config.temp_dir.iterdir()) == []


def test_interruption_preserves_completed_rows(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    data = png_bytes()
    first_key = "telegram-media/channel/photos/message_10.png"
    second_key = "telegram-media/channel/photos/message_11.png"
    client = mock_client(
        [
            {
                "Contents": [
                    object_item(first_key, data, "etag-10"),
                    object_item(second_key, data, "etag-11"),
                ]
            }
        ]
    )

    def interrupt_second(bucket: str, key: str, filename: str) -> None:
        if key == second_key:
            raise KeyboardInterrupt
        Path(filename).write_bytes(data)

    client.download_file.side_effect = interrupt_second

    summary = index_b2_images(config, client=client, workers=1)

    with open_database(config.database_path) as connection:
        first = get_media_object(connection, first_key)
        second = get_media_object(connection, second_key)
        run = get_latest_index_run(connection)
    assert summary.interrupted is True
    assert summary.indexed == 1
    assert first["status"] == "indexed"
    assert second is None
    assert run["interrupted"] == 1


def test_channel_name_parsing() -> None:
    assert (
        extract_channel_name("telegram-media/my-channel/photos/message_123.jpg")
        == "my-channel"
    )
    assert extract_channel_name("telegram-media/my-channel/videos/a.mp4") is None


def test_message_id_parsing() -> None:
    assert (
        extract_message_id("telegram-media/channel/photos/message_12345.jpg")
        == 12345
    )
    assert extract_message_id("telegram-media/channel/photos/random-name.jpg") is None


def test_dry_run_and_normal_index_never_call_b2_mutations(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    data = png_bytes()
    key = "telegram-media/channel/photos/message_44.png"
    item = object_item(key, data, "etag-44")
    dry_client = mock_client([{"Contents": [item]}], {key: data})

    dry_summary = index_b2_images(
        config, client=dry_client, dry_run=True, limit=1
    )

    assert len(dry_summary.would_process) == 1
    dry_client.download_file.assert_not_called()

    normal_client = mock_client([{"Contents": [item]}], {key: data})
    normal_summary = index_b2_images(config, client=normal_client, workers=1)

    assert normal_summary.indexed == 1
    normal_client.download_file.assert_called_once()
    for method_name in (
        "put_object",
        "delete_object",
        "delete_objects",
        "copy_object",
        "upload_file",
        "create_bucket",
        "delete_bucket",
    ):
        getattr(normal_client, method_name).assert_not_called()


def test_limit_counts_only_changed_or_unindexed_images(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    data = png_bytes()
    existing_key = "telegram-media/channel/photos/message_50.png"
    first_new_key = "telegram-media/channel/photos/message_51.png"
    second_new_key = "telegram-media/channel/photos/message_52.png"
    with open_database(config.database_path) as connection:
        upsert_media_object(
            connection,
            MediaObjectRecord(
                object_key=existing_key,
                file_size=len(data),
                etag="etag-50",
                sha256="a" * 64,
                phash="0" * 16,
                dhash="0" * 16,
                status="indexed",
                **current_fingerprint_fields(),
            ),
        )
    client = mock_client(
        [
            {
                "Contents": [
                    object_item(existing_key, data, "etag-50"),
                    object_item(first_new_key, data, "etag-51"),
                    object_item(second_new_key, data, "etag-52"),
                ]
            }
        ]
    )

    summary = index_b2_images(config, client=client, dry_run=True, limit=1)

    assert summary.skipped_unchanged == 1
    assert [item.key for item in summary.would_process] == [first_new_key]
    client.download_file.assert_not_called()


def test_permanent_authorization_failure_stops_without_looping(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    data = png_bytes()
    keys = [
        "telegram-media/channel/photos/message_60.png",
        "telegram-media/channel/photos/message_61.png",
    ]
    client = mock_client(
        [{"Contents": [object_item(key, data, key) for key in keys]}]
    )
    client.download_file.side_effect = ClientError(
        {
            "Error": {"Code": "AccessDenied", "Message": "sensitive provider text"},
            "ResponseMetadata": {"HTTPStatusCode": 403},
        },
        "GetObject",
    )

    summary = index_b2_images(config, client=client, workers=1)

    assert summary.fatal_error is not None
    assert "authorization failed" in summary.fatal_error
    assert "sensitive provider text" not in summary.fatal_error
    assert client.download_file.call_count == 1
