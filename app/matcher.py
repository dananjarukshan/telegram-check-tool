"""Provider-independent exact and perceptual image comparison."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from threading import Event

import imagehash

from app.database import (
    MatchRecord,
    clear_matches,
    get_indexed_media_objects,
    get_reference_images,
    open_database,
    upsert_match,
)


class MatchType(str, Enum):
    """Reportable classifications ordered by conceptual strength."""

    EXACT = "EXACT"
    PERCEPTUAL_STRONG = "PERCEPTUAL_STRONG"
    PERCEPTUAL_REVIEW = "PERCEPTUAL_REVIEW"


@dataclass(frozen=True, slots=True)
class MatchThresholds:
    """Tunable pHash-distance boundaries, not confidence percentages."""

    phash_strong_max: int = 6
    phash_review_max: int = 10

    def __post_init__(self) -> None:
        if self.phash_strong_max < 0:
            raise ValueError("phash_strong_max must be zero or greater")
        if self.phash_review_max < self.phash_strong_max:
            raise ValueError(
                "phash_review_max must be greater than or equal to phash_strong_max"
            )


@dataclass(frozen=True, slots=True)
class HashValues:
    """The hashes needed to compare any two provider-independent images."""

    sha256: str
    phash: str
    dhash: str


@dataclass(frozen=True, slots=True)
class ComparisonResult:
    """Raw distances and the optional reportable classification."""

    match_type: MatchType | None
    sha256_exact: bool
    phash_distance: int
    dhash_distance: int

    @property
    def is_reportable(self) -> bool:
        return self.match_type is not None


@dataclass(frozen=True, slots=True)
class MatchRunSummary:
    """Counters from a complete reference-to-archive matching pass."""

    reference_count: int
    media_count: int
    comparisons: int
    exact_matches: int
    strong_candidates: int
    review_candidates: int
    interrupted: bool = False

    @property
    def stored_matches(self) -> int:
        return self.exact_matches + self.strong_candidates + self.review_candidates


@dataclass(frozen=True, slots=True)
class MatchProgress:
    """Live credential-free counters from a matching pass."""

    references_completed: int
    reference_count: int
    media_count: int
    comparisons: int
    exact_matches: int
    strong_candidates: int
    review_candidates: int
    elapsed_seconds: float

    @property
    def perceptual_matches(self) -> int:
        return self.strong_candidates + self.review_candidates


class _MatchInterrupted(Exception):
    """Internal control flow used to roll back an incomplete match rebuild."""


def hamming_distance(first_hash: str, second_hash: str) -> int:
    """Return the bitwise Hamming distance between equal-length hex hashes."""
    first = first_hash.strip()
    second = second_hash.strip()
    if not first or not second:
        raise ValueError("hash values must not be empty")
    if len(first) != len(second):
        raise ValueError("hash values must have the same length")

    try:
        return int(imagehash.hex_to_hash(first) - imagehash.hex_to_hash(second))
    except ValueError as exc:
        raise ValueError("hash values must be hexadecimal") from exc


def compare_hashes(
    reference: HashValues,
    media: HashValues,
    thresholds: MatchThresholds | None = None,
) -> ComparisonResult:
    """Compare hashes and classify by exact equality or raw pHash distance."""
    active_thresholds = thresholds or MatchThresholds()
    phash_distance = hamming_distance(reference.phash, media.phash)
    dhash_distance = hamming_distance(reference.dhash, media.dhash)
    sha256_exact = reference.sha256 == media.sha256

    if sha256_exact:
        match_type = MatchType.EXACT
    elif phash_distance <= active_thresholds.phash_strong_max:
        match_type = MatchType.PERCEPTUAL_STRONG
    elif phash_distance <= active_thresholds.phash_review_max:
        match_type = MatchType.PERCEPTUAL_REVIEW
    else:
        match_type = None

    return ComparisonResult(
        match_type=match_type,
        sha256_exact=sha256_exact,
        phash_distance=phash_distance,
        dhash_distance=dhash_distance,
    )


def match_database(
    database_path: str | Path,
    thresholds: MatchThresholds | None = None,
    *,
    stop_event: Event | None = None,
    progress_callback: Callable[[MatchProgress], None] | None = None,
    progress_interval: int = 10_000,
) -> MatchRunSummary:
    """Rebuild persisted matches using exact lookup then perceptual comparison."""
    if progress_interval < 1:
        raise ValueError("progress_interval must be at least 1")
    active_thresholds = thresholds or MatchThresholds()
    started = time.perf_counter()
    comparisons = 0
    exact_matches = 0
    strong_candidates = 0
    review_candidates = 0
    interrupted = False
    created_at = datetime.now(timezone.utc).isoformat()
    references = []
    media_objects = []
    references_completed = 0

    def emit_progress(*, force: bool = False) -> None:
        if progress_callback is None:
            return
        if not force and comparisons % progress_interval != 0:
            return
        try:
            progress_callback(
                MatchProgress(
                    references_completed=references_completed,
                    reference_count=len(references),
                    media_count=len(media_objects),
                    comparisons=comparisons,
                    exact_matches=exact_matches,
                    strong_candidates=strong_candidates,
                    review_candidates=review_candidates,
                    elapsed_seconds=time.perf_counter() - started,
                )
            )
        except Exception:
            # Observability must never change matching or transaction behavior.
            return

    def check_for_shutdown() -> None:
        if stop_event is not None and stop_event.is_set():
            raise _MatchInterrupted

    try:
        with open_database(database_path) as connection:
            references = get_reference_images(connection)
            media_objects = get_indexed_media_objects(connection)
            check_for_shutdown()
            clear_matches(connection)

            media_by_sha256: dict[str, list] = {}
            for media in media_objects:
                media_by_sha256.setdefault(str(media["sha256"]), []).append(media)

            for reference in references:
                check_for_shutdown()
                reference_hashes = HashValues(
                    sha256=reference["sha256"],
                    phash=reference["phash"],
                    dhash=reference["dhash"],
                )

                exact_media_ids: set[int] = set()
                for media in media_by_sha256.get(reference_hashes.sha256, []):
                    check_for_shutdown()
                    comparisons += 1
                    result = compare_hashes(
                        reference_hashes,
                        HashValues(
                            sha256=media["sha256"],
                            phash=media["phash"],
                            dhash=media["dhash"],
                        ),
                        active_thresholds,
                    )
                    upsert_match(
                        connection,
                        MatchRecord(
                            reference_id=reference["id"],
                            media_id=media["id"],
                            match_type=result.match_type.value,
                            sha256_exact=result.sha256_exact,
                            phash_distance=result.phash_distance,
                            dhash_distance=result.dhash_distance,
                            created_at=created_at,
                        ),
                    )
                    exact_media_ids.add(int(media["id"]))
                    exact_matches += 1
                    emit_progress()

                for media in media_objects:
                    check_for_shutdown()
                    if int(media["id"]) in exact_media_ids:
                        continue

                    comparisons += 1
                    result = compare_hashes(
                        reference_hashes,
                        HashValues(
                            sha256=media["sha256"],
                            phash=media["phash"],
                            dhash=media["dhash"],
                        ),
                        active_thresholds,
                    )
                    if result.match_type is None:
                        emit_progress()
                        continue

                    if result.match_type is MatchType.PERCEPTUAL_STRONG:
                        strong_candidates += 1
                    elif result.match_type is MatchType.PERCEPTUAL_REVIEW:
                        review_candidates += 1
                    else:
                        # Exact objects are handled by the indexed SHA-256 lookup.
                        raise RuntimeError(
                            "unexpected exact result during perceptual pass"
                        )

                    upsert_match(
                        connection,
                        MatchRecord(
                            reference_id=reference["id"],
                            media_id=media["id"],
                            match_type=result.match_type.value,
                            sha256_exact=result.sha256_exact,
                            phash_distance=result.phash_distance,
                            dhash_distance=result.dhash_distance,
                            created_at=created_at,
                        ),
                    )
                    emit_progress()
                references_completed += 1
    except _MatchInterrupted:
        interrupted = True

    emit_progress(force=True)

    return MatchRunSummary(
        reference_count=len(references),
        media_count=len(media_objects),
        comparisons=comparisons,
        exact_matches=exact_matches,
        strong_candidates=strong_candidates,
        review_candidates=review_candidates,
        interrupted=interrupted,
    )
