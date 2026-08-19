"""Hash-only image and ordered video-sequence matching over local indexes."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

from app.database import (
    ExtendedMatchRecord, clear_extended_matches, get_archive_video_frames,
    get_hash_only_references, get_indexed_archive_videos,
    get_indexed_media_objects, get_indexed_reference_videos,
    get_reference_video_frames, open_database, upsert_extended_match,
)
from app.matcher import MatchThresholds, hamming_distance


@dataclass(frozen=True, slots=True)
class FrameFingerprint:
    timestamp: float
    phash: str
    dhash: str


@dataclass(frozen=True, slots=True)
class FrameEvidence:
    reference_timestamp: float
    archive_timestamp: float
    phash_distance: int
    dhash_distance: int


@dataclass(frozen=True, slots=True)
class VideoSequenceResult:
    reference_frame_count: int
    matched_frame_count: int
    order_consistent: bool
    is_candidate: bool
    evidence: tuple[FrameEvidence, ...]

    @property
    def match_ratio(self) -> float:
        if self.reference_frame_count == 0:
            return 0.0
        return self.matched_frame_count / self.reference_frame_count


@dataclass(frozen=True, slots=True)
class ExtendedMatchSummary:
    hash_image_references: int
    reference_videos: int
    archive_images: int
    archive_videos: int
    comparisons: int
    hash_image_matches: int
    hash_image_in_video_matches: int
    exact_video_matches: int
    perceptual_video_matches: int
    interrupted: bool = False

    @property
    def stored_matches(self) -> int:
        return (
            self.hash_image_matches + self.hash_image_in_video_matches
            + self.exact_video_matches + self.perceptual_video_matches
        )


class _ExtendedMatchInterrupted(Exception):
    pass


def compare_video_sequences(
    reference_frames: tuple[FrameFingerprint, ...],
    archive_frames: tuple[FrameFingerprint, ...],
    *,
    phash_max: int = 6,
    min_ordered_frames: int = 3,
    min_match_ratio: float = 0.6,
) -> VideoSequenceResult:
    """Greedily find the earliest ordered strong frame sequence.

    Earliest valid selection is optimal for the number of matches in this
    ordered threshold relation. A single frame is never enough evidence.
    """
    if phash_max < 0 or min_ordered_frames < 1:
        raise ValueError("video evidence thresholds are invalid")
    if not 0 < min_match_ratio <= 1:
        raise ValueError("min_match_ratio must be in (0, 1]")
    evidence: list[FrameEvidence] = []
    archive_cursor = 0
    for reference in reference_frames:
        for archive_index in range(archive_cursor, len(archive_frames)):
            archive = archive_frames[archive_index]
            phash_distance = hamming_distance(reference.phash, archive.phash)
            if phash_distance > phash_max:
                continue
            evidence.append(FrameEvidence(
                reference_timestamp=reference.timestamp,
                archive_timestamp=archive.timestamp,
                phash_distance=phash_distance,
                dhash_distance=hamming_distance(reference.dhash, archive.dhash),
            ))
            archive_cursor = archive_index + 1
            break
    matched = len(evidence)
    reference_count = len(reference_frames)
    ratio = matched / reference_count if reference_count else 0.0
    candidate = matched >= 2 and (
        matched >= min_ordered_frames or ratio >= min_match_ratio
    )
    return VideoSequenceResult(
        reference_frame_count=reference_count,
        matched_frame_count=matched,
        order_consistent=True,
        is_candidate=candidate,
        evidence=tuple(evidence),
    )


def _fingerprints(rows) -> tuple[FrameFingerprint, ...]:
    return tuple(FrameFingerprint(
        timestamp=float(row["timestamp"]), phash=str(row["phash"]),
        dhash=str(row["dhash"]),
    ) for row in rows)


def _json(values) -> str:
    return json.dumps(list(values), separators=(",", ":"))


def match_extended_database(
    database_path: str | Path,
    thresholds: MatchThresholds | None = None,
    *,
    video_phash_max: int = 6,
    video_min_ordered_frames: int = 3,
    video_min_match_ratio: float = 0.6,
    stop_event: Event | None = None,
) -> ExtendedMatchSummary:
    """Atomically rebuild all additive match evidence without accessing B2."""
    active_thresholds = thresholds or MatchThresholds()
    counts = {
        "comparisons": 0, "hash_image": 0, "hash_video": 0,
        "exact_video": 0, "perceptual_video": 0,
    }
    hash_references = []
    reference_videos = []
    archive_images = []
    archive_videos = []
    interrupted = False
    created_at = datetime.now(timezone.utc).isoformat()

    def check_stop() -> None:
        if stop_event is not None and stop_event.is_set():
            raise _ExtendedMatchInterrupted

    try:
        with open_database(database_path) as connection:
            hash_references = get_hash_only_references(connection)
            reference_videos = get_indexed_reference_videos(connection)
            archive_images = get_indexed_media_objects(connection)
            archive_videos = get_indexed_archive_videos(connection)
            archive_frame_sets = {
                int(video["id"]): _fingerprints(
                    get_archive_video_frames(connection, int(video["id"]))
                ) for video in archive_videos
            }
            check_stop()
            clear_extended_matches(connection)

            for reference in hash_references:
                check_stop()
                for media in archive_images:
                    check_stop()
                    counts["comparisons"] += 1
                    pd = hamming_distance(reference["phash"], media["phash"])
                    dd = hamming_distance(reference["dhash"], media["dhash"])
                    if pd > active_thresholds.phash_review_max:
                        continue
                    classification = (
                        "strong" if pd <= active_thresholds.phash_strong_max else "review"
                    )
                    upsert_extended_match(connection, ExtendedMatchRecord(
                        reference_type="hash_only_image", reference_id=reference["id"],
                        archive_media_type="image", archive_id=media["id"],
                        match_type=("PERCEPTUAL_STRONG" if classification == "strong" else "PERCEPTUAL_REVIEW"),
                        exact_sha256=None, phash_distance=pd, dhash_distance=dd,
                        reference_frame_count=None, matched_frame_count=None,
                        phash_distances_json=None, dhash_distances_json=None,
                        reference_timestamps_json=None, archive_timestamps_json=None,
                        matching_timestamp=None, frame_order_consistent=None,
                        review_classification=classification, created_at=created_at,
                    ))
                    counts["hash_image"] += 1

                for video in archive_videos:
                    check_stop()
                    frames = archive_frame_sets[int(video["id"])]
                    counts["comparisons"] += len(frames)
                    candidates = []
                    for frame in frames:
                        pd = hamming_distance(reference["phash"], frame.phash)
                        if pd <= active_thresholds.phash_review_max:
                            candidates.append((pd, hamming_distance(reference["dhash"], frame.dhash), frame))
                    if not candidates:
                        continue
                    pd, dd, frame = min(candidates, key=lambda item: (item[0], item[1], item[2].timestamp))
                    classification = (
                        "strong" if pd <= active_thresholds.phash_strong_max else "review"
                    )
                    upsert_extended_match(connection, ExtendedMatchRecord(
                        reference_type="hash_only_image", reference_id=reference["id"],
                        archive_media_type="video", archive_id=video["id"],
                        match_type="IMAGE_HASH_IN_VIDEO_CANDIDATE",
                        exact_sha256=None, phash_distance=pd, dhash_distance=dd,
                        reference_frame_count=None, matched_frame_count=1,
                        phash_distances_json=_json((pd,)),
                        dhash_distances_json=_json((dd,)),
                        reference_timestamps_json=None,
                        archive_timestamps_json=_json((frame.timestamp,)),
                        matching_timestamp=frame.timestamp,
                        frame_order_consistent=None,
                        review_classification=classification, created_at=created_at,
                    ))
                    counts["hash_video"] += 1

            for reference in reference_videos:
                check_stop()
                reference_frames = _fingerprints(
                    get_reference_video_frames(connection, int(reference["id"]))
                )
                for video in archive_videos:
                    check_stop()
                    archive_frames = archive_frame_sets[int(video["id"])]
                    if reference["sha256"] == video["sha256"]:
                        upsert_extended_match(connection, ExtendedMatchRecord(
                            reference_type="reference_video", reference_id=reference["id"],
                            archive_media_type="video", archive_id=video["id"],
                            match_type="EXACT_VIDEO", exact_sha256=True,
                            phash_distance=None, dhash_distance=None,
                            reference_frame_count=len(reference_frames),
                            matched_frame_count=len(reference_frames),
                            phash_distances_json=None, dhash_distances_json=None,
                            reference_timestamps_json=_json(f.timestamp for f in reference_frames),
                            archive_timestamps_json=None, matching_timestamp=0.0,
                            frame_order_consistent=True,
                            review_classification="exact", created_at=created_at,
                        ))
                        counts["exact_video"] += 1
                        counts["comparisons"] += 1
                        continue
                    result = compare_video_sequences(
                        reference_frames, archive_frames,
                        phash_max=video_phash_max,
                        min_ordered_frames=video_min_ordered_frames,
                        min_match_ratio=video_min_match_ratio,
                    )
                    counts["comparisons"] += len(reference_frames) * len(archive_frames)
                    if not result.is_candidate:
                        continue
                    upsert_extended_match(connection, ExtendedMatchRecord(
                        reference_type="reference_video", reference_id=reference["id"],
                        archive_media_type="video", archive_id=video["id"],
                        match_type="PERCEPTUAL_VIDEO", exact_sha256=False,
                        phash_distance=min(e.phash_distance for e in result.evidence),
                        dhash_distance=min(e.dhash_distance for e in result.evidence),
                        reference_frame_count=result.reference_frame_count,
                        matched_frame_count=result.matched_frame_count,
                        phash_distances_json=_json(e.phash_distance for e in result.evidence),
                        dhash_distances_json=_json(e.dhash_distance for e in result.evidence),
                        reference_timestamps_json=_json(e.reference_timestamp for e in result.evidence),
                        archive_timestamps_json=_json(e.archive_timestamp for e in result.evidence),
                        matching_timestamp=(result.evidence[0].archive_timestamp if result.evidence else None),
                        frame_order_consistent=result.order_consistent,
                        review_classification="strong_ordered_sequence",
                        created_at=created_at,
                    ))
                    counts["perceptual_video"] += 1
    except _ExtendedMatchInterrupted:
        interrupted = True

    return ExtendedMatchSummary(
        hash_image_references=len(hash_references),
        reference_videos=len(reference_videos),
        archive_images=len(archive_images), archive_videos=len(archive_videos),
        comparisons=counts["comparisons"],
        hash_image_matches=counts["hash_image"],
        hash_image_in_video_matches=counts["hash_video"],
        exact_video_matches=counts["exact_video"],
        perceptual_video_matches=counts["perceptual_video"],
        interrupted=interrupted,
    )
