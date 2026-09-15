"""Persistent production case intake, incremental matching, and collection."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Any

from app.b2_client import B2ObjectInfo, copy_b2_object, raise_safe_b2_error
from app.b2_indexer import normalize_etag
from app.case_results import CaseReportSummary, export_case_results
from app.config import AppConfig
from app.database import open_database
from app.email_notifications import (
    EmailDeliverySummary,
    enqueue_match_notifications,
    process_email_outbox,
)
from app.fingerprint_package import (
    FingerprintPackageError,
    PackageImportSummary,
    get_customer_case,
    import_fingerprint_package,
)
from app.package_matcher import (
    PackageMatchSummary,
    PackageMatchThresholds,
    REVIEW_CANDIDATE,
    match_fingerprint_package,
)


CASE_PACKAGE_NAME = "reference_fingerprints.json"
CONFIDENT_CATEGORIES = frozenset({
    "EXACT_FILE_MATCH", "VERY_STRONG_VISUAL_MATCH", "STRONG_VISUAL_MATCH",
    "CROPPED_OR_EDITED_MATCH", "IMAGE_FOUND_IN_VIDEO", "EXACT_VIDEO_MATCH",
    "VIDEO_CLIP_MATCH",
})


@dataclass(frozen=True, slots=True)
class CaseProcessingSummary:
    case_id: str
    comparisons: int
    new_matches: int
    copied_media: int
    reused_copies: int
    copy_errors: int
    match_run: PackageMatchSummary | None
    reports: CaseReportSummary
    email_delivery: EmailDeliverySummary = EmailDeliverySummary()


@dataclass(frozen=True, slots=True)
class CaseInboxSummary:
    objects_seen: int
    imported_packages: int
    unchanged_packages: int
    rejected_packages: int
    cases_processed: int
    new_matches: int
    copied_media: int


def import_local_case(
    config: AppConfig,
    package_path: str | Path,
    *,
    client: Any | None = None,
    case_id: str | None = None,
    source_identity: str | None = None,
) -> tuple[PackageImportSummary, CaseProcessingSummary]:
    """Import a package and immediately search all not-yet-compared archive rows."""
    imported = import_fingerprint_package(
        package_path,
        config.database_path,
        case_id=case_id,
        source_identity=source_identity,
    )
    processed = process_case(config, imported.case_id, client=client)
    return imported, processed


def poll_case_inbox(
    config: AppConfig,
    *,
    client: Any,
    stop_event: Event | None = None,
) -> CaseInboxSummary:
    """Import each new or changed canonical B2 case package exactly once."""
    counters = {
        "seen": 0, "imported": 0, "unchanged": 0, "rejected": 0,
        "processed": 0, "matches": 0, "copied": 0,
    }
    config.temp_dir.mkdir(parents=True, exist_ok=True)
    for obj in _iter_case_inbox_objects(config, client):
        if stop_event is not None and stop_event.is_set():
            break
        parsed_case_id = _case_id_from_key(config.b2_case_inbox_prefix, obj.key)
        if parsed_case_id is None:
            continue
        counters["seen"] += 1
        remote_identity = _remote_object_identity(obj)
        with open_database(config.database_path) as connection:
            prior = connection.execute(
                "SELECT * FROM case_inbox_objects WHERE object_key = ?",
                (obj.key,),
            ).fetchone()
        if prior is not None and prior["remote_identity"] == remote_identity:
            counters["unchanged"] += 1
            continue

        temporary_path: Path | None = None
        checked_at = _now()
        try:
            with tempfile.NamedTemporaryFile(
                dir=config.temp_dir, prefix="b2_case_", suffix=".json", delete=False
            ) as handle:
                temporary_path = Path(handle.name)
            if config.b2_bucket_name is None:
                raise FingerprintPackageError("B2 bucket configuration is missing")
            client.download_file(config.b2_bucket_name, obj.key, str(temporary_path))
            imported = import_fingerprint_package(
                temporary_path,
                config.database_path,
                source_identity=f"b2:{obj.key}",
                case_id=parsed_case_id,
                package_filename=CASE_PACKAGE_NAME,
            )
            _record_inbox_object(
                config, obj, parsed_case_id, remote_identity,
                status="IMPORTED", checked_at=checked_at,
                package_sha256=_sha256(temporary_path),
                package_id=imported.package_id, error_message=None,
            )
            if imported.unchanged:
                counters["unchanged"] += 1
            else:
                counters["imported"] += 1
            processed = process_case(
                config, imported.case_id, client=client, stop_event=stop_event
            )
            counters["processed"] += 1
            counters["matches"] += processed.new_matches
            counters["copied"] += processed.copied_media
        except FingerprintPackageError as error:
            _record_inbox_object(
                config, obj, parsed_case_id, remote_identity,
                status="REJECTED", checked_at=checked_at,
                package_sha256=(
                    _sha256(temporary_path)
                    if temporary_path is not None and temporary_path.is_file()
                    else None
                ),
                package_id=None, error_message=str(error)[:300],
            )
            counters["rejected"] += 1
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    return CaseInboxSummary(
        objects_seen=counters["seen"], imported_packages=counters["imported"],
        unchanged_packages=counters["unchanged"],
        rejected_packages=counters["rejected"],
        cases_processed=counters["processed"], new_matches=counters["matches"],
        copied_media=counters["copied"],
    )


def process_all_active_cases(
    config: AppConfig,
    *,
    client: Any | None = None,
    stop_event: Event | None = None,
) -> tuple[CaseProcessingSummary, ...]:
    with open_database(config.database_path) as connection:
        case_ids = [
            str(row["case_id"])
            for row in connection.execute(
                "SELECT case_id FROM customer_cases WHERE active = 1 ORDER BY id"
            )
        ]
    results: list[CaseProcessingSummary] = []
    for case_id in case_ids:
        if stop_event is not None and stop_event.is_set():
            break
        results.append(
            process_case(config, case_id, client=client, stop_event=stop_event)
        )
    return tuple(results)


def process_case(
    config: AppConfig,
    case_id: str,
    *,
    client: Any | None = None,
    stop_event: Event | None = None,
) -> CaseProcessingSummary:
    """Compare only archive identities not previously processed for one case."""
    normalized = case_id.strip().upper()
    customer_case = get_customer_case(config.database_path, normalized)
    if customer_case is None:
        raise ValueError(f"customer case not found: {normalized}")
    if not customer_case["active"]:
        raise ValueError(f"customer case is inactive: {normalized}")
    customer_case_id = int(customer_case["id"])
    with open_database(config.database_path) as connection:
        connection.execute(
            """
            UPDATE customer_cases SET status = 'MATCHING', last_error = NULL,
                updated_at = ? WHERE id = ?
            """,
            (_now(), customer_case_id),
        )
        image_rows = connection.execute(
            """
            SELECT * FROM media_objects
            WHERE LOWER(status) = 'indexed'
              AND fingerprint_upgrade_status = 'complete'
            ORDER BY id
            """
        ).fetchall()
        video_rows = connection.execute(
            """
            SELECT * FROM archive_videos
            WHERE LOWER(status) = 'indexed'
              AND fingerprint_upgrade_status = 'complete'
            ORDER BY id
            """
        ).fetchall()
        compared = {
            (str(row["archive_media_type"]), int(row["archive_id"]), str(row["archive_identity"]))
            for row in connection.execute(
                "SELECT * FROM case_archive_comparisons WHERE customer_case_id = ?",
                (customer_case_id,),
            )
        }
    pending_images = [
        row for row in image_rows
        if ("image", int(row["id"]), archive_identity(row)) not in compared
    ]
    pending_videos = [
        row for row in video_rows
        if ("video", int(row["id"]), archive_identity(row)) not in compared
    ]
    match_run: PackageMatchSummary | None = None
    new_matches = 0
    if pending_images or pending_videos:
        try:
            match_run = match_fingerprint_package(
                config.database_path,
                int(customer_case["package_id"]),
                PackageMatchThresholds.from_config(config),
                stop_event=stop_event,
                archive_image_ids=(int(row["id"]) for row in pending_images),
                archive_video_ids=(int(row["id"]) for row in pending_videos),
            )
            if not match_run.interrupted:
                new_matches = _materialize_case_run(
                    config, customer_case_id, normalized, match_run.run_id,
                    pending_images, pending_videos,
                )
        except Exception as error:
            with open_database(config.database_path) as connection:
                connection.execute(
                    """
                    UPDATE customer_cases SET status = 'ERROR', last_error = ?,
                        updated_at = ? WHERE id = ?
                    """,
                    (str(error)[:300], _now(), customer_case_id),
                )
            raise

    copied, reused, copy_errors = _collect_matched_media(
        config, customer_case_id, normalized, client=client
    )
    reports = export_case_results(config, normalized, client=client)
    with open_database(config.database_path) as connection:
        connection.execute(
            """
            UPDATE customer_cases SET status = 'ACTIVE', last_searched_at = ?,
                last_error = NULL, updated_at = ? WHERE id = ?
            """,
            (_now(), _now(), customer_case_id),
        )
    email_delivery = EmailDeliverySummary()
    if config.match_email_enabled and (
        stop_event is None or not stop_event.is_set()
    ):
        try:
            email_delivery = process_email_outbox(
                config,
                client=client,
                stop_event=stop_event,
                case_id=normalized,
            )
        except Exception:
            email_delivery = EmailDeliverySummary(
                configuration_error=(
                    "Email delivery encountered an unexpected local error; "
                    "the notification outbox was preserved."
                )
            )
    return CaseProcessingSummary(
        case_id=normalized,
        comparisons=len(pending_images) + len(pending_videos),
        new_matches=new_matches, copied_media=copied, reused_copies=reused,
        copy_errors=copy_errors, match_run=match_run, reports=reports,
        email_delivery=email_delivery,
    )


def case_stats(database_path: str | Path, case_id: str) -> dict[str, Any] | None:
    normalized = case_id.strip().upper()
    with open_database(database_path) as connection:
        customer_case = connection.execute(
            "SELECT * FROM customer_cases WHERE case_id = ?", (normalized,)
        ).fetchone()
        if customer_case is None:
            return None
        internal_id = int(customer_case["id"])
        category_counts = {
            str(row["match_category"]): int(row["count"])
            for row in connection.execute(
                """
                SELECT match_category, COUNT(*) AS count FROM case_matches
                WHERE customer_case_id = ? AND is_current = 1
                GROUP BY match_category
                """,
                (internal_id,),
            )
        }
        return {
            **dict(customer_case),
            "comparisons": int(connection.execute(
                "SELECT COUNT(*) FROM case_archive_comparisons WHERE customer_case_id = ?",
                (internal_id,),
            ).fetchone()[0]),
            "matches": sum(category_counts.values()),
            "match_categories": category_counts,
            "copied_media": int(connection.execute(
                """
                SELECT COUNT(*) FROM case_media_copies
                WHERE customer_case_id = ? AND copy_status = 'copied'
                """,
                (internal_id,),
            ).fetchone()[0]),
        }


def archive_identity(row: Any) -> str:
    version = _clean(row["object_version_id"])
    if version:
        return f"version:{version}"
    etag = normalize_etag(row["etag"])
    if etag:
        return f"etag:{etag}:size:{row['file_size']}"
    sha256 = _clean(row["sha256"])
    if sha256:
        return f"sha256:{sha256}"
    return f"indexed:{row['indexed_at']}:size:{row['file_size']}"


def _materialize_case_run(
    config: AppConfig,
    customer_case_id: int,
    case_id: str,
    run_id: int,
    image_rows: list[Any],
    video_rows: list[Any],
) -> int:
    now = _now()
    scoped = {
        ("image", int(row["id"])): row for row in image_rows
    } | {
        ("video", int(row["id"])): row for row in video_rows
    }
    with open_database(config.database_path) as connection:
        results = connection.execute(
            "SELECT * FROM fingerprint_match_results WHERE run_id = ? ORDER BY id",
            (run_id,),
        ).fetchall()
        for media_type, archive_id in scoped:
            identity = archive_identity(scoped[(media_type, archive_id)])
            connection.execute(
                """
                UPDATE case_matches SET is_current = 0, updated_at = ?
                WHERE customer_case_id = ? AND archive_media_type = ?
                  AND archive_id = ? AND is_current = 1
                """,
                (now, customer_case_id, media_type, archive_id),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO case_archive_comparisons (
                    customer_case_id, archive_media_type, archive_id,
                    archive_identity, match_run_id, compared_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (customer_case_id, media_type, archive_id, identity, run_id, now),
            )

        stored = 0
        for result in results:
            archive_key = (str(result["archive_media_type"]), int(result["archive_id"]))
            archive = scoped.get(archive_key)
            if archive is None:
                continue
            identity = archive_identity(archive)
            category = str(result["match_category"])
            match_id = _match_id(
                case_id, str(result["reference_kind"]),
                str(result["reference_label"]), archive_key[0],
                str(archive["object_key"]), identity, category,
            )
            metadata_key = (
                f"{config.b2_case_results_prefix}{case_id}/metadata/{match_id}.json"
            )
            existing_copy = connection.execute(
                """
                SELECT * FROM case_media_copies
                WHERE customer_case_id = ? AND source_b2_key = ?
                  AND source_identity = ?
                """,
                (customer_case_id, archive["object_key"], identity),
            ).fetchone()
            result_key = (
                None if existing_copy is None else existing_copy["result_b2_key"]
            )
            copy_status = (
                "skipped_review"
                if category == REVIEW_CANDIDATE and not config.copy_review_candidates
                else ("pending" if existing_copy is None else existing_copy["copy_status"])
            )
            is_new_match = connection.execute(
                "SELECT 1 FROM case_matches WHERE match_id = ?",
                (match_id,),
            ).fetchone() is None
            channel_name = archive["channel_title"] or archive["channel_name"]
            crop_evidence = (
                None if result["crop_match"] is None
                else f"crop_match_score={float(result['crop_match']):.6f}"
            )
            connection.execute(
                """
                INSERT INTO case_matches (
                    match_id, customer_case_id, match_run_id, reference_kind,
                    reference_id, reference_label, reference_filename,
                    match_category, final_score, archive_media_type, archive_id,
                    archive_identity, source_b2_key, result_b2_key,
                    metadata_b2_key, telegram_entity_id, channel_name,
                    channel_title, channel_username, channel_link, source_link,
                    message_id, message_date, message_link, media_type,
                    sha256_exact, phash_distance, dhash_distance, whash_distance,
                    ahash_distance, crop_evidence, video_timestamp, video_start,
                    video_end, matched_frame_evidence_json, evidence_summary,
                    copy_status, is_current, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT (
                    customer_case_id, reference_kind, reference_label,
                    archive_media_type, archive_id, archive_identity, match_category
                ) DO UPDATE SET
                    match_run_id = excluded.match_run_id,
                    reference_id = excluded.reference_id,
                    reference_filename = excluded.reference_filename,
                    final_score = excluded.final_score,
                    result_b2_key = COALESCE(case_matches.result_b2_key, excluded.result_b2_key),
                    metadata_b2_key = excluded.metadata_b2_key,
                    telegram_entity_id = excluded.telegram_entity_id,
                    channel_name = excluded.channel_name,
                    channel_title = excluded.channel_title,
                    channel_username = excluded.channel_username,
                    channel_link = excluded.channel_link,
                    source_link = excluded.source_link,
                    message_id = excluded.message_id,
                    message_date = excluded.message_date,
                    message_link = excluded.message_link,
                    sha256_exact = excluded.sha256_exact,
                    phash_distance = excluded.phash_distance,
                    dhash_distance = excluded.dhash_distance,
                    whash_distance = excluded.whash_distance,
                    ahash_distance = excluded.ahash_distance,
                    crop_evidence = excluded.crop_evidence,
                    video_timestamp = excluded.video_timestamp,
                    video_start = excluded.video_start,
                    video_end = excluded.video_end,
                    matched_frame_evidence_json = excluded.matched_frame_evidence_json,
                    evidence_summary = excluded.evidence_summary,
                    copy_status = CASE
                        WHEN case_matches.copy_status = 'copied' THEN 'copied'
                        ELSE excluded.copy_status END,
                    is_current = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    match_id, customer_case_id, run_id, result["reference_kind"],
                    result["reference_id"], result["reference_label"],
                    result["reference_filename"], category, result["final_score"],
                    archive_key[0], archive_key[1], identity, archive["object_key"],
                    result_key, metadata_key, archive["telegram_entity_id"],
                    channel_name, archive["channel_title"], archive["username"],
                    archive["source_link"], archive["source_link"],
                    archive["message_id"], archive["message_date"],
                    archive["message_link"], archive_key[0], result["sha256_exact"],
                    result["phash_distance"], result["dhash_distance"],
                    result["whash_distance"], result["ahash_distance"],
                    crop_evidence, result["video_timestamp"],
                    result["video_start_timestamp"], result["video_end_timestamp"],
                    result["per_frame_evidence_json"], result["evidence_summary"],
                    copy_status, now, now,
                ),
            )
            if is_new_match:
                enqueue_match_notifications(
                    connection,
                    config,
                    match_id=match_id,
                    case_id=case_id,
                    match_category=category,
                    created_at=now,
                )
            stored += 1
        connection.execute(
            """
            UPDATE customer_cases SET last_searched_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, now, customer_case_id),
        )
    return stored


def _collect_matched_media(
    config: AppConfig,
    customer_case_id: int,
    case_id: str,
    *,
    client: Any | None,
) -> tuple[int, int, int]:
    with open_database(config.database_path) as connection:
        matches = connection.execute(
            """
            SELECT * FROM case_matches
            WHERE customer_case_id = ? AND is_current = 1
              AND (match_category != ? OR ? = 1)
            ORDER BY source_b2_key, archive_identity, id
            """,
            (customer_case_id, REVIEW_CANDIDATE, int(config.copy_review_candidates)),
        ).fetchall()
    groups: dict[tuple[str, str], list[Any]] = {}
    for row in matches:
        groups.setdefault(
            (str(row["source_b2_key"]), str(row["archive_identity"])), []
        ).append(row)
    copied = 0
    reused = 0
    errors = 0
    for (source_key, identity), rows in groups.items():
        with open_database(config.database_path) as connection:
            existing = connection.execute(
                """
                SELECT * FROM case_media_copies
                WHERE customer_case_id = ? AND source_b2_key = ?
                  AND source_identity = ?
                """,
                (customer_case_id, source_key, identity),
            ).fetchone()
        result_key = (
            str(existing["result_b2_key"])
            if existing is not None
            else _result_media_key(config, case_id, source_key, identity)
        )
        if existing is not None and existing["copy_status"] == "copied":
            _set_copy_state(
                config, customer_case_id, source_key, identity, result_key,
                "copied", None,
            )
            reused += 1
            continue
        if client is None:
            _set_copy_state(
                config, customer_case_id, source_key, identity, result_key,
                "pending", None,
            )
            continue
        _set_copy_state(
            config, customer_case_id, source_key, identity, result_key,
            "copying", None,
        )
        try:
            copy_b2_object(
                config, source_key, result_key, client=client
            )
        except Exception as error:
            _set_copy_state(
                config, customer_case_id, source_key, identity, result_key,
                "error", str(error)[:300],
            )
            errors += 1
        else:
            _set_copy_state(
                config, customer_case_id, source_key, identity, result_key,
                "copied", None,
            )
            copied += 1
    return copied, reused, errors


def _set_copy_state(
    config: AppConfig,
    customer_case_id: int,
    source_key: str,
    identity: str,
    result_key: str,
    status: str,
    error: str | None,
) -> None:
    now = _now()
    with open_database(config.database_path) as connection:
        connection.execute(
            """
            INSERT INTO case_media_copies (
                customer_case_id, source_b2_key, source_identity,
                result_b2_key, copy_status, copied_at, error_message, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (customer_case_id, source_b2_key, source_identity)
            DO UPDATE SET result_b2_key = excluded.result_b2_key,
                copy_status = excluded.copy_status,
                copied_at = CASE WHEN excluded.copy_status = 'copied'
                    THEN excluded.copied_at ELSE case_media_copies.copied_at END,
                error_message = excluded.error_message,
                updated_at = excluded.updated_at
            """,
            (
                customer_case_id, source_key, identity, result_key, status,
                now if status == "copied" else None, error, now,
            ),
        )
        connection.execute(
            """
            UPDATE case_matches SET result_b2_key = ?, copy_status = ?,
                updated_at = ?
            WHERE customer_case_id = ? AND source_b2_key = ?
              AND archive_identity = ? AND is_current = 1
            """,
            (result_key, status, now, customer_case_id, source_key, identity),
        )


def _record_inbox_object(
    config: AppConfig,
    obj: B2ObjectInfo,
    case_id: str,
    remote_identity: str,
    *,
    status: str,
    checked_at: str,
    package_sha256: str | None,
    package_id: int | None,
    error_message: str | None,
) -> None:
    with open_database(config.database_path) as connection:
        connection.execute(
            """
            INSERT INTO case_inbox_objects (
                object_key, case_id, remote_identity, etag, version_id,
                file_size, package_sha256, package_id, status, error_message,
                checked_at, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(object_key) DO UPDATE SET
                case_id = excluded.case_id,
                remote_identity = excluded.remote_identity,
                etag = excluded.etag,
                version_id = excluded.version_id,
                file_size = excluded.file_size,
                package_sha256 = excluded.package_sha256,
                package_id = excluded.package_id,
                status = excluded.status,
                error_message = excluded.error_message,
                checked_at = excluded.checked_at,
                imported_at = excluded.imported_at
            """,
            (
                obj.key, case_id, remote_identity, normalize_etag(obj.etag),
                obj.version_id, obj.size, package_sha256, package_id, status,
                error_message, checked_at,
                checked_at if status == "IMPORTED" else None,
            ),
        )


def _case_id_from_key(prefix: str, key: str) -> str | None:
    if not key.startswith(prefix):
        return None
    relative = key[len(prefix):]
    parts = relative.split("/")
    if len(parts) != 2 or parts[1] != CASE_PACKAGE_NAME or not parts[0]:
        return None
    case_id = parts[0].strip().upper()
    if re.fullmatch(r"[A-Z0-9][A-Z0-9_.-]{0,127}", case_id) is None:
        return None
    return case_id


def _iter_case_inbox_objects(
    config: AppConfig, client: Any
) -> Iterator[B2ObjectInfo]:
    """List the case prefix independently from the archive paginator."""
    if config.b2_bucket_name is None:
        raise FingerprintPackageError("B2 bucket configuration is missing")
    continuation: str | None = None
    while True:
        arguments: dict[str, Any] = {
            "Bucket": config.b2_bucket_name,
            "Prefix": config.b2_case_inbox_prefix,
        }
        if continuation is not None:
            arguments["ContinuationToken"] = continuation
        try:
            response = client.list_objects_v2(**arguments)
        except Exception as error:
            raise_safe_b2_error(error)
        # A strict Mapping check also makes older offline mocks, which only
        # provide the archive paginator, behave as an empty case inbox.
        if not isinstance(response, Mapping):
            return
        for item in response.get("Contents", ()):
            if not isinstance(item, Mapping) or item.get("Key") is None:
                continue
            last_modified = item.get("LastModified")
            yield B2ObjectInfo(
                key=str(item["Key"]), size=int(item.get("Size", 0)),
                etag=None if item.get("ETag") is None else str(item["ETag"]),
                version_id=(
                    None if item.get("VersionId") is None
                    else str(item["VersionId"])
                ),
                last_modified=(
                    last_modified if isinstance(last_modified, datetime) else None
                ),
            )
        if not response.get("IsTruncated"):
            return
        token = response.get("NextContinuationToken")
        if token is None:
            return
        continuation = str(token)


def _remote_object_identity(obj: B2ObjectInfo) -> str:
    if _clean(obj.version_id):
        return f"version:{obj.version_id}"
    etag = normalize_etag(obj.etag)
    if etag:
        return f"etag:{etag}:size:{obj.size}"
    modified = "" if obj.last_modified is None else obj.last_modified.isoformat()
    return f"modified:{modified}:size:{obj.size}"


def _match_id(
    case_id: str,
    reference_kind: str,
    reference_label: str,
    media_type: str,
    source_key: str,
    identity: str,
    category: str,
) -> str:
    canonical = "\0".join(
        (case_id, reference_kind, reference_label, media_type, source_key, identity, category)
    )
    return "MATCH_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24].upper()


def _result_media_key(
    config: AppConfig, case_id: str, source_key: str, identity: str
) -> str:
    basename = PurePosixPath(source_key).name or "matched_media"
    safe_name = re.sub(r"[^A-Za-z0-9._ -]+", "_", basename).strip(" .")
    safe_name = safe_name or "matched_media"
    digest = hashlib.sha256(
        f"{source_key}\0{identity}".encode("utf-8")
    ).hexdigest()[:16]
    return (
        f"{config.b2_case_results_prefix}{case_id}/matched_media/"
        f"{digest}_{safe_name}"
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _clean(value: object) -> str | None:
    text = "" if value is None else str(value).strip()
    return text or None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
