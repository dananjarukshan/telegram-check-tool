"""Staged multi-hash matching for imported fingerprint packages."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Any, Iterable

from app.config import AppConfig
from app.database import (
    open_database,
    query_hash_band_candidates,
    replace_hash_bands,
)
from app.fingerprint_self_test import assert_fingerprint_self_test
from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    GENERATOR_VERSION,
    NORMALIZATION_VERSION,
    serialized_algorithm_metadata,
)


EXACT_FILE_MATCH = "EXACT_FILE_MATCH"
EXACT_VIDEO_MATCH = "EXACT_VIDEO_MATCH"
VERY_STRONG_VISUAL_MATCH = "VERY_STRONG_VISUAL_MATCH"
STRONG_VISUAL_MATCH = "STRONG_VISUAL_MATCH"
CROPPED_OR_EDITED_MATCH = "CROPPED_OR_EDITED_MATCH"
IMAGE_FOUND_IN_VIDEO = "IMAGE_FOUND_IN_VIDEO"
VIDEO_CLIP_MATCH = "VIDEO_CLIP_MATCH"
REVIEW_CANDIDATE = "REVIEW_CANDIDATE"
NO_CONFIDENT_MATCH = "NO_CONFIDENT_MATCH"


@dataclass(frozen=True, slots=True)
class PackageMatchThresholds:
    phash_strong_max: int = 6
    phash_review_max: int = 10
    hash_candidate_max: int = 18
    dhash_support_max: int = 10
    whash_support_max: int = 10
    ahash_support_max: int = 10
    aspect_ratio_max_difference: float = 0.08
    crop_strong_min: float = 0.82
    crop_review_min: float = 0.65
    embedding_strong_min: float = 0.92
    embedding_review_min: float = 0.82
    score_very_strong_min: float = 0.90
    score_strong_min: float = 0.78
    score_review_min: float = 0.62
    candidate_limit: int = 500
    video_frame_phash_max: int = 6
    video_min_ordered_frames: int = 3
    video_min_match_ratio: float = 0.60

    @classmethod
    def from_config(cls, config: AppConfig) -> "PackageMatchThresholds":
        return cls(
            phash_strong_max=config.phash_strong_max,
            phash_review_max=config.phash_review_max,
            hash_candidate_max=config.hash_candidate_max,
            dhash_support_max=config.dhash_support_max,
            whash_support_max=config.whash_support_max,
            ahash_support_max=config.ahash_support_max,
            aspect_ratio_max_difference=config.aspect_ratio_max_difference,
            crop_strong_min=config.crop_strong_min,
            crop_review_min=config.crop_review_min,
            embedding_strong_min=config.embedding_strong_min,
            embedding_review_min=config.embedding_review_min,
            score_very_strong_min=config.score_very_strong_min,
            score_strong_min=config.score_strong_min,
            score_review_min=config.score_review_min,
            candidate_limit=config.match_candidate_limit,
            video_frame_phash_max=config.video_frame_phash_max,
            video_min_ordered_frames=config.video_min_ordered_frames,
            video_min_match_ratio=config.video_min_match_ratio,
        )


@dataclass(frozen=True, slots=True)
class PackageMatchSummary:
    run_id: int
    image_references: int
    video_references: int
    archive_images: int
    archive_videos: int
    archive_video_frames: int
    results: int
    exact_matches: int
    confident_matches: int
    review_candidates: int
    no_confident_matches: int
    interrupted: bool = False


@dataclass(frozen=True, slots=True)
class ImageEvidence:
    category: str | None
    sha256_exact: bool
    phash_distance: int | None
    dhash_distance: int | None
    whash_distance: int | None
    ahash_distance: int | None
    aspect_ratio_difference: float | None
    crop_match: float | None
    embedding_similarity: float | None
    final_score: float
    summary: str


@dataclass(frozen=True, slots=True)
class FrameDatum:
    id: int
    video_id: int
    frame_index: int
    timestamp: float
    phash: str
    dhash: str
    whash: str | None
    embedding: tuple[float, ...] | None = None


class _BKNode:
    __slots__ = ("value", "ids", "children")

    def __init__(self, value: int, entity_id: int):
        self.value = value
        self.ids = {entity_id}
        self.children: dict[int, _BKNode] = {}


class HammingBKTree:
    """Metric tree over 64-bit integers using bitwise Hamming distance."""

    def __init__(self) -> None:
        self.root: _BKNode | None = None

    def add(self, value: str | None, entity_id: int) -> None:
        if value is None:
            return
        try:
            numeric = int(value, 16)
        except (TypeError, ValueError):
            return
        if self.root is None:
            self.root = _BKNode(numeric, entity_id)
            return
        node = self.root
        while True:
            distance = (numeric ^ node.value).bit_count()
            if distance == 0:
                node.ids.add(entity_id)
                return
            child = node.children.get(distance)
            if child is None:
                node.children[distance] = _BKNode(numeric, entity_id)
                return
            node = child

    def query(self, value: str | None, radius: int) -> set[int]:
        if self.root is None or value is None:
            return set()
        try:
            numeric = int(value, 16)
        except (TypeError, ValueError):
            return set()
        results: set[int] = set()
        stack = [self.root]
        while stack:
            node = stack.pop()
            distance = (numeric ^ node.value).bit_count()
            if distance <= radius:
                results.update(node.ids)
            low, high = distance - radius, distance + radius
            stack.extend(
                child
                for edge, child in node.children.items()
                if low <= edge <= high
            )
        return results

    def nearest(self, value: str | None) -> tuple[int | None, set[int]]:
        for radius in range(65):
            ids = self.query(value, radius)
            if ids:
                return radius, ids
        return None, set()


def hamming_distance(first: str | None, second: str | None) -> int | None:
    if first is None or second is None:
        return None
    try:
        if len(first) != 16 or len(second) != 16:
            return None
        return (int(first, 16) ^ int(second, 16)).bit_count()
    except (TypeError, ValueError):
        return None


def cosine_similarity(
    first: tuple[float, ...] | None, second: tuple[float, ...] | None
) -> float | None:
    if first is None or second is None or len(first) != len(second) or not first:
        return None
    first_norm = math.sqrt(sum(value * value for value in first))
    second_norm = math.sqrt(sum(value * value for value in second))
    if first_norm == 0 or second_norm == 0:
        return 0.0
    result = sum(a * b for a, b in zip(first, second)) / (first_norm * second_norm)
    return max(-1.0, min(1.0, result))


def crop_match_score(reference: tuple[str, ...], archive: tuple[str, ...]) -> float | None:
    """Compare segment arrays as candidate sets using only bitwise distances."""
    if not reference or not archive:
        return None
    nearest = [
        min((int(ref, 16) ^ int(candidate, 16)).bit_count() for candidate in archive)
        for ref in reference
    ]
    similarities = [1.0 - distance / 64.0 for distance in nearest]
    coverage = sum(distance <= 10 for distance in nearest) / len(nearest)
    return round(
        0.55 * max(similarities)
        + 0.30 * (sum(similarities) / len(similarities))
        + 0.15 * coverage,
        6,
    )


def compare_image_fingerprints(
    reference: sqlite3.Row,
    archive: sqlite3.Row,
    thresholds: PackageMatchThresholds,
    *,
    embedding_model_sha256: str | None,
) -> ImageEvidence:
    exact = bool(reference["sha256"] and reference["sha256"] == archive["sha256"])
    distances = {
        name: hamming_distance(reference[name], archive[name])
        for name in ("phash", "dhash", "whash", "ahash")
    }
    reference_ratio = _float_optional(reference["aspect_ratio"])
    archive_ratio = _float_optional(archive["aspect_ratio"])
    aspect_difference = None
    if reference_ratio and archive_ratio:
        aspect_difference = abs(reference_ratio - archive_ratio) / max(
            reference_ratio, archive_ratio
        )
    reference_crop = _hash_array(reference["crop_resistant_phash_json"])
    archive_crop = _hash_array(archive["crop_resistant_phash_json"])
    crop_score = crop_match_score(reference_crop, archive_crop)
    embedding_score = None
    if (
        embedding_model_sha256
        and archive["embedding_model_sha256"] == embedding_model_sha256
    ):
        embedding_score = cosine_similarity(
            _embedding(reference["visual_embedding_json"]),
            _embedding(archive["visual_embedding_json"]),
        )
    score = _image_score(distances, aspect_difference, crop_score, embedding_score)
    pd = distances["phash"]
    support = sum(
        distance is not None and distance <= maximum
        for distance, maximum in (
            (distances["dhash"], thresholds.dhash_support_max),
            (distances["whash"], thresholds.whash_support_max),
            (distances["ahash"], thresholds.ahash_support_max),
        )
    )
    if exact:
        category = EXACT_FILE_MATCH
        score = 1.0
    elif (
        (crop_score is not None and crop_score >= thresholds.crop_strong_min)
        or (
            embedding_score is not None
            and embedding_score >= thresholds.embedding_strong_min
        )
    ) and (
        pd is None
        or pd > thresholds.phash_strong_max
        or (aspect_difference or 0.0) > thresholds.aspect_ratio_max_difference / 2
    ):
        category = CROPPED_OR_EDITED_MATCH
    elif (
        pd is not None
        and pd <= thresholds.phash_strong_max
        and support >= 2
        and score >= thresholds.score_very_strong_min
    ):
        category = VERY_STRONG_VISUAL_MATCH
    elif (
        (pd is not None and pd <= thresholds.phash_strong_max)
        or support >= 3
        or score >= thresholds.score_strong_min
    ):
        category = STRONG_VISUAL_MATCH
    elif (
        (crop_score is not None and crop_score >= thresholds.crop_strong_min)
        or (
            embedding_score is not None
            and embedding_score >= thresholds.embedding_strong_min
        )
    ):
        category = CROPPED_OR_EDITED_MATCH
    elif (
        (pd is not None and pd <= thresholds.phash_review_max)
        or support >= 2
        or (crop_score is not None and crop_score >= thresholds.crop_review_min)
        or (
            embedding_score is not None
            and embedding_score >= thresholds.embedding_review_min
        )
        or score >= thresholds.score_review_min
    ):
        category = REVIEW_CANDIDATE
    else:
        category = None
    summary = _evidence_summary(
        exact, distances, aspect_difference, crop_score, embedding_score, score
    )
    return ImageEvidence(
        category, exact, distances["phash"], distances["dhash"],
        distances["whash"], distances["ahash"], aspect_difference,
        crop_score, embedding_score, score, summary,
    )


def _image_score(
    distances: dict[str, int | None],
    aspect_difference: float | None,
    crop_score: float | None,
    embedding_score: float | None,
) -> float:
    weighted: list[tuple[float, float]] = []
    for name, weight in (("phash", 0.30), ("dhash", 0.12), ("whash", 0.15), ("ahash", 0.08)):
        distance = distances[name]
        if distance is not None:
            weighted.append((weight, 1.0 - distance / 64.0))
    if aspect_difference is not None:
        weighted.append((0.05, max(0.0, 1.0 - aspect_difference / 0.25)))
    if crop_score is not None:
        weighted.append((0.20, crop_score))
    if embedding_score is not None:
        weighted.append((0.10, max(0.0, embedding_score)))
    total_weight = sum(weight for weight, _ in weighted)
    return round(
        sum(weight * value for weight, value in weighted) / total_weight
        if total_weight else 0.0,
        6,
    )


def _evidence_summary(
    exact: bool,
    distances: dict[str, int | None],
    aspect: float | None,
    crop: float | None,
    embedding_score: float | None,
    score: float,
) -> str:
    parts = [f"sha256_exact={'yes' if exact else 'no'}"]
    parts.extend(
        f"{name}_distance={value if value is not None else 'unavailable'}"
        for name, value in distances.items()
    )
    parts.extend(
        (
            f"aspect_ratio_difference={_display(aspect)}",
            f"crop_match={_display(crop)}",
            f"embedding_similarity={_display(embedding_score)}",
            f"final_score={score:.6f}",
        )
    )
    return "; ".join(parts)


def _index_coverage(connection: sqlite3.Connection) -> tuple[bool, dict[str, Any]]:
    """Describe whether the latest full B2 scans produced a usable complete index."""

    image_run = connection.execute(
        "SELECT * FROM index_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    video_run = connection.execute(
        "SELECT * FROM video_index_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()

    def completed(run: sqlite3.Row | None) -> bool:
        return bool(
            run is not None
            and run["finished_at"] is not None
            and not bool(run["dry_run"])
            and not bool(run["interrupted"])
            and int(run["errors"]) == 0
            and run["fatal_error"] is None
            and bool(run["scan_complete"])
        )

    incomplete_images = int(connection.execute(
        """
        SELECT COUNT(*) FROM media_objects
        WHERE LOWER(status) != 'indexed'
           OR fingerprint_upgrade_status != 'complete'
        """
    ).fetchone()[0])
    incomplete_videos = int(connection.execute(
        """
        SELECT COUNT(*) FROM archive_videos
        WHERE LOWER(status) != 'indexed'
           OR fingerprint_upgrade_status != 'complete'
        """
    ).fetchone()[0])
    details = {
        "image_scan_complete": completed(image_run),
        "video_scan_complete": completed(video_run),
        "incomplete_image_objects": incomplete_images,
        "incomplete_video_objects": incomplete_videos,
        "image_objects_discovered": (
            0 if image_run is None else int(image_run["objects_scanned"])
        ),
        "video_objects_discovered": (
            0 if video_run is None else int(video_run["objects_scanned"])
        ),
    }
    return (
        details["image_scan_complete"]
        and details["video_scan_complete"]
        and incomplete_images == 0
        and incomplete_videos == 0,
        details,
    )


def match_fingerprint_package(
    database_path: str | Path,
    package_id: int,
    thresholds: PackageMatchThresholds | None = None,
    *,
    stop_event: Event | None = None,
    archive_image_ids: Iterable[int] | None = None,
    archive_video_ids: Iterable[int] | None = None,
) -> PackageMatchSummary:
    """Run the existing match stages over the full archive or an explicit scope."""
    assert_fingerprint_self_test()
    active = thresholds or PackageMatchThresholds()
    interrupted = False
    with open_database(database_path) as connection:
        package = connection.execute(
            "SELECT * FROM fingerprint_packages WHERE id = ?", (package_id,)
        ).fetchone()
        if package is None:
            raise ValueError(f"fingerprint package {package_id} is not imported")
        if (
            package["generator_version"] != GENERATOR_VERSION
            or package["fingerprint_schema_version"] != FINGERPRINT_SCHEMA_VERSION
            or package["normalization_version"] != NORMALIZATION_VERSION
            or package["algorithm_metadata_json"] != serialized_algorithm_metadata()
        ):
            raise ValueError(
                "stored fingerprint package is incompatible with the current checker"
            )
        customer_case = connection.execute(
            "SELECT * FROM customer_cases WHERE package_id = ?", (package_id,)
        ).fetchone()
        if customer_case is None:
            raise ValueError("fingerprint package is not attached to a customer case")
        if not bool(customer_case["active"]):
            raise ValueError(f"customer case {customer_case['case_id']} is inactive")
        coverage_complete, coverage_details = _index_coverage(connection)
        image_references = connection.execute(
            "SELECT * FROM package_image_references WHERE package_id = ? ORDER BY id",
            (package_id,),
        ).fetchall()
        video_references = connection.execute(
            "SELECT * FROM package_video_references WHERE package_id = ? ORDER BY id",
            (package_id,),
        ).fetchall()
        image_scope = _normalized_scope(archive_image_ids)
        video_scope = _normalized_scope(archive_video_ids)
        image_filter, image_parameters = _scope_sql("id", image_scope)
        video_filter, video_parameters = _scope_sql("id", video_scope)
        frame_filter, frame_parameters = _scope_sql("v.id", video_scope)
        archive_images = connection.execute(
            f"""
            SELECT * FROM media_objects
            WHERE LOWER(status) = 'indexed'
              AND fingerprint_upgrade_status = 'complete'
              AND phash IS NOT NULL
              {image_filter}
            ORDER BY id
            """,
            image_parameters,
        ).fetchall()
        archive_videos = connection.execute(
            f"""
            SELECT * FROM archive_videos
            WHERE LOWER(status) = 'indexed'
              AND fingerprint_upgrade_status = 'complete'
              {video_filter}
            ORDER BY id
            """,
            video_parameters,
        ).fetchall()
        archive_frames = connection.execute(
            f"""
            SELECT f.*, v.object_key, v.channel_name, v.message_id,
                   v.embedding_model_sha256
            FROM archive_video_frames f
            JOIN archive_videos v ON v.id = f.archive_video_id
            WHERE LOWER(v.status) = 'indexed'
              AND v.fingerprint_upgrade_status = 'complete'
              {frame_filter}
            ORDER BY v.id, f.frame_index
            """,
            frame_parameters,
        ).fetchall()
        _refresh_archive_bands(connection, archive_images, archive_frames)
        connection.commit()
        run_id = int(
            connection.execute(
                """
                INSERT INTO fingerprint_match_runs (
                    package_id, customer_case_id, started_at, thresholds_json,
                    archive_images_searched, archive_video_frames_searched,
                    index_coverage_complete, index_coverage_details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    package_id, customer_case["id"],
                    datetime.now(timezone.utc).isoformat(),
                    json.dumps(asdict(active), sort_keys=True, separators=(",", ":")),
                    len(archive_images), len(archive_frames),
                    int(coverage_complete),
                    json.dumps(coverage_details, sort_keys=True, separators=(",", ":")),
                ),
            ).lastrowid
        )
        connection.commit()

        image_by_id = {int(row["id"]): row for row in archive_images}
        video_by_id = {int(row["id"]): row for row in archive_videos}
        frames = [_frame_from_row(row) for row in archive_frames]
        frame_by_id = {frame.id: frame for frame in frames}
        frames_by_video: dict[int, list[FrameDatum]] = defaultdict(list)
        for frame in frames:
            frames_by_video[frame.video_id].append(frame)
        image_trees = _image_trees(archive_images)
        frame_trees = _frame_trees(frames)
        embedding_settings = json.loads(package["embedding_settings_json"])
        embedding_model_sha256 = embedding_settings.get("model_sha256")
        counters = {"results": 0, "exact": 0, "confident": 0, "review": 0, "no_match": 0}

        try:
            for reference in image_references:
                _check_stop(stop_event)
                stored_categories: list[str] = []
                candidates = _image_candidates(
                    connection, reference, image_trees, active
                )
                for media_id in _rank_image_candidates(
                    reference, candidates, image_by_id, active.candidate_limit
                ):
                    evidence = compare_image_fingerprints(
                        reference, image_by_id[media_id], active,
                        embedding_model_sha256=embedding_model_sha256,
                    )
                    if evidence.category is None:
                        continue
                    _store_image_result(
                        connection, run_id, reference, image_by_id[media_id], evidence
                    )
                    stored_categories.append(evidence.category)
                    _count_category(counters, evidence.category)

                video_results = _match_image_in_video(
                    connection, run_id, reference, active, frame_trees,
                    frame_by_id, video_by_id, embedding_model_sha256,
                )
                stored_categories.extend(video_results)
                for category in video_results:
                    _count_category(counters, category)
                if not any(category != REVIEW_CANDIDATE for category in stored_categories):
                    _store_image_diagnostic(
                        connection, run_id, reference, image_trees, frame_trees,
                        archive_images, archive_frames,
                    )
                    counters["no_match"] += 1
                connection.commit()

            exact_video_by_sha: dict[str, list[sqlite3.Row]] = defaultdict(list)
            for video in archive_videos:
                if video["sha256"]:
                    exact_video_by_sha[str(video["sha256"])].append(video)
            for reference in video_references:
                _check_stop(stop_event)
                found_confident = False
                for archive in exact_video_by_sha.get(str(reference["sha256"]), []):
                    _store_video_exact(connection, run_id, reference, archive)
                    _count_category(counters, EXACT_VIDEO_MATCH)
                    found_confident = True
                candidate_video_ids = _video_candidates(
                    connection, int(reference["id"]), frame_trees, frame_by_id,
                    active,
                )
                for video_id in candidate_video_ids:
                    archive = video_by_id.get(video_id)
                    if archive is None or archive["sha256"] == reference["sha256"]:
                        continue
                    reference_frames = _package_frames(connection, int(reference["id"]))
                    sequence = _ordered_sequence(
                        reference_frames, tuple(frames_by_video[video_id]), active
                    )
                    if sequence is None:
                        continue
                    category, evidence_rows, score = sequence
                    _store_video_sequence(
                        connection, run_id, reference, archive, category,
                        evidence_rows, score,
                    )
                    _count_category(counters, category)
                    found_confident = True
                if not found_confident:
                    _store_video_diagnostic(
                        connection, run_id, reference, frame_trees, archive_frames
                    )
                    counters["no_match"] += 1
                connection.commit()
        except _Stopped:
            interrupted = True

        connection.execute(
            "UPDATE fingerprint_match_runs SET finished_at = ?, interrupted = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), int(interrupted), run_id),
        )
        connection.commit()
        return PackageMatchSummary(
            run_id=run_id,
            image_references=len(image_references),
            video_references=len(video_references),
            archive_images=len(archive_images),
            archive_videos=len(archive_videos),
            archive_video_frames=len(archive_frames),
            results=counters["results"],
            exact_matches=counters["exact"],
            confident_matches=counters["confident"],
            review_candidates=counters["review"],
            no_confident_matches=counters["no_match"],
            interrupted=interrupted,
        )


class _Stopped(Exception):
    pass


def _check_stop(stop_event: Event | None) -> None:
    if stop_event is not None and stop_event.is_set():
        raise _Stopped


def _normalized_scope(values: Iterable[int] | None) -> tuple[int, ...] | None:
    if values is None:
        return None
    return tuple(sorted({int(value) for value in values}))


def _scope_sql(
    column: str, values: tuple[int, ...] | None
) -> tuple[str, tuple[int, ...]]:
    if values is None:
        return "", ()
    if not values:
        return "AND 0", ()
    placeholders = ",".join("?" for _ in values)
    return f"AND {column} IN ({placeholders})", values


def _image_trees(rows: Iterable[sqlite3.Row]) -> dict[str, HammingBKTree]:
    trees = {name: HammingBKTree() for name in ("phash", "dhash", "whash", "ahash", "crop")}
    for row in rows:
        entity_id = int(row["id"])
        for name in ("phash", "dhash", "whash", "ahash"):
            trees[name].add(row[name], entity_id)
        for value in _hash_array(row["crop_resistant_phash_json"]):
            trees["crop"].add(value, entity_id)
    return trees


def _frame_trees(frames: Iterable[FrameDatum]) -> dict[str, HammingBKTree]:
    trees = {name: HammingBKTree() for name in ("phash", "dhash", "whash")}
    for frame in frames:
        trees["phash"].add(frame.phash, frame.id)
        trees["dhash"].add(frame.dhash, frame.id)
        trees["whash"].add(frame.whash, frame.id)
    return trees


def _refresh_archive_bands(
    connection: sqlite3.Connection,
    images: Iterable[sqlite3.Row],
    frames: Iterable[sqlite3.Row],
) -> None:
    for row in images:
        replace_hash_bands(
            connection, "archive_image", int(row["id"]),
            {
                "phash": row["phash"], "dhash": row["dhash"],
                "whash": row["whash"], "ahash": row["ahash"],
                "crop": _hash_array(row["crop_resistant_phash_json"]),
            },
        )
    for row in frames:
        replace_hash_bands(
            connection, "archive_video_frame", int(row["id"]),
            {"phash": row["phash"], "dhash": row["dhash"], "whash": row["whash"]},
        )


def _image_candidates(
    connection: sqlite3.Connection,
    reference: sqlite3.Row,
    trees: dict[str, HammingBKTree],
    thresholds: PackageMatchThresholds,
) -> set[int]:
    candidates: set[int] = set()
    radii = {
        "phash": thresholds.hash_candidate_max,
        "dhash": thresholds.dhash_support_max,
        "whash": thresholds.whash_support_max,
        "ahash": thresholds.ahash_support_max,
    }
    for name, radius in radii.items():
        value = reference[name]
        candidates.update(trees[name].query(value, radius))
        candidates.update(
            query_hash_band_candidates(connection, "archive_image", name, (value,))
        )
    crop = _hash_array(reference["crop_resistant_phash_json"])
    for value in crop:
        candidates.update(trees["crop"].query(value, 12))
    candidates.update(
        query_hash_band_candidates(connection, "archive_image", "crop", crop)
    )
    if reference["sha256"]:
        candidates.update(
            int(row[0])
            for row in connection.execute(
                """
                SELECT id FROM media_objects
                WHERE LOWER(status) = 'indexed'
                  AND fingerprint_upgrade_status = 'complete'
                  AND sha256 = ?
                """,
                (reference["sha256"],),
            )
        )
    return candidates


def _rank_image_candidates(
    reference: sqlite3.Row,
    candidate_ids: set[int],
    archive: dict[int, sqlite3.Row],
    limit: int,
) -> list[int]:
    scoped_candidates = candidate_ids & archive.keys()
    def key(entity_id: int) -> tuple[int, int, int, int]:
        row = archive[entity_id]
        distances = [
            hamming_distance(reference[name], row[name])
            for name in ("phash", "dhash", "whash", "ahash")
        ]
        normalized = [distance if distance is not None else 65 for distance in distances]
        return (min(normalized), sum(normalized), normalized[0], entity_id)
    exact = [
        entity_id for entity_id in scoped_candidates
        if reference["sha256"] and archive[entity_id]["sha256"] == reference["sha256"]
    ]
    remaining = sorted(scoped_candidates - set(exact), key=key)
    return exact + remaining[: max(0, limit - len(exact))]


def _match_image_in_video(
    connection: sqlite3.Connection,
    run_id: int,
    reference: sqlite3.Row,
    thresholds: PackageMatchThresholds,
    trees: dict[str, HammingBKTree],
    frames: dict[int, FrameDatum],
    videos: dict[int, sqlite3.Row],
    embedding_model_sha256: str | None,
) -> list[str]:
    candidate_ids = set()
    for name, radius in (
        ("phash", thresholds.hash_candidate_max),
        ("dhash", thresholds.dhash_support_max),
        ("whash", thresholds.whash_support_max),
    ):
        candidate_ids.update(trees[name].query(reference[name], radius))
        candidate_ids.update(
            query_hash_band_candidates(
                connection, "archive_video_frame", name, (reference[name],)
            )
        )
    ranked: list[tuple[float, int, int, int, int | None, float | None]] = []
    reference_embedding = _embedding(reference["visual_embedding_json"])
    for frame_id in candidate_ids:
        frame = frames.get(frame_id)
        if frame is None:
            continue
        video = videos.get(frame.video_id)
        if video is None:
            continue
        pd = hamming_distance(reference["phash"], frame.phash)
        dd = hamming_distance(reference["dhash"], frame.dhash)
        wd = hamming_distance(reference["whash"], frame.whash)
        support = sum(
            distance is not None and distance <= maximum
            for distance, maximum in (
                (dd, thresholds.dhash_support_max),
                (wd, thresholds.whash_support_max),
            )
        )
        embedding_score = None
        if (
            embedding_model_sha256
            and video["embedding_model_sha256"] == embedding_model_sha256
        ):
            embedding_score = cosine_similarity(reference_embedding, frame.embedding)
        similarities = [1.0 - value / 64.0 for value in (pd, dd, wd) if value is not None]
        score = sum(similarities) / len(similarities) if similarities else 0.0
        if embedding_score is not None:
            score = 0.85 * score + 0.15 * max(0.0, embedding_score)
        confident = (
            (pd is not None and pd <= thresholds.video_frame_phash_max)
            or support >= 2
            or (
                embedding_score is not None
                and embedding_score >= thresholds.embedding_strong_min
            )
        ) and score >= thresholds.score_strong_min
        if confident:
            ranked.append((score, frame_id, pd or 0, dd or 0, wd, embedding_score))
    best_by_video: dict[int, tuple[float, int, int, int, int | None, float | None]] = {}
    for item in ranked:
        frame = frames[item[1]]
        current = best_by_video.get(frame.video_id)
        if current is None or (-item[0], item[2], frame.timestamp) < (
            -current[0], current[2], frames[current[1]].timestamp
        ):
            best_by_video[frame.video_id] = item
    categories: list[str] = []
    for video_id, item in best_by_video.items():
        score, frame_id, pd, dd, wd, embedding_score = item
        frame = frames[frame_id]
        video = videos[video_id]
        summary = (
            f"image found in sampled video frame at {frame.timestamp:.9f}s; "
            f"phash_distance={pd}; dhash_distance={dd}; "
            f"whash_distance={wd if wd is not None else 'unavailable'}; "
            f"embedding_similarity={_display(embedding_score)}; final_score={score:.6f}"
        )
        _insert_result(
            connection, run_id, "image", reference, IMAGE_FOUND_IN_VIDEO,
            "video", video, frame.timestamp, None, None, False, pd, dd, wd,
            None, None, None, embedding_score, score, None, None, None, summary,
        )
        categories.append(IMAGE_FOUND_IN_VIDEO)
    return categories


def _video_candidates(
    connection: sqlite3.Connection,
    package_video_id: int,
    trees: dict[str, HammingBKTree],
    frames_by_id: dict[int, FrameDatum],
    thresholds: PackageMatchThresholds,
) -> set[int]:
    hit_reference_indexes: dict[int, set[int]] = defaultdict(set)
    for ref_index, frame in enumerate(_package_frames(connection, package_video_id)):
        candidate_frame_ids: set[int] = set()
        for name, radius in (
            ("phash", thresholds.video_frame_phash_max),
            ("dhash", thresholds.dhash_support_max),
            ("whash", thresholds.whash_support_max),
        ):
            value = getattr(frame, name)
            candidate_frame_ids.update(trees[name].query(value, radius))
        for frame_id in candidate_frame_ids:
            archive = frames_by_id.get(frame_id)
            if archive is not None:
                hit_reference_indexes[archive.video_id].add(ref_index)
    return {
        video_id for video_id, indexes in hit_reference_indexes.items()
        if len(indexes) >= 2
    }


def _ordered_sequence(
    reference: tuple[FrameDatum, ...],
    archive: tuple[FrameDatum, ...],
    thresholds: PackageMatchThresholds,
) -> tuple[str, list[dict[str, Any]], float] | None:
    pairs: list[tuple[int, int, int, int, int | None]] = []
    for ref_index, ref in enumerate(reference):
        row_pairs: list[tuple[int, int, int, int, int | None]] = []
        for archive_index, candidate in enumerate(archive):
            pd = hamming_distance(ref.phash, candidate.phash)
            dd = hamming_distance(ref.dhash, candidate.dhash)
            wd = hamming_distance(ref.whash, candidate.whash)
            if pd is None or dd is None:
                continue
            supporting = (
                dd <= thresholds.dhash_support_max
                and wd is not None
                and wd <= thresholds.whash_support_max
            )
            if pd <= thresholds.video_frame_phash_max or supporting:
                row_pairs.append((ref_index, archive_index, pd, dd, wd))
        row_pairs.sort(key=lambda item: (item[2], item[3], item[1]))
        pairs.extend(row_pairs[:20])
    pairs.sort(key=lambda item: (item[0], item[1]))
    if not pairs:
        return None
    lengths = [1] * len(pairs)
    costs = [pairs[index][2] + pairs[index][3] for index in range(len(pairs))]
    previous = [-1] * len(pairs)
    for index, current in enumerate(pairs):
        for prior_index in range(index):
            prior = pairs[prior_index]
            if prior[0] >= current[0] or prior[1] >= current[1]:
                continue
            candidate_length = lengths[prior_index] + 1
            candidate_cost = costs[prior_index] + current[2] + current[3]
            if candidate_length > lengths[index] or (
                candidate_length == lengths[index] and candidate_cost < costs[index]
            ):
                lengths[index] = candidate_length
                costs[index] = candidate_cost
                previous[index] = prior_index
    end = max(range(len(pairs)), key=lambda index: (lengths[index], -costs[index]))
    chain: list[tuple[int, int, int, int, int | None]] = []
    while end >= 0:
        chain.append(pairs[end])
        end = previous[end]
    chain.reverse()
    matched = len(chain)
    ratio = matched / len(reference) if reference else 0.0
    required = min(thresholds.video_min_ordered_frames, len(reference))
    if matched < 2 or (matched < required and ratio < thresholds.video_min_match_ratio):
        return None
    evidence = [
        {
            "reference_frame_index": ref_index,
            "archive_frame_index": archive_index,
            "reference_timestamp": reference[ref_index].timestamp,
            "archive_timestamp": archive[archive_index].timestamp,
            "phash_distance": pd,
            "dhash_distance": dd,
            "whash_distance": wd,
        }
        for ref_index, archive_index, pd, dd, wd in chain
    ]
    mean_similarity = sum(
        1.0
        - (
            item["phash_distance"]
            + item["dhash_distance"]
            + (
                item["whash_distance"]
                if item["whash_distance"] is not None else 64
            )
        )
        / 3
        / 64
        for item in evidence
    ) / matched
    score = round(0.65 * mean_similarity + 0.35 * ratio, 6)
    category = VIDEO_CLIP_MATCH
    return category, evidence, score


def _package_frames(
    connection: sqlite3.Connection, package_video_id: int
) -> tuple[FrameDatum, ...]:
    rows = connection.execute(
        "SELECT * FROM package_video_frames WHERE package_video_id = ? ORDER BY frame_index",
        (package_video_id,),
    ).fetchall()
    return tuple(
        FrameDatum(
            id=int(row["id"]), video_id=package_video_id,
            frame_index=int(row["frame_index"]), timestamp=float(row["timestamp"]),
            phash=str(row["phash"]), dhash=str(row["dhash"]), whash=str(row["whash"]),
            embedding=_embedding(row["visual_embedding_json"]),
        )
        for row in rows
    )


def _frame_from_row(row: sqlite3.Row) -> FrameDatum:
    return FrameDatum(
        id=int(row["id"]), video_id=int(row["archive_video_id"]),
        frame_index=int(row["frame_index"]), timestamp=float(row["timestamp"]),
        phash=str(row["phash"]), dhash=str(row["dhash"]),
        whash=None if row["whash"] is None else str(row["whash"]),
        embedding=_embedding(row["visual_embedding_json"]),
    )


def _store_image_result(
    connection: sqlite3.Connection, run_id: int, reference: sqlite3.Row,
    archive: sqlite3.Row, evidence: ImageEvidence,
) -> None:
    _insert_result(
        connection, run_id, "image", reference, str(evidence.category), "image",
        archive, None, None, None, evidence.sha256_exact,
        evidence.phash_distance, evidence.dhash_distance, evidence.whash_distance,
        evidence.ahash_distance, evidence.aspect_ratio_difference,
        evidence.crop_match, evidence.embedding_similarity, evidence.final_score,
        None, None, None, evidence.summary,
    )


def _store_video_exact(
    connection: sqlite3.Connection, run_id: int, reference: sqlite3.Row,
    archive: sqlite3.Row,
) -> None:
    _insert_result(
        connection, run_id, "video", reference, EXACT_VIDEO_MATCH, "video",
        archive, None, 0.0, archive["duration"], True, None, None, None, None,
        None, None, None, 1.0, None, None, None,
        "sha256_exact=yes; exact original video file bytes",
    )


def _store_video_sequence(
    connection: sqlite3.Connection, run_id: int, reference: sqlite3.Row,
    archive: sqlite3.Row, category: str, evidence: list[dict[str, Any]],
    score: float,
) -> None:
    first, last = evidence[0], evidence[-1]
    phash = min(item["phash_distance"] for item in evidence)
    dhash = min(item["dhash_distance"] for item in evidence)
    whash_values = [item["whash_distance"] for item in evidence if item["whash_distance"] is not None]
    summary = (
        f"ordered_frames={len(evidence)}/{connection.execute('SELECT COUNT(*) FROM package_video_frames WHERE package_video_id = ?', (reference['id'],)).fetchone()[0]}; "
        f"archive_interval={first['archive_timestamp']:.9f}-{last['archive_timestamp']:.9f}s; "
        f"per-frame bitwise distances stored; final_score={score:.6f}"
    )
    _insert_result(
        connection, run_id, "video", reference, category, "video", archive,
        None, first["archive_timestamp"], last["archive_timestamp"], False,
        phash, dhash, min(whash_values) if whash_values else None, None, None,
        None, None, score, len(evidence),
        int(connection.execute(
            "SELECT COUNT(*) FROM package_video_frames WHERE package_video_id = ?",
            (reference["id"],),
        ).fetchone()[0]),
        json.dumps(evidence, separators=(",", ":")), summary,
    )


def _insert_result(
    connection: sqlite3.Connection, run_id: int, reference_kind: str,
    reference: sqlite3.Row, category: str, archive_type: str | None,
    archive: sqlite3.Row | None, video_timestamp: float | None,
    start_timestamp: float | None, end_timestamp: float | None,
    sha_exact: bool | None, pd: int | None, dd: int | None, wd: int | None,
    ad: int | None, aspect: float | None, crop: float | None,
    embedding_score: float | None, score: float,
    matched_frames: int | None, total_frames: int | None,
    per_frame: str | None, summary: str,
) -> None:
    connection.execute(
        """
        INSERT INTO fingerprint_match_results (
            run_id, reference_kind, reference_id, reference_label,
            reference_filename,
            match_category, archive_media_type, archive_id, channel, object_key,
            message_id, video_timestamp, video_start_timestamp,
            video_end_timestamp, sha256_exact, phash_distance, dhash_distance,
            whash_distance, ahash_distance, aspect_ratio_difference, crop_match,
            embedding_similarity, final_score, matched_reference_frames,
            total_reference_frames, per_frame_evidence_json, evidence_summary,
            created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id, reference_kind, reference["reference_id"],
            reference["reference_label"], reference["filename"],
            category, archive_type,
            None if archive is None else archive["id"],
            None if archive is None else archive["channel_name"],
            None if archive is None else archive["object_key"],
            None if archive is None else archive["message_id"],
            video_timestamp, start_timestamp, end_timestamp,
            None if sha_exact is None else int(sha_exact), pd, dd, wd, ad, aspect,
            crop, embedding_score, score, matched_frames, total_frames, per_frame,
            summary, datetime.now(timezone.utc).isoformat(),
        ),
    )


def _store_image_diagnostic(
    connection: sqlite3.Connection, run_id: int, reference: sqlite3.Row,
    image_trees: dict[str, HammingBKTree], frame_trees: dict[str, HammingBKTree],
    archive_images: list[sqlite3.Row], archive_frames: list[sqlite3.Row],
) -> None:
    image_pd, image_pids = image_trees["phash"].nearest(reference["phash"])
    frame_pd, frame_pids = frame_trees["phash"].nearest(reference["phash"])
    image_dd, image_dids = image_trees["dhash"].nearest(reference["dhash"])
    frame_dd, frame_dids = frame_trees["dhash"].nearest(reference["dhash"])
    closest_pd = _minimum_optional(image_pd, frame_pd)
    closest_dd = _minimum_optional(image_dd, frame_dd)
    images_by_id = {int(row["id"]): row for row in archive_images}
    frames_by_id = {int(row["id"]): row for row in archive_frames}
    closest_p_candidate = _closest_candidate_label(
        image_pd, image_pids, frame_pd, frame_pids, images_by_id, frames_by_id
    )
    closest_d_candidate = _closest_candidate_label(
        image_dd, image_dids, frame_dd, frame_dids, images_by_id, frames_by_id
    )
    crop_available = bool(
        _hash_array(reference["crop_resistant_phash_json"])
        and any(_hash_array(row["crop_resistant_phash_json"]) for row in archive_images)
    )
    embedding_available = bool(
        reference["visual_embedding_json"]
        and any(row["visual_embedding_json"] for row in archive_images)
    )
    _insert_diagnostic(
        connection, run_id, "image", reference, closest_pd, closest_dd,
        closest_p_candidate, closest_d_candidate,
        any(row["phash"] for row in archive_images),
        any(row["dhash"] for row in archive_images),
        any(row["whash"] for row in archive_images),
        any(row["ahash"] for row in archive_images),
        len(archive_frames), crop_available, embedding_available,
        "NO_CONFIDENT_MATCH: closest available candidates did not satisfy configured multi-signal thresholds",
    )


def _store_video_diagnostic(
    connection: sqlite3.Connection, run_id: int, reference: sqlite3.Row,
    frame_trees: dict[str, HammingBKTree], archive_frames: list[sqlite3.Row],
) -> None:
    first = connection.execute(
        "SELECT * FROM package_video_frames WHERE package_video_id = ? ORDER BY frame_index LIMIT 1",
        (reference["id"],),
    ).fetchone()
    pd, dd = None, None
    pids: set[int] = set()
    dids: set[int] = set()
    if first is not None:
        pd, pids = frame_trees["phash"].nearest(first["phash"])
        dd, dids = frame_trees["dhash"].nearest(first["dhash"])
    frames_by_id = {int(row["id"]): row for row in archive_frames}
    p_candidate = _frame_candidate_label(pids, frames_by_id)
    d_candidate = _frame_candidate_label(dids, frames_by_id)
    archive_frame_count = len(archive_frames)
    _insert_diagnostic(
        connection, run_id, "video", reference, pd, dd,
        p_candidate, d_candidate,
        archive_frame_count > 0, archive_frame_count > 0,
        frame_trees["whash"].root is not None, False, archive_frame_count,
        False, False,
        "NO_CONFIDENT_MATCH: no exact SHA-256 or sufficient chronological multi-frame sequence",
    )


def _insert_diagnostic(
    connection: sqlite3.Connection, run_id: int, kind: str,
    reference: sqlite3.Row, pd: int | None, dd: int | None,
    p_candidate: str | None, d_candidate: str | None,
    has_p: bool, has_d: bool, has_w: bool, has_a: bool,
    video_frames: int, crop: bool, embeddings: bool, reason: str,
) -> None:
    coverage = connection.execute(
        """
        SELECT index_coverage_complete, index_coverage_details_json
        FROM fingerprint_match_runs WHERE id = ?
        """,
        (run_id,),
    ).fetchone()
    coverage_complete = bool(coverage["index_coverage_complete"])
    stored_reason = (
        reason
        if coverage_complete
        else "INCOMPLETE_INDEX: no-match conclusion is provisional; " + reason
    )
    connection.execute(
        """
        INSERT OR IGNORE INTO fingerprint_no_match_diagnostics (
            run_id, reference_kind, reference_id, reference_label,
            reference_filename,
            closest_phash_distance, closest_dhash_distance,
            closest_phash_candidate, closest_dhash_candidate, archive_has_phash,
            archive_has_dhash, archive_has_whash, archive_has_ahash,
            video_frames_searched, crop_hashes_available, embeddings_available,
            index_coverage_complete, index_coverage_details_json, reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id, kind, reference["reference_id"], reference["reference_label"],
            reference["filename"], pd, dd, p_candidate, d_candidate,
            int(has_p), int(has_d), int(has_w), int(has_a), video_frames,
            int(crop), int(embeddings), int(coverage_complete),
            coverage["index_coverage_details_json"], stored_reason,
        ),
    )


def _frame_candidate_label(
    candidate_ids: set[int], frames_by_id: dict[int, sqlite3.Row]
) -> str | None:
    available = [frames_by_id[value] for value in sorted(candidate_ids) if value in frames_by_id]
    if not available:
        return None
    frame = available[0]
    return f"video:{frame['object_key']}@{float(frame['timestamp']):.9f}s"


def _closest_candidate_label(
    image_distance: int | None,
    image_ids: set[int],
    frame_distance: int | None,
    frame_ids: set[int],
    images_by_id: dict[int, sqlite3.Row],
    frames_by_id: dict[int, sqlite3.Row],
) -> str | None:
    candidates: list[tuple[int, int, str]] = []
    if image_distance is not None:
        for image_id in sorted(image_ids):
            if image_id in images_by_id:
                candidates.append(
                    (image_distance, 0, f"image:{images_by_id[image_id]['object_key']}")
                )
    if frame_distance is not None:
        label = _frame_candidate_label(frame_ids, frames_by_id)
        if label is not None:
            candidates.append((frame_distance, 1, label))
    return min(candidates)[2] if candidates else None


def _count_category(counters: dict[str, int], category: str) -> None:
    counters["results"] += 1
    if category in {EXACT_FILE_MATCH, EXACT_VIDEO_MATCH}:
        counters["exact"] += 1
        counters["confident"] += 1
    elif category == REVIEW_CANDIDATE:
        counters["review"] += 1
    else:
        counters["confident"] += 1


def _hash_array(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    try:
        values = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ()
    if not isinstance(values, (list, tuple)):
        return ()
    return tuple(value for value in values if isinstance(value, str) and len(value) == 16)


def _embedding(raw: Any) -> tuple[float, ...] | None:
    if raw is None:
        return None
    try:
        values = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(values, (list, tuple)):
            return None
        result = tuple(float(value) for value in values)
        return result if result and all(math.isfinite(value) for value in result) else None
    except (TypeError, ValueError):
        return None


def _float_optional(value: Any) -> float | None:
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _minimum_optional(*values: int | None) -> int | None:
    present = [value for value in values if value is not None]
    return min(present) if present else None


def _display(value: float | None) -> str:
    return "unavailable" if value is None else f"{value:.6f}"
