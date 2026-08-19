"""SQLite persistence for the local media hash index."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


REFERENCE_IMAGES_SCHEMA = """
CREATE TABLE IF NOT EXISTS reference_images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    file_size INTEGER NOT NULL CHECK (file_size >= 0),
    width INTEGER NOT NULL CHECK (width > 0),
    height INTEGER NOT NULL CHECK (height > 0),
    image_format TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    phash TEXT NOT NULL,
    dhash TEXT NOT NULL,
    indexed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reference_images_sha256
    ON reference_images (sha256);
CREATE INDEX IF NOT EXISTS idx_reference_images_phash
    ON reference_images (phash);
CREATE INDEX IF NOT EXISTS idx_reference_images_dhash
    ON reference_images (dhash);
"""

MEDIA_MATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS media_objects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_key TEXT NOT NULL UNIQUE,
    channel_name TEXT,
    message_id INTEGER,
    file_size INTEGER CHECK (file_size IS NULL OR file_size >= 0),
    etag TEXT,
    last_modified TEXT,
    width INTEGER CHECK (width IS NULL OR width > 0),
    height INTEGER CHECK (height IS NULL OR height > 0),
    image_format TEXT,
    sha256 TEXT,
    phash TEXT,
    dhash TEXT,
    status TEXT NOT NULL,
    indexed_at TEXT,
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_media_objects_status
    ON media_objects (status);
CREATE INDEX IF NOT EXISTS idx_media_objects_sha256
    ON media_objects (sha256);
CREATE INDEX IF NOT EXISTS idx_media_objects_phash
    ON media_objects (phash);

CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reference_id INTEGER NOT NULL,
    media_id INTEGER NOT NULL,
    match_type TEXT NOT NULL CHECK (
        match_type IN ('EXACT', 'PERCEPTUAL_STRONG', 'PERCEPTUAL_REVIEW')
    ),
    sha256_exact INTEGER NOT NULL CHECK (sha256_exact IN (0, 1)),
    phash_distance INTEGER NOT NULL CHECK (phash_distance >= 0),
    dhash_distance INTEGER NOT NULL CHECK (dhash_distance >= 0),
    created_at TEXT NOT NULL,
    FOREIGN KEY (reference_id) REFERENCES reference_images (id) ON DELETE CASCADE,
    FOREIGN KEY (media_id) REFERENCES media_objects (id) ON DELETE CASCADE,
    UNIQUE (reference_id, media_id)
);

CREATE INDEX IF NOT EXISTS idx_matches_reference_id
    ON matches (reference_id);
CREATE INDEX IF NOT EXISTS idx_matches_media_id
    ON matches (media_id);
CREATE INDEX IF NOT EXISTS idx_matches_match_type
    ON matches (match_type);

CREATE TABLE IF NOT EXISTS index_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    dry_run INTEGER NOT NULL CHECK (dry_run IN (0, 1)),
    interrupted INTEGER NOT NULL DEFAULT 0 CHECK (interrupted IN (0, 1)),
    total_seen INTEGER NOT NULL DEFAULT 0,
    indexed INTEGER NOT NULL DEFAULT 0,
    skipped_unchanged INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    bytes_processed INTEGER NOT NULL DEFAULT 0,
    elapsed_seconds REAL NOT NULL DEFAULT 0
);
"""


@dataclass(frozen=True, slots=True)
class ReferenceImageRecord:
    """Values stored for one reference image."""

    file_path: str
    filename: str
    file_size: int
    width: int
    height: int
    image_format: str
    sha256: str
    phash: str
    dhash: str
    indexed_at: str


@dataclass(frozen=True, slots=True)
class ReferenceStats:
    """Aggregate statistics for indexed reference images."""

    total_images: int
    total_bytes: int
    formats: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class MediaObjectRecord:
    """Provider-independent metadata and hashes for one archived image."""

    object_key: str
    channel_name: str | None = None
    message_id: int | None = None
    file_size: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    width: int | None = None
    height: int | None = None
    image_format: str | None = None
    sha256: str | None = None
    phash: str | None = None
    dhash: str | None = None
    status: str = "PENDING"
    indexed_at: str | None = None
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class MatchRecord:
    """A reportable comparison between one reference and one archive image."""

    reference_id: int
    media_id: int
    match_type: str
    sha256_exact: bool
    phash_distance: int
    dhash_distance: int
    created_at: str


@contextmanager
def open_database(database_path: str | Path) -> Iterator[sqlite3.Connection]:
    """Open, initialize, commit, and reliably close the local index."""
    path = Path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=30.0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.executescript(REFERENCE_IMAGES_SCHEMA)
        connection.executescript(MEDIA_MATCH_SCHEMA)
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def get_reference_image(
    connection: sqlite3.Connection, file_path: str
) -> sqlite3.Row | None:
    """Return the row associated with a relative reference path, if any."""
    return connection.execute(
        "SELECT * FROM reference_images WHERE file_path = ?", (file_path,)
    ).fetchone()


def upsert_reference_image(
    connection: sqlite3.Connection, record: ReferenceImageRecord
) -> None:
    """Insert a new reference or replace hash data for the same path."""
    connection.execute(
        """
        INSERT INTO reference_images (
            file_path,
            filename,
            file_size,
            width,
            height,
            image_format,
            sha256,
            phash,
            dhash,
            indexed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(file_path) DO UPDATE SET
            filename = excluded.filename,
            file_size = excluded.file_size,
            width = excluded.width,
            height = excluded.height,
            image_format = excluded.image_format,
            sha256 = excluded.sha256,
            phash = excluded.phash,
            dhash = excluded.dhash,
            indexed_at = excluded.indexed_at
        """,
        (
            record.file_path,
            record.filename,
            record.file_size,
            record.width,
            record.height,
            record.image_format,
            record.sha256,
            record.phash,
            record.dhash,
            record.indexed_at,
        ),
    )


def get_reference_stats(connection: sqlite3.Connection) -> ReferenceStats:
    """Read aggregate counts without loading individual hash values."""
    totals = connection.execute(
        """
        SELECT COUNT(*) AS total_images,
               COALESCE(SUM(file_size), 0) AS total_bytes
        FROM reference_images
        """
    ).fetchone()
    format_rows = connection.execute(
        """
        SELECT image_format, COUNT(*) AS image_count
        FROM reference_images
        GROUP BY image_format
        ORDER BY image_format
        """
    ).fetchall()

    return ReferenceStats(
        total_images=int(totals["total_images"]),
        total_bytes=int(totals["total_bytes"]),
        formats=tuple(
            (str(row["image_format"]), int(row["image_count"]))
            for row in format_rows
        ),
    )


def upsert_media_object(
    connection: sqlite3.Connection, record: MediaObjectRecord
) -> None:
    """Insert or update provider-independent archive metadata by object key."""
    connection.execute(
        """
        DELETE FROM matches
        WHERE media_id = (
            SELECT id FROM media_objects WHERE object_key = ?
        )
        """,
        (record.object_key,),
    )
    connection.execute(
        """
        INSERT INTO media_objects (
            object_key,
            channel_name,
            message_id,
            file_size,
            etag,
            last_modified,
            width,
            height,
            image_format,
            sha256,
            phash,
            dhash,
            status,
            indexed_at,
            error_message
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(object_key) DO UPDATE SET
            channel_name = excluded.channel_name,
            message_id = excluded.message_id,
            file_size = excluded.file_size,
            etag = excluded.etag,
            last_modified = excluded.last_modified,
            width = excluded.width,
            height = excluded.height,
            image_format = excluded.image_format,
            sha256 = excluded.sha256,
            phash = excluded.phash,
            dhash = excluded.dhash,
            status = excluded.status,
            indexed_at = excluded.indexed_at,
            error_message = excluded.error_message
        """,
        (
            record.object_key,
            record.channel_name,
            record.message_id,
            record.file_size,
            record.etag,
            record.last_modified,
            record.width,
            record.height,
            record.image_format,
            record.sha256,
            record.phash,
            record.dhash,
            record.status,
            record.indexed_at,
            record.error_message,
        ),
    )


def get_reference_images(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return all indexed references in stable ID order."""
    return connection.execute(
        "SELECT * FROM reference_images ORDER BY id"
    ).fetchall()


def get_indexed_media_objects(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return archive rows with complete hashes and an indexed status."""
    return connection.execute(
        """
        SELECT *
        FROM media_objects
        WHERE LOWER(status) = 'indexed'
          AND sha256 IS NOT NULL
          AND phash IS NOT NULL
          AND dhash IS NOT NULL
        ORDER BY id
        """
    ).fetchall()


def get_match_report_rows(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return persisted matches joined with report-facing metadata."""
    return connection.execute(
        """
        SELECT
            reference_images.file_path AS reference_file,
            reference_images.filename AS reference_filename,
            reference_images.sha256 AS reference_sha256,
            media_objects.channel_name AS channel_name,
            media_objects.message_id AS message_id,
            media_objects.object_key AS object_key,
            matches.match_type AS match_type,
            matches.sha256_exact AS sha256_exact,
            matches.phash_distance AS phash_distance,
            matches.dhash_distance AS dhash_distance,
            media_objects.file_size AS file_size,
            media_objects.etag AS etag
        FROM matches
        INNER JOIN reference_images
            ON reference_images.id = matches.reference_id
        INNER JOIN media_objects
            ON media_objects.id = matches.media_id
        ORDER BY
            reference_images.file_path COLLATE NOCASE,
            COALESCE(media_objects.channel_name, '') COLLATE NOCASE,
            media_objects.object_key COLLATE NOCASE
        """
    ).fetchall()


def get_media_object(
    connection: sqlite3.Connection, object_key: str
) -> sqlite3.Row | None:
    """Return one archive object by its stable provider key."""
    return connection.execute(
        "SELECT * FROM media_objects WHERE object_key = ?", (object_key,)
    ).fetchone()


def start_index_run(
    connection: sqlite3.Connection, *, started_at: str, dry_run: bool
) -> int:
    """Create a durable run record and return its database ID."""
    cursor = connection.execute(
        "INSERT INTO index_runs (started_at, dry_run) VALUES (?, ?)",
        (started_at, int(dry_run)),
    )
    return int(cursor.lastrowid)


def finish_index_run(
    connection: sqlite3.Connection,
    *,
    run_id: int,
    finished_at: str,
    interrupted: bool,
    total_seen: int,
    indexed: int,
    skipped_unchanged: int,
    errors: int,
    bytes_processed: int,
    elapsed_seconds: float,
) -> None:
    """Persist final counters for a completed or gracefully interrupted run."""
    connection.execute(
        """
        UPDATE index_runs
        SET finished_at = ?,
            interrupted = ?,
            total_seen = ?,
            indexed = ?,
            skipped_unchanged = ?,
            errors = ?,
            bytes_processed = ?,
            elapsed_seconds = ?
        WHERE id = ?
        """,
        (
            finished_at,
            int(interrupted),
            total_seen,
            indexed,
            skipped_unchanged,
            errors,
            bytes_processed,
            elapsed_seconds,
            run_id,
        ),
    )


def get_latest_index_run(connection: sqlite3.Connection) -> sqlite3.Row | None:
    """Return the most recent B2 image-index run statistics."""
    return connection.execute(
        "SELECT * FROM index_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()


def clear_matches(connection: sqlite3.Connection) -> None:
    """Remove previous derived results before a complete matching pass."""
    connection.execute("DELETE FROM matches")


def upsert_match(connection: sqlite3.Connection, record: MatchRecord) -> None:
    """Store one result while preventing duplicate reference/media pairs."""
    connection.execute(
        """
        INSERT INTO matches (
            reference_id,
            media_id,
            match_type,
            sha256_exact,
            phash_distance,
            dhash_distance,
            created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(reference_id, media_id) DO UPDATE SET
            match_type = excluded.match_type,
            sha256_exact = excluded.sha256_exact,
            phash_distance = excluded.phash_distance,
            dhash_distance = excluded.dhash_distance,
            created_at = excluded.created_at
        """,
        (
            record.reference_id,
            record.media_id,
            record.match_type,
            int(record.sha256_exact),
            record.phash_distance,
            record.dhash_distance,
            record.created_at,
        ),
    )
