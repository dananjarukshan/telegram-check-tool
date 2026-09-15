"""Offline tests for hash-only references and additive video support."""

from __future__ import annotations

import csv
import hashlib
import io
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

from app.b2_video_indexer import index_b2_videos
from app.config import load_config
from app.database import (
    MEDIA_MATCH_SCHEMA, REFERENCE_IMAGES_SCHEMA, ArchiveVideoRecord,
    HashOnlyReferenceRecord, MediaObjectRecord, ReferenceVideoRecord,
    VideoFrameRecord, get_archive_video, get_hash_only_references,
    open_database, upsert_archive_video, upsert_hash_only_reference,
    upsert_media_object, upsert_reference_video,
)
from app.extended_matcher import (
    FrameFingerprint, compare_video_sequences, match_extended_database,
)
from app.hash_reference_importer import (
    import_hash_references, parse_hash_reference_text,
)
from app.reference_video_indexer import index_reference_videos
from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    NORMALIZATION_VERSION,
    serialized_algorithm_metadata,
)
from app.video_processing import (
    VideoAnalysis, VideoProbe, probe_video, sample_video_frames,
)
from app.reporting import export_match_reports


VALID_BLOCK = """
[1]
filename=IMG Exact Name.jpeg
width=738
height=1286
mime=image/jpeg
size=110.5 KB
ahash=007C3C1C787C6002
dhash=3A2E0E0E4E6F6F75
phash=D8C82762273B9E4C
whash=D6D393D20263C6E4
"""


def current_fingerprint_fields() -> dict[str, str]:
    return {
        "fingerprint_spec_version": FINGERPRINT_SCHEMA_VERSION,
        "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
        "normalization_version": NORMALIZATION_VERSION,
        "algorithm_metadata_json": serialized_algorithm_metadata(),
        "fingerprint_upgrade_status": "complete",
    }


def current_frame(index: int, timestamp: float, value: str) -> VideoFrameRecord:
    return VideoFrameRecord(
        index,
        timestamp,
        value,
        value,
        value,
        fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
        fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
        normalization_version=NORMALIZATION_VERSION,
        algorithm_metadata_json=serialized_algorithm_metadata(),
    )


def test_hash_manifest_parses_valid_blocks_and_isolates_bad_hex() -> None:
    parsed = parse_hash_reference_text(
        "# comment\n" + VALID_BLOCK + """
[2]
filename=bad.png
ahash=not-hex
dhash=0000000000000000
phash=0000000000000000
whash=0000000000000000

[3]
filename=good.png
ahash=1111111111111111
dhash=2222222222222222
phash=3333333333333333
whash=4444444444444444
"""
    )

    assert [record.filename for record in parsed.records] == [
        "IMG Exact Name.jpeg", "good.png"
    ]
    assert parsed.records[0].phash == "d8c82762273b9e4c"
    assert parsed.records[0].size_bytes == round(110.5 * 1024)
    assert len(parsed.failures) == 1
    assert parsed.failures[0].section == "2"
    assert "16 hexadecimal" in parsed.failures[0].error


def test_hash_manifest_validates_optional_dimensions_per_record() -> None:
    parsed = parse_hash_reference_text(
        VALID_BLOCK + VALID_BLOCK.replace("[1]", "[2]").replace("width=738", "width=0")
    )
    assert len(parsed.records) == 1
    assert len(parsed.failures) == 1
    assert "width" in parsed.failures[0].error


def test_hash_import_is_idempotent_updates_in_place_and_has_no_fake_sha(tmp_path: Path) -> None:
    reference_dir = tmp_path / "references"
    reference_dir.mkdir()
    manifest = reference_dir / "image_hashes.txt"
    manifest.write_text(VALID_BLOCK, encoding="utf-8")
    database_path = tmp_path / "data" / "media_index.db"

    first = import_hash_references(reference_dir, database_path)
    second = import_hash_references(reference_dir, database_path)
    with open_database(database_path) as connection:
        original = get_hash_only_references(connection)[0]
        original_id = original["id"]
        assert "sha256" not in original.keys()

    manifest.write_text(
        VALID_BLOCK.replace("D8C82762273B9E4C", "0000000000000003"),
        encoding="utf-8",
    )
    third = import_hash_references(reference_dir, database_path)
    with open_database(database_path) as connection:
        updated = get_hash_only_references(connection)[0]

    assert (first.imported, first.updated, first.skipped) == (1, 0, 0)
    assert (second.imported, second.updated, second.skipped) == (0, 0, 1)
    assert (third.imported, third.updated, third.skipped) == (0, 1, 0)
    assert updated["id"] == original_id
    assert updated["filename"] == "IMG Exact Name.jpeg"
    assert updated["phash"] == "0000000000000003"


def test_ffprobe_metadata_parsing_uses_first_video_stream(tmp_path: Path) -> None:
    payload = """{
      "streams": [
        {"codec_type":"audio","codec_name":"aac"},
        {"codec_type":"video","codec_name":"h264","width":320,"height":240,"r_frame_rate":"30/1"}
      ],
      "format": {"format_name":"mov,mp4","duration":"3.25","bit_rate":"1000"}
    }"""
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, payload, "")

    result = probe_video(tmp_path / "fixture.mp4", run=fake_run)

    assert (result.duration, result.width, result.height) == (3.25, 320, 240)
    assert result.codec_name == "h264"
    assert result.container_name == "mov,mp4"
    assert calls[0][0][0] == "ffprobe"


class _FakeProcess:
    def __init__(self, payload: bytes):
        self.stdout = io.BytesIO(payload)
        self.stderr = io.BytesIO()
        self.returncode = None

    def wait(self, timeout=None):
        del timeout
        self.returncode = 0
        return 0

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9

    def terminate(self):
        self.returncode = -15


def test_sampled_frame_fingerprints_are_deterministic_and_timestamped(tmp_path: Path) -> None:
    probe = VideoProbe(1.0, 2, 2, "raw", "fixture", "{}")
    red = bytes([255, 0, 0] * 4)
    blue = bytes([0, 0, 255] * 4)

    def run_once():
        return sample_video_frames(
            tmp_path / "fixture.mp4", probe, 0.5,
            popen_factory=lambda *args, **kwargs: _FakeProcess(red + blue),
        )

    first = run_once()
    second = run_once()
    assert first == second
    assert [frame.timestamp for frame in first] == [0.0, 0.5]
    assert all(len(frame.phash) == 16 and len(frame.dhash) == 16 for frame in first)


def test_unchanged_reference_video_skips_frame_regeneration(tmp_path: Path) -> None:
    reference_dir = tmp_path / "references"
    reference_dir.mkdir()
    video_path = reference_dir / "clip.mp4"
    payload = b"offline-reference-video"
    video_path.write_bytes(payload)
    analysis = VideoAnalysis(
        sha256=hashlib.sha256(payload).hexdigest(), file_size=len(payload),
        probe=VideoProbe(3.0, 20, 20, "h264", "mp4", "{}", fps=8.0),
        frames=(current_frame(0, 0.0, "0" * 16),),
        decode_seconds=0.1,
    )
    analyzer = Mock(return_value=analysis)
    database_path = tmp_path / "data" / "media_index.db"

    first = index_reference_videos(
        reference_dir, database_path, analyzer=analyzer
    )
    second = index_reference_videos(
        reference_dir, database_path, analyzer=analyzer
    )

    assert (first.indexed, second.skipped) == (1, 1)
    analyzer.assert_called_once()


def _frame(timestamp: float, value: int) -> FrameFingerprint:
    return FrameFingerprint(timestamp, f"{value:016x}", f"{value:016x}")


def test_video_sequence_rejects_one_frame_accident() -> None:
    result = compare_video_sequences(
        (_frame(0, 0), _frame(0.5, 1), _frame(1, 2), _frame(1.5, 3)),
        (_frame(5, 0), _frame(6, 0xFFFF)),
    )
    assert result.matched_frame_count == 1
    assert result.is_candidate is False


def test_short_reference_clip_matches_inside_longer_video_in_order() -> None:
    reference = tuple(_frame(index * 0.5, index) for index in range(6))
    archive = (
        _frame(0, 0xFFFF), _frame(0.5, 0xEEEE),
        *tuple(_frame(10 + index * 0.5, index) for index in range(6)),
        _frame(20, 0xDDDD),
    )
    result = compare_video_sequences(reference, archive)
    assert result.is_candidate is True
    assert result.matched_frame_count == 6
    assert [item.archive_timestamp for item in result.evidence] == [
        10, 10.5, 11, 11.5, 12, 12.5
    ]


def _video_record(key: str, sha256: str) -> ArchiveVideoRecord:
    return ArchiveVideoRecord(
        object_key=key, channel_name="channel", message_id=123,
        file_size=100, etag="etag", last_modified=None, sha256=sha256,
        duration=3.0, width=20, height=20, codec_name="h264",
        container_name="mp4", metadata_json="{}", frame_interval=0.5,
        status="indexed", indexed_at="now",
        **current_fingerprint_fields(),
    )


def test_exact_video_and_hash_image_in_video_persist_raw_evidence(tmp_path: Path) -> None:
    database_path = tmp_path / "data" / "media_index.db"
    frames = tuple(
        current_frame(index, index * 0.5, f"{index:016x}")
        for index in range(6)
    )
    with open_database(database_path) as connection:
        upsert_reference_video(connection, ReferenceVideoRecord(
            file_path="reference.mp4", filename="reference.mp4", file_size=100,
            sha256="a" * 64, duration=3.0, width=20, height=20,
            codec_name="h264", container_name="mp4", metadata_json="{}",
            frame_interval=0.5, status="indexed", indexed_at="now",
            **current_fingerprint_fields(),
        ), frames)
        upsert_archive_video(
            connection, _video_record("telegram-media/channel/videos/message_123.mp4", "a" * 64), frames
        )
        upsert_hash_only_reference(connection, HashOnlyReferenceRecord(
            identity="identity", filename="still.png", width=None, height=None,
            mime="image/png", supplied_size_text=None, supplied_size_bytes=None,
            ahash="0" * 16, dhash="0" * 16, phash="0" * 16,
            whash="0" * 16, source_file="image_hashes.txt", imported_at="now",
        ))

    summary = match_extended_database(database_path)
    report = export_match_reports(database_path, tmp_path / "reports")
    with open_database(database_path) as connection:
        rows = connection.execute(
            "SELECT * FROM extended_matches ORDER BY match_type"
        ).fetchall()
    assert summary.exact_video_matches == 1
    assert summary.hash_image_in_video_matches == 1
    exact = next(row for row in rows if row["match_type"] == "EXACT_VIDEO")
    still = next(row for row in rows if row["match_type"] == "IMAGE_HASH_IN_VIDEO_CANDIDATE")
    assert exact["exact_sha256"] == 1
    assert still["exact_sha256"] is None
    assert (still["phash_distance"], still["dhash_distance"]) == (0, 0)
    assert still["matching_timestamp"] == 0.0
    with report.detailed_report.open(newline="", encoding="utf-8") as handle:
        report_rows = list(csv.DictReader(handle))
    video_row = next(row for row in report_rows if row["match_type"] == "EXACT_VIDEO")
    assert video_row["reference_type"] == "reference_video"
    assert video_row["archive_media_type"] == "video"
    assert video_row["matched_video_frame_count"] == "6"
    assert video_row["frame_order_consistent"] == "yes"


def test_hash_only_image_matches_archive_image_with_bitwise_distances(tmp_path: Path) -> None:
    database_path = tmp_path / "data" / "media_index.db"
    with open_database(database_path) as connection:
        upsert_hash_only_reference(connection, HashOnlyReferenceRecord(
            identity="hash-ref", filename="still.png", width=10, height=10,
            mime="image/png", supplied_size_text="1 KB", supplied_size_bytes=1024,
            ahash="0" * 16, dhash="0" * 16, phash="0" * 16,
            whash="0" * 16, source_file="image_hashes.txt", imported_at="now",
        ))
        upsert_media_object(connection, MediaObjectRecord(
            object_key="telegram-media/c/photos/message_1.png", channel_name="c",
            message_id=1, sha256="b" * 64, phash="0000000000000003",
            dhash="0000000000000001", status="indexed",
            **current_fingerprint_fields(),
        ))
    summary = match_extended_database(database_path)
    with open_database(database_path) as connection:
        row = connection.execute(
            "SELECT * FROM extended_matches WHERE archive_media_type = 'image'"
        ).fetchone()
    assert summary.hash_image_matches == 1
    assert row["exact_sha256"] is None
    assert row["phash_distance"] == 2
    assert row["dhash_distance"] == 1


def test_b2_video_resume_skips_unchanged_object_without_download(tmp_path: Path) -> None:
    config = load_config(project_root=tmp_path, environ={
        "B2_ENDPOINT_URL": "https://example.invalid",
        "B2_KEY_ID": "dummy", "B2_APPLICATION_KEY": "dummy",
        "B2_BUCKET_NAME": "bucket", "B2_ARCHIVE_PREFIX": "telegram-media/",
        "VIDEO_WORKERS": "1",
    })
    data = b"offline-video-fixture"
    item = {
        "Key": "telegram-media/channel/videos/message_55.mp4",
        "Size": len(data), "ETag": '"same-etag"',
        "LastModified": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    paginator = Mock()
    paginator.paginate.return_value = [{"Contents": [item]}]
    client = Mock()
    client.get_paginator.return_value = paginator
    client.download_file.side_effect = (
        lambda bucket, key, filename: Path(filename).write_bytes(data)
    )
    analysis = VideoAnalysis(
        sha256="a" * 64, file_size=len(data),
        probe=VideoProbe(3.0, 20, 20, "h264", "mp4", "{}", fps=8.0),
        frames=(current_frame(0, 0.0, "0" * 16),),
        decode_seconds=0.2,
    )
    analyzer = Mock(return_value=analysis)

    first = index_b2_videos(config, client=client, analyzer=analyzer)
    second = index_b2_videos(config, client=client, analyzer=analyzer)

    assert first.indexed == 1
    assert second.skipped_unchanged == 1
    assert second.indexed == 0
    client.download_file.assert_called_once()
    analyzer.assert_called_once()
    with open_database(config.database_path) as connection:
        assert get_archive_video(connection, item["Key"])["status"] == "indexed"


def test_additive_migration_preserves_legacy_image_rows_and_is_idempotent(tmp_path: Path) -> None:
    database_path = tmp_path / "media_index.db"
    connection = sqlite3.connect(database_path)
    connection.executescript(REFERENCE_IMAGES_SCHEMA)
    connection.executescript(MEDIA_MATCH_SCHEMA)
    connection.execute(
        """
        INSERT INTO media_objects (
            object_key, sha256, phash, dhash, status
        ) VALUES (?, ?, ?, ?, 'indexed')
        """,
        ("legacy/image.png", "a" * 64, "0" * 16, "1" * 16),
    )
    legacy_id = connection.execute(
        "SELECT id FROM media_objects WHERE object_key = 'legacy/image.png'"
    ).fetchone()[0]
    connection.commit()
    connection.close()

    with open_database(database_path) as migrated:
        assert [row[0] for row in migrated.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        )] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    with open_database(database_path) as migrated_again:
        row = migrated_again.execute(
            "SELECT * FROM media_objects WHERE object_key = 'legacy/image.png'"
        ).fetchone()
        assert [row[0] for row in migrated_again.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        )] == [1, 2, 3, 4, 5, 6, 7, 8, 9]

    assert row["id"] == legacy_id
    assert row["sha256"] == "a" * 64
    assert row["fingerprint_upgrade_status"] == "pending"
