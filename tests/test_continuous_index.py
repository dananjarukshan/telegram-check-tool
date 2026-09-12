from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

from PIL import Image

from app.config import load_config
from app.continuous_index import continuous_index
from app.database import open_database


def _png(color: str) -> bytes:
    output = BytesIO()
    Image.new("RGB", (24, 18), color).save(output, format="PNG")
    return output.getvalue()


def _item(key: str, payload: bytes, etag: str) -> dict[str, object]:
    return {
        "Key": key,
        "Size": len(payload),
        "ETag": f'"{etag}"',
        "LastModified": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }


def test_continuous_index_discovers_incremental_objects_and_resumes(tmp_path: Path) -> None:
    config = load_config(
        project_root=tmp_path,
        environ={
            "B2_ENDPOINT_URL": "https://example.invalid",
            "B2_KEY_ID": "dummy",
            "B2_APPLICATION_KEY": "dummy",
            "B2_BUCKET_NAME": "bucket",
            "B2_ARCHIVE_PREFIX": "telegram-media/",
            "IMAGE_WORKERS": "1",
            "VIDEO_WORKERS": "1",
            "B2_SCAN_INTERVAL_MINUTES": "0.000001",
        },
    )
    first_key = "telegram-media/Folder Name/photos/message_11.png"
    second_key = "telegram-media/Folder Name/photos/message_12.png"
    payloads = {first_key: _png("red"), second_key: _png("blue")}
    first = _item(first_key, payloads[first_key], "etag-1")
    second = _item(second_key, payloads[second_key], "etag-2")

    paginator = Mock()
    paginator.paginate.side_effect = [
        [{"Contents": [first]}],
        [{"Contents": [first]}],
        [{"Contents": [first, second]}],
        [{"Contents": [first, second]}],
    ]
    client = Mock()
    client.get_paginator.return_value = paginator
    client.download_file.side_effect = (
        lambda bucket, key, filename: Path(filename).write_bytes(payloads[key])
    )
    client.head_object.side_effect = lambda **kwargs: {
        "VersionId": f"version-{kwargs['Key'].rsplit('_', 1)[-1]}",
        "Metadata": {
            "telegram-entity-id": "-100123456",
            "channel-title": "Example Public Channel",
            "telegram-username": "example_public",
            "message-id": kwargs["Key"].rsplit("_", 1)[-1].split(".")[0],
            "message-date": "2026-01-01T00:00:00+00:00",
        },
    }
    cycles = []

    summary = continuous_index(
        config,
        client=client,
        max_cycles=2,
        cycle_callback=cycles.append,
    )

    assert summary.cycles_completed == 2
    assert [(cycle.new_images_indexed, cycle.objects_already_indexed) for cycle in cycles] == [
        (1, 0), (1, 1),
    ]
    assert client.download_file.call_count == 2
    assert client.head_object.call_count == 2
    assert list(config.temp_dir.iterdir()) == []
    with open_database(config.database_path) as connection:
        rows = connection.execute(
            """
            SELECT object_key, telegram_entity_id, channel_title, username,
                   message_id, message_link, fingerprint_schema_version,
                   fingerprint_upgrade_status
            FROM media_objects ORDER BY object_key
            """
        ).fetchall()
        cycle_count = connection.execute(
            "SELECT COUNT(*) FROM continuous_index_cycles"
        ).fetchone()[0]
    assert len(rows) == 2
    assert cycle_count == 2
    assert rows[0]["telegram_entity_id"] == "-100123456"
    assert rows[0]["channel_title"] == "Example Public Channel"
    assert rows[0]["username"] == "example_public"
    assert rows[0]["message_link"] == "https://t.me/example_public/11"
    assert rows[0]["fingerprint_schema_version"] == "1.2.0"
    assert rows[0]["fingerprint_upgrade_status"] == "complete"
