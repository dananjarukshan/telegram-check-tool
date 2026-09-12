"""Offline integration tests for persisted matching and report exports."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path

from app.database import (
    MediaObjectRecord,
    ReferenceImageRecord,
    open_database,
    upsert_media_object,
    upsert_reference_image,
)
from app.matcher import match_database
from app.reporting import export_match_reports
from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    NORMALIZATION_VERSION,
    serialized_algorithm_metadata,
)


ZERO_HASH = "0000000000000000"


def _seed_reference(database_path: Path) -> None:
    indexed_at = datetime.now(timezone.utc).isoformat()
    with open_database(database_path) as connection:
        upsert_reference_image(
            connection,
            ReferenceImageRecord(
                file_path='folder/reference,"quoted".png',
                filename='reference,"quoted".png',
                file_size=400,
                width=20,
                height=20,
                image_format="PNG",
                sha256="a" * 64,
                phash=ZERO_HASH,
                dhash=ZERO_HASH,
                indexed_at=indexed_at,
                fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
                fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
                normalization_version=NORMALIZATION_VERSION,
                algorithm_metadata_json=serialized_algorithm_metadata(),
                fingerprint_upgrade_status="complete",
            ),
        )


def _seed_media(
    database_path: Path,
    *,
    object_key: str,
    channel_name: str,
    message_id: int,
    sha256: str,
    phash: str,
    dhash: str,
    etag: str,
) -> None:
    indexed_at = datetime.now(timezone.utc).isoformat()
    with open_database(database_path) as connection:
        upsert_media_object(
            connection,
            MediaObjectRecord(
                object_key=object_key,
                channel_name=channel_name,
                message_id=message_id,
                file_size=800 + message_id,
                etag=etag,
                last_modified=indexed_at,
                width=20,
                height=20,
                image_format="PNG",
                sha256=sha256,
                phash=phash,
                dhash=dhash,
                status="INDEXED",
                indexed_at=indexed_at,
                fingerprint_spec_version=FINGERPRINT_SCHEMA_VERSION,
                fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION,
                normalization_version=NORMALIZATION_VERSION,
                algorithm_metadata_json=serialized_algorithm_metadata(),
                fingerprint_upgrade_status="complete",
            ),
        )


def test_production_matching_and_reports_include_joined_metadata_and_escape_csv(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "data" / "media_index.db"
    report_dir = tmp_path / "reports"
    special_channel = 'Channel, "One"\nNorth'
    special_key = 'telegram-media/Channel, "One"\nNorth/photos/message_101.png'
    _seed_reference(database_path)
    _seed_media(
        database_path,
        object_key=special_key,
        channel_name=special_channel,
        message_id=101,
        sha256="a" * 64,
        phash="ffffffffffffffff",
        dhash="ffffffffffffffff",
        etag='"exact,etag"',
    )
    _seed_media(
        database_path,
        object_key="telegram-media/Channel One/photos/message_102.png",
        channel_name=special_channel,
        message_id=102,
        sha256="b" * 64,
        phash="0000000000000003",
        dhash="0000000000000001",
        etag="similar-etag",
    )
    _seed_media(
        database_path,
        object_key="telegram-media/Other Channel/photos/message_201.png",
        channel_name="Other Channel",
        message_id=201,
        sha256="c" * 64,
        phash="000000000000007f",
        dhash="000000000000000f",
        etag="review-etag",
    )
    _seed_media(
        database_path,
        object_key="telegram-media/Unrelated/photos/message_301.png",
        channel_name="Unrelated",
        message_id=301,
        sha256="d" * 64,
        phash="ffffffffffffffff",
        dhash="ffffffffffffffff",
        etag="unrelated-etag",
    )

    first_run = match_database(database_path)
    second_run = match_database(database_path)
    export = export_match_reports(database_path, report_dir)

    with open_database(database_path) as connection:
        stored_matches = connection.execute(
            "SELECT match_type, sha256_exact FROM matches ORDER BY match_type"
        ).fetchall()
    with export.detailed_report.open(newline="", encoding="utf-8") as file_handle:
        detailed_rows = list(csv.DictReader(file_handle))
    with export.channel_summary_report.open(
        newline="", encoding="utf-8"
    ) as file_handle:
        channel_rows = list(csv.DictReader(file_handle))

    assert first_run.exact_matches == 1
    assert first_run.strong_candidates == 1
    assert first_run.review_candidates == 1
    assert second_run.stored_matches == 3
    assert len(stored_matches) == 3
    assert {row["match_type"] for row in stored_matches} == {
        "EXACT",
        "PERCEPTUAL_STRONG",
        "PERCEPTUAL_REVIEW",
    }
    assert export.total_matches == 3
    assert export.exact_matches == 1
    assert export.similar_matches == 2

    exact_row = next(row for row in detailed_rows if row["match_type"] == "EXACT")
    assert exact_row["reference_file"] == 'folder/reference,"quoted".png'
    assert exact_row["reference_filename"] == 'reference,"quoted".png'
    assert exact_row["reference_sha256"] == "a" * 64
    assert exact_row["channel_name"] == special_channel
    assert exact_row["message_id"] == "101"
    assert exact_row["object_key"] == special_key
    assert exact_row["sha256_exact"] == "yes"
    assert exact_row["phash_distance"] == "64"
    assert exact_row["dhash_distance"] == "64"
    assert exact_row["file_size"] == "901"
    assert exact_row["etag"] == '"exact,etag"'
    assert all("Unrelated" not in row["object_key"] for row in detailed_rows)

    special_summary = next(
        row for row in channel_rows if row["channel_name"] == special_channel
    )
    assert special_summary["matching_media_count"] == "2"
    assert special_summary["exact_match_count"] == "1"
    assert special_summary["similar_match_count"] == "1"
    assert {row["channel_name"] for row in channel_rows} == {
        special_channel,
        "Other Channel",
    }

    run_summary = export.run_summary_report.read_text(encoding="utf-8")
    assert "Total matches: 3" in run_summary
    assert "Exact matches: 1" in run_summary
    assert "Similar matches: 2" in run_summary
    assert special_key not in run_summary


def test_empty_report_export_writes_headers_and_zero_totals(tmp_path: Path) -> None:
    export = export_match_reports(
        tmp_path / "data" / "media_index.db", tmp_path / "reports"
    )

    with export.detailed_report.open(newline="", encoding="utf-8") as file_handle:
        rows = list(csv.DictReader(file_handle))

    assert rows == []
    assert export.total_matches == 0
    assert "Total matches: 0" in export.run_summary_report.read_text(encoding="utf-8")
