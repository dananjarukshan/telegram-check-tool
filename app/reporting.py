"""Deterministic CSV and text exports for persisted image matches."""

from __future__ import annotations

import csv
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TextIO

from app.database import (
    get_extended_match_report_rows,
    get_match_report_rows,
    open_database,
)
from app.matcher import MatchType


DETAILED_COLUMNS = (
    "reference_file",
    "reference_filename",
    "reference_sha256",
    "channel_name",
    "message_id",
    "object_key",
    "match_type",
    "sha256_exact",
    "phash_distance",
    "dhash_distance",
    "file_size",
    "etag",
    "reference_type",
    "archive_media_type",
    "reference_frame_count",
    "matched_video_frame_count",
    "phash_distances",
    "dhash_distances",
    "reference_timestamps",
    "archive_timestamps",
    "matching_timestamp",
    "frame_order_consistent",
    "review_classification",
)

CHANNEL_SUMMARY_COLUMNS = (
    "reference_file",
    "channel_name",
    "matching_media_count",
    "exact_match_count",
    "similar_match_count",
)


@dataclass(frozen=True, slots=True)
class ReportExportSummary:
    """Report paths and aggregate counts from one export."""

    detailed_report: Path
    channel_summary_report: Path
    run_summary_report: Path
    total_matches: int
    exact_matches: int
    strong_perceptual_matches: int
    review_perceptual_matches: int
    matched_references: int
    channels_with_matches: int
    reference_summary_report: Path | None = None

    @property
    def similar_matches(self) -> int:
        return self.strong_perceptual_matches + self.review_perceptual_matches


def _atomic_text_file(
    destination: Path,
    writer: Callable[[TextIO], None],
    *,
    newline: str | None = None,
) -> None:
    """Write a complete temporary file before replacing the destination."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline=newline,
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            writer(temporary)
        temporary_path.replace(destination)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _write_csv(
    destination: Path,
    columns: tuple[str, ...],
    rows: Iterable[Mapping[str, object]],
) -> None:
    def write(file_handle: TextIO) -> None:
        csv_writer = csv.DictWriter(
            file_handle,
            fieldnames=columns,
            extrasaction="ignore",
            lineterminator="\n",
        )
        csv_writer.writeheader()
        csv_writer.writerows(rows)

    _atomic_text_file(destination, write, newline="")


def export_match_reports(
    database_path: str | Path, report_dir: str | Path
) -> ReportExportSummary:
    """Export all currently persisted matches without accessing B2."""
    with open_database(database_path) as connection:
        fingerprint_run = connection.execute(
            """
            SELECT * FROM fingerprint_match_runs
            WHERE finished_at IS NOT NULL AND interrupted = 0
            ORDER BY id DESC LIMIT 1
            """
        ).fetchone()
        if fingerprint_run is not None:
            return _export_fingerprint_reports(
                connection, fingerprint_run, Path(report_dir)
            )
        source_rows = get_match_report_rows(connection)
        extended_rows = get_extended_match_report_rows(connection)

    detailed_rows: list[dict[str, object]] = []
    channel_totals: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {"matching": 0, "exact": 0, "similar": 0}
    )
    exact_matches = 0
    strong_matches = 0
    review_matches = 0
    matched_references: set[str] = set()
    channels: set[str] = set()

    for row in source_rows:
        reference_file = str(row["reference_file"])
        channel_name = "" if row["channel_name"] is None else str(row["channel_name"])
        match_type = str(row["match_type"])
        is_exact = bool(row["sha256_exact"])

        detailed_rows.append(
            {
                "reference_file": reference_file,
                "reference_filename": row["reference_filename"],
                "reference_sha256": row["reference_sha256"],
                "channel_name": channel_name,
                "message_id": "" if row["message_id"] is None else row["message_id"],
                "object_key": row["object_key"],
                "match_type": match_type,
                "sha256_exact": "yes" if is_exact else "no",
                "phash_distance": row["phash_distance"],
                "dhash_distance": row["dhash_distance"],
                "file_size": "" if row["file_size"] is None else row["file_size"],
                "etag": "" if row["etag"] is None else row["etag"],
                "reference_type": "reference_image",
                "archive_media_type": "image",
                "reference_frame_count": "",
                "matched_video_frame_count": "",
                "phash_distances": "",
                "dhash_distances": "",
                "reference_timestamps": "",
                "archive_timestamps": "",
                "matching_timestamp": "",
                "frame_order_consistent": "",
                "review_classification": (
                    "exact" if is_exact else
                    ("strong" if match_type == MatchType.PERCEPTUAL_STRONG.value else "review")
                ),
            }
        )

        totals = channel_totals[(reference_file, channel_name)]
        totals["matching"] += 1
        if is_exact:
            exact_matches += 1
            totals["exact"] += 1
        else:
            totals["similar"] += 1
            if match_type == MatchType.PERCEPTUAL_STRONG.value:
                strong_matches += 1
            elif match_type == MatchType.PERCEPTUAL_REVIEW.value:
                review_matches += 1

        matched_references.add(reference_file)
        if channel_name:
            channels.add(channel_name)

    for row in extended_rows:
        reference_file = str(row["reference_file"])
        channel_name = "" if row["channel_name"] is None else str(row["channel_name"])
        match_type = str(row["match_type"])
        exact_value = row["sha256_exact"]
        exact_text = "unknown" if exact_value is None else ("yes" if exact_value else "no")
        detailed_rows.append(
            {
                "reference_file": reference_file,
                "reference_filename": row["reference_filename"],
                "reference_sha256": "" if row["reference_sha256"] is None else row["reference_sha256"],
                "channel_name": channel_name,
                "message_id": "" if row["message_id"] is None else row["message_id"],
                "object_key": row["object_key"],
                "match_type": match_type,
                "sha256_exact": exact_text,
                "phash_distance": "" if row["phash_distance"] is None else row["phash_distance"],
                "dhash_distance": "" if row["dhash_distance"] is None else row["dhash_distance"],
                "file_size": "" if row["file_size"] is None else row["file_size"],
                "etag": "" if row["etag"] is None else row["etag"],
                "reference_type": row["reference_type"],
                "archive_media_type": row["archive_media_type"],
                "reference_frame_count": "" if row["reference_frame_count"] is None else row["reference_frame_count"],
                "matched_video_frame_count": "" if row["matched_frame_count"] is None else row["matched_frame_count"],
                "phash_distances": "" if row["phash_distances_json"] is None else row["phash_distances_json"],
                "dhash_distances": "" if row["dhash_distances_json"] is None else row["dhash_distances_json"],
                "reference_timestamps": "" if row["reference_timestamps_json"] is None else row["reference_timestamps_json"],
                "archive_timestamps": "" if row["archive_timestamps_json"] is None else row["archive_timestamps_json"],
                "matching_timestamp": "" if row["matching_timestamp"] is None else row["matching_timestamp"],
                "frame_order_consistent": "" if row["frame_order_consistent"] is None else ("yes" if row["frame_order_consistent"] else "no"),
                "review_classification": row["review_classification"],
            }
        )
        totals = channel_totals[(reference_file, channel_name)]
        totals["matching"] += 1
        if exact_value:
            exact_matches += 1
            totals["exact"] += 1
        else:
            totals["similar"] += 1
            if row["review_classification"] in ("strong", "strong_ordered_sequence"):
                strong_matches += 1
            else:
                review_matches += 1
        matched_references.add(f"{row['reference_type']}:{reference_file}")
        if channel_name:
            channels.add(channel_name)

    channel_rows = [
        {
            "reference_file": reference_file,
            "channel_name": channel_name,
            "matching_media_count": totals["matching"],
            "exact_match_count": totals["exact"],
            "similar_match_count": totals["similar"],
        }
        for (reference_file, channel_name), totals in sorted(
            channel_totals.items(),
            key=lambda item: (item[0][0].casefold(), item[0][1].casefold()),
        )
    ]

    destination_dir = Path(report_dir)
    detailed_path = destination_dir / "matches_detailed.csv"
    channel_summary_path = destination_dir / "channel_summary.csv"
    run_summary_path = destination_dir / "run_summary.txt"
    detailed_rows.sort(
        key=lambda row: (
            str(row["reference_file"]).casefold(),
            str(row["channel_name"]).casefold(),
            str(row["object_key"]).casefold(),
            str(row["match_type"]),
        )
    )
    _write_csv(detailed_path, DETAILED_COLUMNS, detailed_rows)
    _write_csv(channel_summary_path, CHANNEL_SUMMARY_COLUMNS, channel_rows)

    total_matches = len(detailed_rows)
    similar_matches = strong_matches + review_matches

    def write_run_summary(file_handle: TextIO) -> None:
        file_handle.write("Matching run totals\n")
        file_handle.write(f"Total matches: {total_matches}\n")
        file_handle.write(f"Exact matches: {exact_matches}\n")
        file_handle.write(f"Similar matches: {similar_matches}\n")
        file_handle.write(f"Strong perceptual matches: {strong_matches}\n")
        file_handle.write(f"Review perceptual matches: {review_matches}\n")
        file_handle.write(f"Matched references: {len(matched_references)}\n")
        file_handle.write(f"Matched reference images: {len(matched_references)}\n")
        file_handle.write(f"Channels with matches: {len(channels)}\n")

    _atomic_text_file(run_summary_path, write_run_summary, newline="\n")

    return ReportExportSummary(
        detailed_report=detailed_path,
        channel_summary_report=channel_summary_path,
        run_summary_report=run_summary_path,
        total_matches=total_matches,
        exact_matches=exact_matches,
        strong_perceptual_matches=strong_matches,
        review_perceptual_matches=review_matches,
        matched_references=len(matched_references),
        channels_with_matches=len(channels),
    )


FINGERPRINT_DETAILED_COLUMNS = (
    "case_id", "reference_id", "reference_label", "reference_filename",
    "match_category", "channel",
    "B2_object_key", "message_id", "media_type", "video_timestamp",
    "video_start_timestamp", "video_end_timestamp", "sha256_exact",
    "phash_distance", "dhash_distance", "whash_distance", "ahash_distance",
    "aspect_ratio_difference", "crop_match", "embedding_similarity",
    "final_score", "matched_reference_frames", "total_reference_frames",
    "per_frame_evidence", "evidence_summary",
)

FINGERPRINT_CHANNEL_COLUMNS = (
    "reference_id", "reference_label", "channel", "matching_media_count", "exact_match_count",
    "confident_visual_match_count", "review_candidate_count",
)

REFERENCE_SUMMARY_COLUMNS = (
    "case_id", "reference_id", "reference_label", "reference_filename",
    "reference_kind", "final_category",
    "confident_match_count", "review_candidate_count",
    "closest_phash_candidate", "closest_dhash_candidate",
    "closest_candidate_phash_distance", "closest_candidate_dhash_distance",
    "archive_has_phash", "archive_has_dhash", "archive_has_whash",
    "archive_has_ahash", "video_frames_searched", "crop_hashes_available",
    "embeddings_available", "diagnostic",
    "index_coverage_complete", "index_coverage_details",
)


def _export_fingerprint_reports(
    connection, run, destination_dir: Path
) -> ReportExportSummary:
    """Export the latest complete package match run with all raw evidence."""
    run_id = int(run["id"])
    results = connection.execute(
        "SELECT * FROM fingerprint_match_results WHERE run_id = ? ORDER BY reference_id, channel, object_key, match_category",
        (run_id,),
    ).fetchall()
    diagnostics = connection.execute(
        "SELECT * FROM fingerprint_no_match_diagnostics WHERE run_id = ?",
        (run_id,),
    ).fetchall()
    package_id = int(run["package_id"])
    package = connection.execute(
        "SELECT * FROM fingerprint_packages WHERE id = ?", (package_id,)
    ).fetchone()
    customer_case = connection.execute(
        "SELECT * FROM customer_cases WHERE package_id = ?", (package_id,)
    ).fetchone()
    case_id = "" if customer_case is None else str(customer_case["case_id"])
    image_references = connection.execute(
        "SELECT reference_id, reference_label, filename FROM package_image_references WHERE package_id = ?",
        (package_id,),
    ).fetchall()
    video_references = connection.execute(
        "SELECT reference_id, reference_label, filename FROM package_video_references WHERE package_id = ?",
        (package_id,),
    ).fetchall()

    detailed_rows = [
        {
            "case_id": case_id,
            "reference_id": row["reference_id"],
            "reference_label": row["reference_label"],
            "reference_filename": row["reference_filename"],
            "match_category": row["match_category"],
            "channel": "" if row["channel"] is None else row["channel"],
            "B2_object_key": "" if row["object_key"] is None else row["object_key"],
            "message_id": "" if row["message_id"] is None else row["message_id"],
            "media_type": "" if row["archive_media_type"] is None else row["archive_media_type"],
            "video_timestamp": _csv_value(row["video_timestamp"]),
            "video_start_timestamp": _csv_value(row["video_start_timestamp"]),
            "video_end_timestamp": _csv_value(row["video_end_timestamp"]),
            "sha256_exact": (
                "" if row["sha256_exact"] is None
                else ("yes" if row["sha256_exact"] else "no")
            ),
            "phash_distance": _csv_value(row["phash_distance"]),
            "dhash_distance": _csv_value(row["dhash_distance"]),
            "whash_distance": _csv_value(row["whash_distance"]),
            "ahash_distance": _csv_value(row["ahash_distance"]),
            "aspect_ratio_difference": _csv_value(row["aspect_ratio_difference"]),
            "crop_match": _csv_value(row["crop_match"]),
            "embedding_similarity": _csv_value(row["embedding_similarity"]),
            "final_score": row["final_score"],
            "matched_reference_frames": _csv_value(row["matched_reference_frames"]),
            "total_reference_frames": _csv_value(row["total_reference_frames"]),
            "per_frame_evidence": "" if row["per_frame_evidence_json"] is None else row["per_frame_evidence_json"],
            "evidence_summary": row["evidence_summary"],
        }
        for row in results
    ]

    channel_totals: dict[tuple[str, str, str], dict[str, int]] = defaultdict(
        lambda: {"matching": 0, "exact": 0, "confident": 0, "review": 0}
    )
    for row in results:
        key = (
            str(row["reference_id"]),
            str(row["reference_label"]),
            "" if row["channel"] is None else str(row["channel"]),
        )
        totals = channel_totals[key]
        totals["matching"] += 1
        category = str(row["match_category"])
        if category in {"EXACT_FILE_MATCH", "EXACT_VIDEO_MATCH"}:
            totals["exact"] += 1
        elif category == "REVIEW_CANDIDATE":
            totals["review"] += 1
        else:
            totals["confident"] += 1
    channel_rows = [
        {
            "reference_id": reference_id,
            "reference_label": reference_label,
            "channel": channel,
            "matching_media_count": totals["matching"],
            "exact_match_count": totals["exact"],
            "confident_visual_match_count": totals["confident"],
            "review_candidate_count": totals["review"],
        }
        for (reference_id, reference_label, channel), totals in sorted(channel_totals.items())
    ]

    results_by_reference: dict[str, list] = defaultdict(list)
    for row in results:
        results_by_reference[str(row["reference_label"])].append(row)
    diagnostic_by_reference = {
        str(row["reference_label"]): row for row in diagnostics
    }
    strength = {
        "EXACT_FILE_MATCH": 6, "EXACT_VIDEO_MATCH": 6,
        "VERY_STRONG_VISUAL_MATCH": 5,
        "STRONG_VISUAL_MATCH": 4, "CROPPED_OR_EDITED_MATCH": 3,
        "IMAGE_FOUND_IN_VIDEO": 3, "VIDEO_CLIP_MATCH": 4,
        "REVIEW_CANDIDATE": 1,
    }
    reference_rows = []
    for kind, references in (("image", image_references), ("video", video_references)):
        for reference in references:
            reference_id = str(reference["reference_id"])
            reference_label = str(reference["reference_label"])
            matched = results_by_reference.get(reference_label, [])
            categories = [str(row["match_category"]) for row in matched]
            diagnostic = diagnostic_by_reference.get(reference_label)
            final_category = (
                max(categories, key=lambda value: strength.get(value, 0))
                if categories and any(value != "REVIEW_CANDIDATE" for value in categories)
                else "NO_CONFIDENT_MATCH"
            )
            reference_rows.append(
                {
                    "case_id": case_id,
                    "reference_id": reference_id,
                    "reference_label": reference_label,
                    "reference_filename": reference["filename"],
                    "reference_kind": kind,
                    "final_category": final_category,
                    "confident_match_count": sum(value != "REVIEW_CANDIDATE" for value in categories),
                    "review_candidate_count": sum(value == "REVIEW_CANDIDATE" for value in categories),
                    "closest_phash_candidate": _diagnostic_value(
                        diagnostic, "closest_phash_candidate"
                    ),
                    "closest_dhash_candidate": _diagnostic_value(
                        diagnostic, "closest_dhash_candidate"
                    ),
                    "closest_candidate_phash_distance": _diagnostic_value(diagnostic, "closest_phash_distance"),
                    "closest_candidate_dhash_distance": _diagnostic_value(diagnostic, "closest_dhash_distance"),
                    "archive_has_phash": _diagnostic_boolean(diagnostic, "archive_has_phash"),
                    "archive_has_dhash": _diagnostic_boolean(diagnostic, "archive_has_dhash"),
                    "archive_has_whash": _diagnostic_boolean(diagnostic, "archive_has_whash"),
                    "archive_has_ahash": _diagnostic_boolean(diagnostic, "archive_has_ahash"),
                    "video_frames_searched": _diagnostic_value(diagnostic, "video_frames_searched"),
                    "crop_hashes_available": _diagnostic_boolean(diagnostic, "crop_hashes_available"),
                    "embeddings_available": _diagnostic_boolean(diagnostic, "embeddings_available"),
                    "diagnostic": "" if diagnostic is None else diagnostic["reason"],
                    "index_coverage_complete": _diagnostic_boolean(
                        diagnostic, "index_coverage_complete"
                    ),
                    "index_coverage_details": _diagnostic_value(
                        diagnostic, "index_coverage_details_json"
                    ),
                }
            )

    detailed_path = destination_dir / "matches_detailed.csv"
    channel_path = destination_dir / "channel_summary.csv"
    reference_path = destination_dir / "reference_summary.csv"
    summary_path = destination_dir / "run_summary.txt"
    _write_csv(detailed_path, FINGERPRINT_DETAILED_COLUMNS, detailed_rows)
    _write_csv(channel_path, FINGERPRINT_CHANNEL_COLUMNS, channel_rows)
    _write_csv(reference_path, REFERENCE_SUMMARY_COLUMNS, reference_rows)

    exact = sum(
        row["match_category"] in {"EXACT_FILE_MATCH", "EXACT_VIDEO_MATCH"}
        for row in results
    )
    review = sum(row["match_category"] == "REVIEW_CANDIDATE" for row in results)
    confident = len(results) - review
    channels = {str(row["channel"]) for row in results if row["channel"]}
    matched_references = {
        str(row["reference_label"]) for row in results
        if row["match_category"] != "REVIEW_CANDIDATE"
    }

    def write_summary(handle: TextIO) -> None:
        handle.write("Fingerprint package matching run\n")
        handle.write(f"Case ID: {case_id}\n")
        handle.write(f"Run ID: {run_id}\n")
        handle.write(f"Fingerprint schema version: {package['fingerprint_schema_version']}\n")
        handle.write(f"Normalization version: {package['normalization_version']}\n")
        handle.write(f"Reference images: {len(image_references)}\n")
        handle.write(f"Reference videos: {len(video_references)}\n")
        handle.write(f"Archive images searched: {run['archive_images_searched']}\n")
        handle.write(f"Archive video frames searched: {run['archive_video_frames_searched']}\n")
        handle.write(f"Total result rows: {len(results)}\n")
        handle.write(f"Exact file matches: {exact}\n")
        handle.write(f"Confident matches: {confident}\n")
        handle.write(f"Review candidates: {review}\n")
        handle.write(f"References with no confident match: {len(diagnostics)}\n")
        handle.write(f"Channels containing matches: {len(channels)}\n")

    _atomic_text_file(summary_path, write_summary, newline="\n")
    return ReportExportSummary(
        detailed_report=detailed_path,
        channel_summary_report=channel_path,
        run_summary_report=summary_path,
        total_matches=len(results),
        exact_matches=exact,
        strong_perceptual_matches=confident - exact,
        review_perceptual_matches=review,
        matched_references=len(matched_references),
        channels_with_matches=len(channels),
        reference_summary_report=reference_path,
    )


def _csv_value(value: object) -> object:
    return "" if value is None else value


def _diagnostic_value(row, field: str) -> object:
    return "" if row is None or row[field] is None else row[field]


def _diagnostic_boolean(row, field: str) -> str:
    return "" if row is None else ("yes" if row[field] else "no")
