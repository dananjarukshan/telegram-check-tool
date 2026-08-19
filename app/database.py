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

EXTENDED_MEDIA_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hash_only_image_references (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reference_type TEXT NOT NULL DEFAULT 'hash_only_image' CHECK (reference_type = 'hash_only_image'),
    identity TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    width INTEGER CHECK (width IS NULL OR width > 0),
    height INTEGER CHECK (height IS NULL OR height > 0),
    mime TEXT,
    supplied_size_text TEXT,
    supplied_size_bytes INTEGER CHECK (supplied_size_bytes IS NULL OR supplied_size_bytes >= 0),
    ahash TEXT NOT NULL,
    dhash TEXT NOT NULL,
    phash TEXT NOT NULL,
    whash TEXT NOT NULL,
    source_file TEXT NOT NULL,
    imported_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hash_only_references_phash ON hash_only_image_references (phash);
CREATE TABLE IF NOT EXISTS reference_videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    file_size INTEGER NOT NULL CHECK (file_size >= 0),
    sha256 TEXT,
    duration REAL CHECK (duration IS NULL OR duration >= 0),
    width INTEGER CHECK (width IS NULL OR width > 0),
    height INTEGER CHECK (height IS NULL OR height > 0),
    codec_name TEXT,
    container_name TEXT,
    metadata_json TEXT,
    frame_interval REAL NOT NULL CHECK (frame_interval > 0),
    status TEXT NOT NULL,
    indexed_at TEXT,
    error_message TEXT
);
CREATE INDEX IF NOT EXISTS idx_reference_videos_sha256 ON reference_videos (sha256);
CREATE INDEX IF NOT EXISTS idx_reference_videos_status ON reference_videos (status);
CREATE TABLE IF NOT EXISTS reference_video_frames (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reference_video_id INTEGER NOT NULL,
    frame_index INTEGER NOT NULL CHECK (frame_index >= 0),
    timestamp REAL NOT NULL CHECK (timestamp >= 0),
    phash TEXT NOT NULL,
    dhash TEXT NOT NULL,
    FOREIGN KEY (reference_video_id) REFERENCES reference_videos (id) ON DELETE CASCADE,
    UNIQUE (reference_video_id, frame_index)
);
CREATE INDEX IF NOT EXISTS idx_reference_video_frames_video ON reference_video_frames (reference_video_id, frame_index);
CREATE TABLE IF NOT EXISTS archive_videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_key TEXT NOT NULL UNIQUE,
    channel_name TEXT,
    message_id INTEGER,
    file_size INTEGER CHECK (file_size IS NULL OR file_size >= 0),
    etag TEXT,
    last_modified TEXT,
    sha256 TEXT,
    duration REAL CHECK (duration IS NULL OR duration >= 0),
    width INTEGER CHECK (width IS NULL OR width > 0),
    height INTEGER CHECK (height IS NULL OR height > 0),
    codec_name TEXT,
    container_name TEXT,
    metadata_json TEXT,
    frame_interval REAL NOT NULL CHECK (frame_interval > 0),
    status TEXT NOT NULL,
    indexed_at TEXT,
    error_message TEXT,
    decode_seconds REAL NOT NULL DEFAULT 0 CHECK (decode_seconds >= 0)
);
CREATE INDEX IF NOT EXISTS idx_archive_videos_status ON archive_videos (status);
CREATE INDEX IF NOT EXISTS idx_archive_videos_sha256 ON archive_videos (sha256);
CREATE TABLE IF NOT EXISTS archive_video_frames (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    archive_video_id INTEGER NOT NULL,
    frame_index INTEGER NOT NULL CHECK (frame_index >= 0),
    timestamp REAL NOT NULL CHECK (timestamp >= 0),
    phash TEXT NOT NULL,
    dhash TEXT NOT NULL,
    FOREIGN KEY (archive_video_id) REFERENCES archive_videos (id) ON DELETE CASCADE,
    UNIQUE (archive_video_id, frame_index)
);
CREATE INDEX IF NOT EXISTS idx_archive_video_frames_video ON archive_video_frames (archive_video_id, frame_index);
CREATE INDEX IF NOT EXISTS idx_archive_video_frames_phash ON archive_video_frames (phash);
CREATE TABLE IF NOT EXISTS extended_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reference_type TEXT NOT NULL,
    reference_id INTEGER NOT NULL,
    archive_media_type TEXT NOT NULL,
    archive_id INTEGER NOT NULL,
    match_type TEXT NOT NULL,
    exact_sha256 INTEGER CHECK (exact_sha256 IS NULL OR exact_sha256 IN (0, 1)),
    phash_distance INTEGER CHECK (phash_distance IS NULL OR phash_distance >= 0),
    dhash_distance INTEGER CHECK (dhash_distance IS NULL OR dhash_distance >= 0),
    reference_frame_count INTEGER,
    matched_frame_count INTEGER,
    phash_distances_json TEXT,
    dhash_distances_json TEXT,
    reference_timestamps_json TEXT,
    archive_timestamps_json TEXT,
    matching_timestamp REAL,
    frame_order_consistent INTEGER CHECK (frame_order_consistent IS NULL OR frame_order_consistent IN (0, 1)),
    review_classification TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (reference_type, reference_id, archive_media_type, archive_id, match_type)
);
CREATE INDEX IF NOT EXISTS idx_extended_matches_reference ON extended_matches (reference_type, reference_id);
CREATE INDEX IF NOT EXISTS idx_extended_matches_archive ON extended_matches (archive_media_type, archive_id);
CREATE TABLE IF NOT EXISTS video_index_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    dry_run INTEGER NOT NULL CHECK (dry_run IN (0, 1)),
    interrupted INTEGER NOT NULL DEFAULT 0 CHECK (interrupted IN (0, 1)),
    objects_scanned INTEGER NOT NULL DEFAULT 0,
    total_seen INTEGER NOT NULL DEFAULT 0,
    indexed INTEGER NOT NULL DEFAULT 0,
    skipped_unchanged INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    bytes_processed INTEGER NOT NULL DEFAULT 0,
    decode_seconds REAL NOT NULL DEFAULT 0,
    elapsed_seconds REAL NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (1, CURRENT_TIMESTAMP);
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


@dataclass(frozen=True, slots=True)
class HashOnlyReferenceRecord:
    identity: str
    filename: str
    width: int | None
    height: int | None
    mime: str | None
    supplied_size_text: str | None
    supplied_size_bytes: int | None
    ahash: str
    dhash: str
    phash: str
    whash: str
    source_file: str
    imported_at: str


@dataclass(frozen=True, slots=True)
class VideoFrameRecord:
    frame_index: int
    timestamp: float
    phash: str
    dhash: str


@dataclass(frozen=True, slots=True)
class ReferenceVideoRecord:
    file_path: str
    filename: str
    file_size: int
    sha256: str | None
    duration: float | None
    width: int | None
    height: int | None
    codec_name: str | None
    container_name: str | None
    metadata_json: str | None
    frame_interval: float
    status: str
    indexed_at: str | None
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class ArchiveVideoRecord:
    object_key: str
    channel_name: str | None
    message_id: int | None
    file_size: int | None
    etag: str | None
    last_modified: str | None
    sha256: str | None
    duration: float | None
    width: int | None
    height: int | None
    codec_name: str | None
    container_name: str | None
    metadata_json: str | None
    frame_interval: float
    status: str
    indexed_at: str | None
    error_message: str | None = None
    decode_seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class ExtendedMatchRecord:
    reference_type: str
    reference_id: int
    archive_media_type: str
    archive_id: int
    match_type: str
    exact_sha256: bool | None
    phash_distance: int | None
    dhash_distance: int | None
    reference_frame_count: int | None
    matched_frame_count: int | None
    phash_distances_json: str | None
    dhash_distances_json: str | None
    reference_timestamps_json: str | None
    archive_timestamps_json: str | None
    matching_timestamp: float | None
    frame_order_consistent: bool | None
    review_classification: str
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
        connection.executescript(EXTENDED_MEDIA_SCHEMA)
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


def get_extended_match_report_rows(
    connection: sqlite3.Connection,
) -> list[sqlite3.Row]:
    """Join polymorphic additive matches to report-facing metadata."""
    return connection.execute(
        """
        SELECT
            CASE e.reference_type
                WHEN 'hash_only_image' THEN h.source_file || '#' || h.filename
                ELSE rv.file_path
            END AS reference_file,
            CASE e.reference_type
                WHEN 'hash_only_image' THEN h.filename
                ELSE rv.filename
            END AS reference_filename,
            CASE e.reference_type
                WHEN 'reference_video' THEN rv.sha256
                ELSE NULL
            END AS reference_sha256,
            e.reference_type,
            e.archive_media_type,
            CASE e.archive_media_type
                WHEN 'image' THEN mi.channel_name
                ELSE av.channel_name
            END AS channel_name,
            CASE e.archive_media_type
                WHEN 'image' THEN mi.message_id
                ELSE av.message_id
            END AS message_id,
            CASE e.archive_media_type
                WHEN 'image' THEN mi.object_key
                ELSE av.object_key
            END AS object_key,
            e.match_type,
            e.exact_sha256 AS sha256_exact,
            e.phash_distance,
            e.dhash_distance,
            e.reference_frame_count,
            e.matched_frame_count,
            e.phash_distances_json,
            e.dhash_distances_json,
            e.reference_timestamps_json,
            e.archive_timestamps_json,
            e.matching_timestamp,
            e.frame_order_consistent,
            e.review_classification,
            CASE e.archive_media_type
                WHEN 'image' THEN mi.file_size
                ELSE av.file_size
            END AS file_size,
            CASE e.archive_media_type
                WHEN 'image' THEN mi.etag
                ELSE av.etag
            END AS etag
        FROM extended_matches e
        LEFT JOIN hash_only_image_references h
            ON e.reference_type = 'hash_only_image' AND h.id = e.reference_id
        LEFT JOIN reference_videos rv
            ON e.reference_type = 'reference_video' AND rv.id = e.reference_id
        LEFT JOIN media_objects mi
            ON e.archive_media_type = 'image' AND mi.id = e.archive_id
        LEFT JOIN archive_videos av
            ON e.archive_media_type = 'video' AND av.id = e.archive_id
        ORDER BY reference_file COLLATE NOCASE, channel_name COLLATE NOCASE,
                 object_key COLLATE NOCASE, e.match_type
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


def get_hash_only_reference(
    connection: sqlite3.Connection, identity: str
) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM hash_only_image_references WHERE identity = ?", (identity,)
    ).fetchone()


def upsert_hash_only_reference(
    connection: sqlite3.Connection, record: HashOnlyReferenceRecord
) -> int:
    existing = get_hash_only_reference(connection, record.identity)
    if existing is not None:
        connection.execute(
            "DELETE FROM extended_matches WHERE reference_type = 'hash_only_image' AND reference_id = ?",
            (existing["id"],),
        )
    connection.execute(
        """
        INSERT INTO hash_only_image_references (
            identity, filename, width, height, mime, supplied_size_text,
            supplied_size_bytes, ahash, dhash, phash, whash, source_file,
            imported_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(identity) DO UPDATE SET
            filename = excluded.filename,
            width = excluded.width,
            height = excluded.height,
            mime = excluded.mime,
            supplied_size_text = excluded.supplied_size_text,
            supplied_size_bytes = excluded.supplied_size_bytes,
            ahash = excluded.ahash,
            dhash = excluded.dhash,
            phash = excluded.phash,
            whash = excluded.whash,
            source_file = excluded.source_file,
            imported_at = excluded.imported_at
        """,
        (
            record.identity, record.filename, record.width, record.height,
            record.mime, record.supplied_size_text, record.supplied_size_bytes,
            record.ahash, record.dhash, record.phash, record.whash,
            record.source_file, record.imported_at,
        ),
    )
    return int(get_hash_only_reference(connection, record.identity)["id"])


def get_hash_only_references(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM hash_only_image_references ORDER BY id"
    ).fetchall()


def get_reference_video(
    connection: sqlite3.Connection, file_path: str
) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM reference_videos WHERE file_path = ?", (file_path,)
    ).fetchone()


def upsert_reference_video(
    connection: sqlite3.Connection,
    record: ReferenceVideoRecord,
    frames: tuple[VideoFrameRecord, ...] = (),
) -> int:
    existing = get_reference_video(connection, record.file_path)
    if existing is not None:
        connection.execute(
            "DELETE FROM extended_matches WHERE reference_type = 'reference_video' AND reference_id = ?",
            (existing["id"],),
        )
    connection.execute(
        """
        INSERT INTO reference_videos (
            file_path, filename, file_size, sha256, duration, width, height,
            codec_name, container_name, metadata_json, frame_interval, status,
            indexed_at, error_message
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(file_path) DO UPDATE SET
            filename = excluded.filename, file_size = excluded.file_size,
            sha256 = excluded.sha256, duration = excluded.duration,
            width = excluded.width, height = excluded.height,
            codec_name = excluded.codec_name,
            container_name = excluded.container_name,
            metadata_json = excluded.metadata_json,
            frame_interval = excluded.frame_interval, status = excluded.status,
            indexed_at = excluded.indexed_at,
            error_message = excluded.error_message
        """,
        (
            record.file_path, record.filename, record.file_size, record.sha256,
            record.duration, record.width, record.height, record.codec_name,
            record.container_name, record.metadata_json, record.frame_interval,
            record.status, record.indexed_at, record.error_message,
        ),
    )
    video_id = int(get_reference_video(connection, record.file_path)["id"])
    connection.execute(
        "DELETE FROM reference_video_frames WHERE reference_video_id = ?",
        (video_id,),
    )
    connection.executemany(
        """
        INSERT INTO reference_video_frames (
            reference_video_id, frame_index, timestamp, phash, dhash
        ) VALUES (?, ?, ?, ?, ?)
        """,
        ((video_id, f.frame_index, f.timestamp, f.phash, f.dhash) for f in frames),
    )
    return video_id


def get_indexed_reference_videos(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM reference_videos WHERE LOWER(status) = 'indexed' ORDER BY id"
    ).fetchall()


def get_reference_video_frames(
    connection: sqlite3.Connection, video_id: int
) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM reference_video_frames WHERE reference_video_id = ? ORDER BY frame_index",
        (video_id,),
    ).fetchall()


def get_archive_video(
    connection: sqlite3.Connection, object_key: str
) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM archive_videos WHERE object_key = ?", (object_key,)
    ).fetchone()


def upsert_archive_video(
    connection: sqlite3.Connection,
    record: ArchiveVideoRecord,
    frames: tuple[VideoFrameRecord, ...] = (),
) -> int:
    existing = get_archive_video(connection, record.object_key)
    if existing is not None:
        connection.execute(
            "DELETE FROM extended_matches WHERE archive_media_type = 'video' AND archive_id = ?",
            (existing["id"],),
        )
    connection.execute(
        """
        INSERT INTO archive_videos (
            object_key, channel_name, message_id, file_size, etag,
            last_modified, sha256, duration, width, height, codec_name,
            container_name, metadata_json, frame_interval, status, indexed_at,
            error_message, decode_seconds
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(object_key) DO UPDATE SET
            channel_name = excluded.channel_name,
            message_id = excluded.message_id, file_size = excluded.file_size,
            etag = excluded.etag, last_modified = excluded.last_modified,
            sha256 = excluded.sha256, duration = excluded.duration,
            width = excluded.width, height = excluded.height,
            codec_name = excluded.codec_name,
            container_name = excluded.container_name,
            metadata_json = excluded.metadata_json,
            frame_interval = excluded.frame_interval, status = excluded.status,
            indexed_at = excluded.indexed_at,
            error_message = excluded.error_message,
            decode_seconds = excluded.decode_seconds
        """,
        (
            record.object_key, record.channel_name, record.message_id,
            record.file_size, record.etag, record.last_modified, record.sha256,
            record.duration, record.width, record.height, record.codec_name,
            record.container_name, record.metadata_json, record.frame_interval,
            record.status, record.indexed_at, record.error_message,
            record.decode_seconds,
        ),
    )
    video_id = int(get_archive_video(connection, record.object_key)["id"])
    connection.execute(
        "DELETE FROM archive_video_frames WHERE archive_video_id = ?", (video_id,)
    )
    connection.executemany(
        """
        INSERT INTO archive_video_frames (
            archive_video_id, frame_index, timestamp, phash, dhash
        ) VALUES (?, ?, ?, ?, ?)
        """,
        ((video_id, f.frame_index, f.timestamp, f.phash, f.dhash) for f in frames),
    )
    return video_id


def get_indexed_archive_videos(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM archive_videos WHERE LOWER(status) = 'indexed' ORDER BY id"
    ).fetchall()


def get_archive_video_frames(
    connection: sqlite3.Connection, video_id: int
) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM archive_video_frames WHERE archive_video_id = ? ORDER BY frame_index",
        (video_id,),
    ).fetchall()


def clear_extended_matches(connection: sqlite3.Connection) -> None:
    connection.execute("DELETE FROM extended_matches")


def upsert_extended_match(
    connection: sqlite3.Connection, record: ExtendedMatchRecord
) -> None:
    connection.execute(
        """
        INSERT INTO extended_matches (
            reference_type, reference_id, archive_media_type, archive_id,
            match_type, exact_sha256, phash_distance, dhash_distance,
            reference_frame_count, matched_frame_count, phash_distances_json,
            dhash_distances_json, reference_timestamps_json,
            archive_timestamps_json, matching_timestamp,
            frame_order_consistent, review_classification, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (
            reference_type, reference_id, archive_media_type, archive_id, match_type
        ) DO UPDATE SET
            exact_sha256 = excluded.exact_sha256,
            phash_distance = excluded.phash_distance,
            dhash_distance = excluded.dhash_distance,
            reference_frame_count = excluded.reference_frame_count,
            matched_frame_count = excluded.matched_frame_count,
            phash_distances_json = excluded.phash_distances_json,
            dhash_distances_json = excluded.dhash_distances_json,
            reference_timestamps_json = excluded.reference_timestamps_json,
            archive_timestamps_json = excluded.archive_timestamps_json,
            matching_timestamp = excluded.matching_timestamp,
            frame_order_consistent = excluded.frame_order_consistent,
            review_classification = excluded.review_classification,
            created_at = excluded.created_at
        """,
        (
            record.reference_type, record.reference_id,
            record.archive_media_type, record.archive_id, record.match_type,
            None if record.exact_sha256 is None else int(record.exact_sha256),
            record.phash_distance, record.dhash_distance,
            record.reference_frame_count, record.matched_frame_count,
            record.phash_distances_json, record.dhash_distances_json,
            record.reference_timestamps_json, record.archive_timestamps_json,
            record.matching_timestamp,
            None if record.frame_order_consistent is None else int(record.frame_order_consistent),
            record.review_classification, record.created_at,
        ),
    )


def start_video_index_run(
    connection: sqlite3.Connection, *, started_at: str, dry_run: bool
) -> int:
    cursor = connection.execute(
        "INSERT INTO video_index_runs (started_at, dry_run) VALUES (?, ?)",
        (started_at, int(dry_run)),
    )
    return int(cursor.lastrowid)


def finish_video_index_run(
    connection: sqlite3.Connection, *, run_id: int, finished_at: str,
    interrupted: bool, objects_scanned: int, total_seen: int, indexed: int,
    skipped_unchanged: int, errors: int, bytes_processed: int,
    decode_seconds: float, elapsed_seconds: float,
) -> None:
    connection.execute(
        """
        UPDATE video_index_runs SET finished_at = ?, interrupted = ?,
            objects_scanned = ?, total_seen = ?, indexed = ?,
            skipped_unchanged = ?, errors = ?, bytes_processed = ?,
            decode_seconds = ?, elapsed_seconds = ? WHERE id = ?
        """,
        (finished_at, int(interrupted), objects_scanned, total_seen, indexed,
         skipped_unchanged, errors, bytes_processed, decode_seconds,
         elapsed_seconds, run_id),
    )


def get_latest_video_index_run(connection: sqlite3.Connection) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM video_index_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
