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
