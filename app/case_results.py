"""Deterministic per-case metadata and report artifacts."""

from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from app.b2_client import put_b2_bytes
from app.config import AppConfig
from app.database import open_database
from app.package_matcher import REVIEW_CANDIDATE


DETAILED_COLUMNS = (
    "match_id", "case_id", "reference_id", "reference_filename_or_label",
    "match_category", "final_score", "channel_name", "channel_username",
    "channel_link", "message_id", "message_date", "message_link",
    "media_type", "source_b2_key", "result_b2_key", "sha256_exact",
    "phash_distance", "dhash_distance", "whash_distance", "ahash_distance",
    "crop_evidence", "video_start", "video_end", "evidence_summary",
)

CHANNEL_COLUMNS = (
    "channel_name", "channel_username", "channel_link", "matching_media_count",
    "exact_match_count", "confident_match_count", "review_candidate_count",
)

REFERENCE_COLUMNS = (
    "case_id", "reference_id", "reference_filename_or_label", "reference_kind",
    "final_category", "confident_match_count", "review_candidate_count",
)

EXACT_CATEGORIES = frozenset({"EXACT_FILE_MATCH", "EXACT_VIDEO_MATCH"})


@dataclass(frozen=True, slots=True)
class CaseReportSummary:
    case_id: str
    result_dir: Path
    detailed_report: Path
    channel_summary_report: Path
    reference_summary_report: Path
    match_summary_report: Path
    run_summary_report: Path
    total_matches: int
    confident_matches: int
    review_candidates: int
    metadata_files: int
    uploaded_artifacts: int


def export_case_results(
    config: AppConfig,
    case_id: str,
    *,
    client: Any | None = None,
) -> CaseReportSummary:
    """Regenerate a complete current result view locally and optionally in B2."""
    normalized = case_id.strip().upper()
    with open_database(config.database_path) as connection:
        customer_case = connection.execute(
            "SELECT * FROM customer_cases WHERE case_id = ?", (normalized,)
        ).fetchone()
        if customer_case is None:
            raise ValueError(f"customer case not found: {normalized}")
        customer_case_id = int(customer_case["id"])
        matches = connection.execute(
            """
            SELECT * FROM case_matches
            WHERE customer_case_id = ? AND is_current = 1
            ORDER BY reference_label, channel_name, source_b2_key, match_id
            """,
            (customer_case_id,),
        ).fetchall()
        image_references = connection.execute(
            """
            SELECT 'image' AS reference_kind, reference_id, reference_label,
                   filename
            FROM package_image_references WHERE package_id = ?
            """,
            (customer_case["package_id"],),
        ).fetchall()
        video_references = connection.execute(
            """
            SELECT 'video' AS reference_kind, reference_id, reference_label,
                   filename
            FROM package_video_references WHERE package_id = ?
            """,
            (customer_case["package_id"],),
        ).fetchall()
        copy_counts = {
            str(row["copy_status"]): int(row["count"])
            for row in connection.execute(
                """
                SELECT copy_status, COUNT(*) AS count FROM case_media_copies
                WHERE customer_case_id = ? GROUP BY copy_status
                """,
                (customer_case_id,),
            )
        }

    result_dir = config.report_dir / "case-results" / normalized
    metadata_dir = result_dir / "metadata"
    metadata_dir.mkdir(parents=True, exist_ok=True)
    detailed_path = result_dir / "matches_detailed.csv"
    channel_path = result_dir / "channel_summary.csv"
    reference_path = result_dir / "reference_summary.csv"
    match_summary_path = result_dir / "match_summary.json"
    run_summary_path = result_dir / "run_summary.txt"

    detailed_rows = [_detailed_row(normalized, row) for row in matches]
    _write_csv(detailed_path, DETAILED_COLUMNS, detailed_rows)

    channel_totals: dict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
    for row in matches:
        key = (
            _text(row["channel_name"]),
            _text(row["channel_username"]),
            _safe_link(row["channel_link"]),
        )
        totals = channel_totals[key]
        totals["matching"] += 1
        category = str(row["match_category"])
        if category in EXACT_CATEGORIES:
            totals["exact"] += 1
        if category == REVIEW_CANDIDATE:
            totals["review"] += 1
        else:
            totals["confident"] += 1
    channel_rows = [
        {
            "channel_name": key[0], "channel_username": key[1],
            "channel_link": key[2], "matching_media_count": totals["matching"],
            "exact_match_count": totals["exact"],
            "confident_match_count": totals["confident"],
            "review_candidate_count": totals["review"],
        }
        for key, totals in sorted(channel_totals.items())
    ]
    _write_csv(channel_path, CHANNEL_COLUMNS, channel_rows)

    by_reference: dict[str, list[Any]] = defaultdict(list)
    for row in matches:
        by_reference[str(row["reference_label"])].append(row)
    strength = {
        "EXACT_FILE_MATCH": 8, "EXACT_VIDEO_MATCH": 8,
        "VERY_STRONG_VISUAL_MATCH": 7, "STRONG_VISUAL_MATCH": 6,
        "VIDEO_CLIP_MATCH": 6, "CROPPED_OR_EDITED_MATCH": 5,
        "IMAGE_FOUND_IN_VIDEO": 5, "REVIEW_CANDIDATE": 1,
    }
    reference_rows: list[dict[str, object]] = []
    for reference in (*image_references, *video_references):
        found = by_reference.get(str(reference["reference_label"]), [])
        categories = [str(row["match_category"]) for row in found]
        confident = [value for value in categories if value != REVIEW_CANDIDATE]
        reference_rows.append({
            "case_id": normalized,
            "reference_id": reference["reference_id"],
            "reference_filename_or_label": reference["filename"],
            "reference_kind": reference["reference_kind"],
            "final_category": (
                max(confident, key=lambda value: strength.get(value, 0))
                if confident else "NO_CONFIDENT_MATCH"
            ),
            "confident_match_count": len(confident),
            "review_candidate_count": sum(
                value == REVIEW_CANDIDATE for value in categories
            ),
        })
    _write_csv(reference_path, REFERENCE_COLUMNS, reference_rows)

    category_counts = Counter(str(row["match_category"]) for row in matches)
    confident_count = sum(
        category != REVIEW_CANDIDATE for category in category_counts.elements()
    )
    review_count = category_counts[REVIEW_CANDIDATE]
    summary_payload = {
        "case_id": normalized,
        "status": customer_case["status"],
        "active": bool(customer_case["active"]),
        "package_sha256": customer_case["package_sha256"],
        "image_references": int(customer_case["image_reference_count"]),
        "video_references": int(customer_case["video_reference_count"]),
        "total_matches": len(matches),
        "confident_matches": confident_count,
        "review_candidates": review_count,
        "references_without_confident_match": sum(
            row["final_category"] == "NO_CONFIDENT_MATCH" for row in reference_rows
        ),
        "match_categories": dict(sorted(category_counts.items())),
        "copy_status": dict(sorted(copy_counts.items())),
    }
    _write_json(match_summary_path, summary_payload)
    _atomic_write(
        run_summary_path,
        (
            "Case matcher summary\n"
            f"Case ID: {normalized}\n"
            f"Status: {customer_case['status']}\n"
            f"Active: {'yes' if customer_case['active'] else 'no'}\n"
            f"Package SHA256: {customer_case['package_sha256']}\n"
            f"Reference images: {customer_case['image_reference_count']}\n"
            f"Reference videos: {customer_case['video_reference_count']}\n"
            f"Total matches: {len(matches)}\n"
            f"Confident matches: {confident_count}\n"
            f"Review candidates: {review_count}\n"
            "References with no confident match: "
            f"{summary_payload['references_without_confident_match']}\n"
        ).encode("utf-8"),
    )

    metadata_rows = [
        row for row in matches if row["match_category"] != REVIEW_CANDIDATE
    ]
    current_metadata_names = {f"{row['match_id']}.json" for row in metadata_rows}
    for stale in metadata_dir.glob("MATCH_*.json"):
        if stale.name not in current_metadata_names:
            stale.unlink(missing_ok=True)
    metadata_paths: list[tuple[Any, Path]] = []
    for row in metadata_rows:
        path = metadata_dir / f"{row['match_id']}.json"
        _write_json(path, _match_metadata(normalized, row))
        metadata_paths.append((row, path))

    uploaded = 0
    if client is not None:
        report_files = (
            (detailed_path, "text/csv; charset=utf-8"),
            (channel_path, "text/csv; charset=utf-8"),
            (reference_path, "text/csv; charset=utf-8"),
            (match_summary_path, "application/json"),
            (run_summary_path, "text/plain; charset=utf-8"),
        )
        prefix = f"{config.b2_case_results_prefix}{normalized}/"
        for path, content_type in report_files:
            put_b2_bytes(
                config, prefix + path.name, path.read_bytes(),
                content_type=content_type, client=client,
            )
            uploaded += 1
        for row, path in metadata_paths:
            put_b2_bytes(
                config, prefix + f"metadata/{path.name}", path.read_bytes(),
                content_type="application/json", client=client,
            )
            uploaded += 1
            with open_database(config.database_path) as connection:
                connection.execute(
                    "UPDATE case_matches SET metadata_uploaded = 1 WHERE id = ?",
                    (row["id"],),
                )

    return CaseReportSummary(
        case_id=normalized, result_dir=result_dir,
        detailed_report=detailed_path, channel_summary_report=channel_path,
        reference_summary_report=reference_path,
        match_summary_report=match_summary_path, run_summary_report=run_summary_path,
        total_matches=len(matches), confident_matches=confident_count,
        review_candidates=review_count, metadata_files=len(metadata_paths),
        uploaded_artifacts=uploaded,
    )


def _detailed_row(case_id: str, row: Mapping[str, Any]) -> dict[str, object]:
    return {
        "match_id": row["match_id"], "case_id": case_id,
        "reference_id": row["reference_id"],
        "reference_filename_or_label": row["reference_filename"],
        "match_category": row["match_category"], "final_score": row["final_score"],
        "channel_name": _text(row["channel_name"]),
        "channel_username": _text(row["channel_username"]),
        "channel_link": _safe_link(row["channel_link"]),
        "message_id": _csv_value(row["message_id"]),
        "message_date": _csv_value(row["message_date"]),
        "message_link": _safe_link(row["message_link"]),
        "media_type": row["media_type"], "source_b2_key": row["source_b2_key"],
        "result_b2_key": _text(row["result_b2_key"]),
        "sha256_exact": (
            "" if row["sha256_exact"] is None
            else ("yes" if row["sha256_exact"] else "no")
        ),
        "phash_distance": _csv_value(row["phash_distance"]),
        "dhash_distance": _csv_value(row["dhash_distance"]),
        "whash_distance": _csv_value(row["whash_distance"]),
        "ahash_distance": _csv_value(row["ahash_distance"]),
        "crop_evidence": _text(row["crop_evidence"]),
        "video_start": _csv_value(row["video_start"]),
        "video_end": _csv_value(row["video_end"]),
        "evidence_summary": row["evidence_summary"],
    }


def _match_metadata(case_id: str, row: Mapping[str, Any]) -> dict[str, object]:
    payload: dict[str, object] = {
        "case_id": case_id, "match_id": row["match_id"],
        "reference_id": row["reference_id"],
        "reference_filename_or_label": row["reference_filename"],
        "match_category": row["match_category"], "final_score": row["final_score"],
        "source_b2_key": row["source_b2_key"],
        "copied_result_b2_key": row["result_b2_key"],
        "media_type": row["media_type"],
        "sha256_exact": None if row["sha256_exact"] is None else bool(row["sha256_exact"]),
        "phash_distance": row["phash_distance"],
        "dhash_distance": row["dhash_distance"],
        "whash_distance": row["whash_distance"],
        "ahash_distance": row["ahash_distance"],
        "crop_evidence": row["crop_evidence"],
        "evidence_summary": row["evidence_summary"],
    }
    optional = {
        "telegram_entity_id": row["telegram_entity_id"],
        "channel_or_group_title": row["channel_title"] or row["channel_name"],
        "username": row["channel_username"],
        "channel_or_group_public_link": _safe_link(row["channel_link"]),
        "source_link": _safe_link(row["source_link"]),
        "message_id": row["message_id"], "message_date": row["message_date"],
        "message_link": _safe_link(row["message_link"]),
        "frame_timestamp": row["video_timestamp"],
        "start_timestamp": row["video_start"],
        "end_timestamp": row["video_end"],
        "matched_frame_evidence": _json_value(row["matched_frame_evidence_json"]),
    }
    for key, value in optional.items():
        if value is not None and value != "":
            payload[key] = value
    return payload


def _write_csv(
    path: Path, columns: tuple[str, ...], rows: Iterable[Mapping[str, object]]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore", lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _write_json(path: Path, value: object) -> None:
    _atomic_write(
        path,
        (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"),
    )


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.",
            suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
            handle.flush()
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _safe_link(value: object) -> str:
    text = _text(value)
    lowered = text.casefold()
    if "/+" in lowered or "/joinchat/" in lowered:
        return ""
    return text


def _text(value: object) -> str:
    return "" if value is None else str(value)


def _csv_value(value: object) -> object:
    return "" if value is None else value


def _json_value(value: object) -> object | None:
    if value is None:
        return None
    try:
        return json.loads(str(value))
    except (TypeError, ValueError):
        return None
