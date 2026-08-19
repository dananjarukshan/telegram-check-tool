"""End-to-end offline tests for the resumable full pipeline."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from threading import Event
from unittest.mock import Mock

from PIL import Image, ImageDraw

from app.config import AppConfig, load_config
from app.database import open_database
from app.orchestrator import rotating_run_logger, run_all_pipeline


def _configured_b2(tmp_path: Path) -> AppConfig:
    return load_config(
        project_root=tmp_path,
        environ={
            "B2_ENDPOINT_URL": "https://example.invalid",
            "B2_KEY_ID": "never-log-key-id",
            "B2_APPLICATION_KEY": "never-log-application-key",
            "B2_BUCKET_NAME": "example-bucket",
            "B2_ARCHIVE_PREFIX": "telegram-media/",
            "B2_INDEX_WORKERS": "2",
        },
    )


def _reference_image_bytes() -> bytes:
    image = Image.new("RGB", (160, 120), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((10, 10, 75, 65), fill="navy")
    draw.ellipse((85, 18, 145, 78), fill="gold", outline="black", width=4)
    draw.polygon(((25, 110), (80, 72), (130, 110)), fill="crimson")
    draw.line((0, 90, 159, 30), fill="lime", width=5)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _resized_image_bytes(source: bytes) -> bytes:
    output = BytesIO()
    with Image.open(BytesIO(source)) as image:
        image.resize((120, 90)).save(output, format="PNG")
    return output.getvalue()


def _object_item(key: str, data: bytes, etag: str) -> dict:
    return {
        "Key": key,
        "Size": len(data),
        "ETag": f'"{etag}"',
        "LastModified": datetime(2026, 1, 2, tzinfo=timezone.utc),
    }


def _mock_client(
    objects: list[dict],
    payloads: dict[str, bytes],
    *,
    stop_after_key: str | None = None,
    stop_event: Event | None = None,
) -> Mock:
    paginator = Mock()
    paginator.paginate.return_value = [{"Contents": objects}]
    client = Mock()
    client.get_paginator.return_value = paginator

    def download_file(bucket: str, key: str, filename: str) -> None:
        assert bucket == "example-bucket"
        Path(filename).write_bytes(payloads[key])
        if stop_after_key == key and stop_event is not None:
            stop_event.set()

    client.download_file.side_effect = download_file
    return client


def test_run_all_validates_b2_before_hashing_references(tmp_path: Path) -> None:
    config = load_config(project_root=tmp_path, environ={})
    config.reference_dir.mkdir(parents=True)
    (config.reference_dir / "reference.png").write_bytes(_reference_image_bytes())

    summary = run_all_pipeline(config, output=lambda message: None)

    assert summary.fatal_error is not None
    assert summary.reference_index is None
    assert not config.database_path.exists()


def test_run_log_uses_bounded_rotation(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("app.orchestrator.LOG_MAX_BYTES", 200)

    with rotating_run_logger(tmp_path / "logs") as logger:
        for number in range(30):
            logger.info("bounded log message %s with enough content to rotate", number)

    assert (tmp_path / "logs" / "run.log").is_file()
    assert (tmp_path / "logs" / "run.log.1").is_file()
    assert len(list((tmp_path / "logs").glob("run.log*"))) <= 4


def test_run_all_interruption_then_resume_completes_without_duplicates(
    tmp_path: Path,
) -> None:
    config = _configured_b2(tmp_path)
    config.reference_dir.mkdir(parents=True)
    reference_data = _reference_image_bytes()
    resized_data = _resized_image_bytes(reference_data)
    (config.reference_dir / "reference.png").write_bytes(reference_data)
    exact_key = "telegram-media/Exact Channel/photos/message_101.png"
    similar_key = "telegram-media/Similar Channel/photos/message_202.png"
    payloads = {exact_key: reference_data, similar_key: resized_data}
    objects = [
        _object_item(exact_key, reference_data, "etag-exact"),
        _object_item(similar_key, resized_data, "etag-similar"),
        {
            "Key": "telegram-media/Other Channel/videos/message_303.mp4",
            "Size": 50,
            "ETag": '"etag-video"',
            "LastModified": datetime(2026, 1, 2, tzinfo=timezone.utc),
        },
    ]

    first_stop = Event()
    first_client = _mock_client(
        objects,
        payloads,
        stop_after_key=exact_key,
        stop_event=first_stop,
    )
    first_output: list[str] = []
    first = run_all_pipeline(
        config,
        workers=1,
        client=first_client,
        stop_event=first_stop,
        output=first_output.append,
    )

    with open_database(config.database_path) as connection:
        media_after_interrupt = connection.execute(
            "SELECT object_key FROM media_objects ORDER BY object_key"
        ).fetchall()
        matches_after_interrupt = connection.execute(
            "SELECT COUNT(*) AS count FROM matches"
        ).fetchone()["count"]

    assert first.interrupted is True
    assert first.b2_index is not None
    assert first.b2_index.indexed == 1
    assert [row["object_key"] for row in media_after_interrupt] == [exact_key]
    assert matches_after_interrupt == 0
    assert first_client.download_file.call_count == 1
    assert not (config.report_dir / "matches_detailed.csv").exists()
    assert list(config.temp_dir.iterdir()) == []

    second_client = _mock_client(objects, payloads)
    second_output: list[str] = []
    second = run_all_pipeline(
        config,
        workers=1,
        client=second_client,
        stop_event=Event(),
        output=second_output.append,
    )

    with open_database(config.database_path) as connection:
        media_count = connection.execute(
            "SELECT COUNT(*) AS count FROM media_objects"
        ).fetchone()["count"]
        match_count = connection.execute(
            "SELECT COUNT(*) AS count FROM matches"
        ).fetchone()["count"]
    with second.reports.detailed_report.open(
        newline="", encoding="utf-8"
    ) as file_handle:
        report_rows = list(csv.DictReader(file_handle))

    assert second.succeeded is True
    assert second.b2_index is not None
    assert second.b2_index.objects_scanned == 3
    assert second.b2_index.total_seen == 2
    assert second.b2_index.indexed == 1
    assert second.b2_index.skipped_unchanged == 1
    assert second.reference_index.indexed == 0
    assert second.reference_index.skipped == 1
    assert second.matches.exact_matches == 1
    assert second.matches.strong_candidates + second.matches.review_candidates == 1
    assert second.reports.total_matches == 2
    assert second.reports.channels_with_matches == 2
    assert media_count == 2
    assert match_count == 2
    assert {row["object_key"] for row in report_rows} == {exact_key, similar_key}
    assert {row["channel_name"] for row in report_rows} == {
        "Exact Channel",
        "Similar Channel",
    }
    second_client.download_file.assert_called_once()
    assert second_client.download_file.call_args.args[1] == similar_key
    assert any("B2 objects scanned: 3" in line for line in second_output)
    assert any("Images skipped: 1" in line for line in second_output)
    assert any("Similarity candidates: 1" in line for line in second_output)
    assert list(config.temp_dir.iterdir()) == []

    for client in (first_client, second_client):
        for method_name in (
            "put_object",
            "delete_object",
            "delete_objects",
            "copy_object",
            "upload_file",
            "create_bucket",
            "delete_bucket",
        ):
            getattr(client, method_name).assert_not_called()

    log_text = (config.log_dir / "run.log").read_text(encoding="utf-8")
    assert "Run interrupted during B2 indexing" in log_text
    assert "Run complete." in log_text
    assert "never-log-key-id" not in log_text
    assert "never-log-application-key" not in log_text
