"""Batch indexing for user-supplied reference images."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

from app.database import (
    ReferenceImageRecord,
    get_reference_image,
    open_database,
    upsert_reference_image,
)
from app.hashing import analyze_image, calculate_sha256


SUPPORTED_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp"})


@dataclass(frozen=True, slots=True)
class IndexFailure:
    """One image that could not be read or decoded."""

    file_path: str
    error: str


@dataclass(frozen=True, slots=True)
class ReferenceIndexSummary:
    """Counters returned after a reference indexing batch."""

    found: int
    indexed: int
    skipped: int
    failures: tuple[IndexFailure, ...]
    interrupted: bool = False

    @property
    def failed(self) -> int:
        return len(self.failures)


def discover_reference_images(reference_dir: str | Path) -> list[Path]:
    """Find supported images recursively in deterministic path order."""
    root = Path(reference_dir)
    if not root.exists():
        return []
    return sorted(
        (
            path
            for path in root.rglob("*")
            if path.is_file() and path.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS
        ),
        key=lambda path: path.as_posix().casefold(),
    )


def index_reference_images(
    reference_dir: str | Path,
    database_path: str | Path,
    *,
    stop_event: Event | None = None,
) -> ReferenceIndexSummary:
    """Hash references with an immediate checkpoint after each successful file."""
    root = Path(reference_dir)
    root.mkdir(parents=True, exist_ok=True)
    candidates = discover_reference_images(root)
    indexed = 0
    skipped = 0
    failures: list[IndexFailure] = []
    interrupted = False

    with open_database(database_path) as connection:
        for path in candidates:
            if stop_event is not None and stop_event.is_set():
                interrupted = True
                break
            relative_path = path.relative_to(root).as_posix()

            try:
                sha256 = calculate_sha256(path)
            except Exception as exc:
                failures.append(
                    IndexFailure(file_path=relative_path, error=str(exc))
                )
                continue

            existing = get_reference_image(connection, relative_path)
            if existing is not None and existing["sha256"] == sha256:
                skipped += 1
                continue

            try:
                result = analyze_image(path, sha256=sha256)
            except Exception as exc:
                failures.append(
                    IndexFailure(file_path=relative_path, error=str(exc))
                )
                continue

            record = ReferenceImageRecord(
                file_path=relative_path,
                filename=path.name,
                file_size=result.file_size,
                width=result.width,
                height=result.height,
                image_format=result.image_format,
                sha256=result.sha256,
                phash=result.phash,
                dhash=result.dhash,
                indexed_at=datetime.now(timezone.utc).isoformat(),
            )
            upsert_reference_image(connection, record)
            connection.commit()
            indexed += 1

    return ReferenceIndexSummary(
        found=len(candidates),
        indexed=indexed,
        skipped=skipped,
        failures=tuple(failures),
        interrupted=interrupted,
    )
