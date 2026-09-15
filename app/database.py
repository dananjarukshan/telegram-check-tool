"""SQLite persistence for the local media hash index."""

from __future__ import annotations

import sqlite3
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from app.fingerprint_spec import (
    FINGERPRINT_SCHEMA_VERSION,
    NORMALIZATION_VERSION,
    serialized_algorithm_metadata,
)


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
    elapsed_seconds REAL NOT NULL DEFAULT 0,
    fatal_error TEXT,
    scan_complete INTEGER NOT NULL DEFAULT 0 CHECK (scan_complete IN (0, 1))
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
    elapsed_seconds REAL NOT NULL DEFAULT 0,
    fatal_error TEXT,
    scan_complete INTEGER NOT NULL DEFAULT 0 CHECK (scan_complete IN (0, 1))
);
INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (1, CURRENT_TIMESTAMP);
"""


FINGERPRINT_PACKAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS fingerprint_packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_path TEXT NOT NULL UNIQUE,
    source_sha256 TEXT NOT NULL,
    generator_version TEXT NOT NULL,
    fingerprint_schema_version TEXT NOT NULL,
    normalization_version TEXT NOT NULL,
    algorithm_metadata_json TEXT NOT NULL,
    library_versions_json TEXT NOT NULL,
    embedding_settings_json TEXT NOT NULL,
    include_original_filenames INTEGER NOT NULL CHECK (include_original_filenames IN (0, 1)),
    imported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS customer_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL UNIQUE,
    package_id INTEGER NOT NULL UNIQUE,
    package_filename TEXT NOT NULL,
    package_sha256 TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    image_reference_count INTEGER NOT NULL DEFAULT 0,
    video_reference_count INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (package_id) REFERENCES fingerprint_packages (id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_customer_cases_active
    ON customer_cases (active, case_id);
CREATE TABLE IF NOT EXISTS package_image_references (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id INTEGER NOT NULL,
    reference_id TEXT NOT NULL,
    reference_label TEXT NOT NULL,
    original_filename TEXT,
    filename TEXT NOT NULL,
    sha256 TEXT,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    aspect_ratio REAL NOT NULL,
    phash TEXT NOT NULL,
    dhash TEXT NOT NULL,
    whash TEXT NOT NULL,
    ahash TEXT NOT NULL,
    crop_resistant_phash_json TEXT NOT NULL,
    visual_embedding_json TEXT,
    FOREIGN KEY (package_id) REFERENCES fingerprint_packages (id) ON DELETE CASCADE,
    UNIQUE (package_id, reference_label)
);
CREATE INDEX IF NOT EXISTS idx_package_images_sha256
    ON package_image_references (sha256);
CREATE INDEX IF NOT EXISTS idx_package_images_phash
    ON package_image_references (phash);
CREATE TABLE IF NOT EXISTS package_video_references (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id INTEGER NOT NULL,
    reference_id TEXT NOT NULL,
    reference_label TEXT NOT NULL,
    original_filename TEXT,
    filename TEXT NOT NULL,
    sha256 TEXT,
    duration REAL NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    fps REAL NOT NULL,
    frame_interval REAL NOT NULL,
    FOREIGN KEY (package_id) REFERENCES fingerprint_packages (id) ON DELETE CASCADE,
    UNIQUE (package_id, reference_label)
);
CREATE INDEX IF NOT EXISTS idx_package_videos_sha256
    ON package_video_references (sha256);
CREATE TABLE IF NOT EXISTS package_video_frames (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_video_id INTEGER NOT NULL,
    frame_index INTEGER NOT NULL,
    timestamp REAL NOT NULL,
    phash TEXT NOT NULL,
    dhash TEXT NOT NULL,
    whash TEXT NOT NULL,
    visual_embedding_json TEXT,
    FOREIGN KEY (package_video_id) REFERENCES package_video_references (id) ON DELETE CASCADE,
    UNIQUE (package_video_id, frame_index)
);
CREATE INDEX IF NOT EXISTS idx_package_video_frames_video
    ON package_video_frames (package_video_id, frame_index);
CREATE TABLE IF NOT EXISTS fingerprint_match_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id INTEGER NOT NULL,
    customer_case_id INTEGER,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    thresholds_json TEXT NOT NULL,
    archive_images_searched INTEGER NOT NULL DEFAULT 0,
    archive_video_frames_searched INTEGER NOT NULL DEFAULT 0,
    interrupted INTEGER NOT NULL DEFAULT 0,
    index_coverage_complete INTEGER NOT NULL DEFAULT 0 CHECK (index_coverage_complete IN (0, 1)),
    index_coverage_details_json TEXT,
    FOREIGN KEY (package_id) REFERENCES fingerprint_packages (id) ON DELETE CASCADE,
    FOREIGN KEY (customer_case_id) REFERENCES customer_cases (id) ON DELETE RESTRICT
);
CREATE TABLE IF NOT EXISTS fingerprint_match_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    reference_kind TEXT NOT NULL,
    reference_id TEXT NOT NULL,
    reference_label TEXT NOT NULL,
    reference_filename TEXT NOT NULL,
    match_category TEXT NOT NULL,
    archive_media_type TEXT,
    archive_id INTEGER,
    channel TEXT,
    object_key TEXT,
    message_id INTEGER,
    video_timestamp REAL,
    video_start_timestamp REAL,
    video_end_timestamp REAL,
    sha256_exact INTEGER,
    phash_distance INTEGER,
    dhash_distance INTEGER,
    whash_distance INTEGER,
    ahash_distance INTEGER,
    aspect_ratio_difference REAL,
    crop_match REAL,
    embedding_similarity REAL,
    final_score REAL NOT NULL,
    matched_reference_frames INTEGER,
    total_reference_frames INTEGER,
    per_frame_evidence_json TEXT,
    evidence_summary TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES fingerprint_match_runs (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_fingerprint_results_run_reference
    ON fingerprint_match_results (run_id, reference_id);
CREATE INDEX IF NOT EXISTS idx_fingerprint_results_category
    ON fingerprint_match_results (match_category);
CREATE TABLE IF NOT EXISTS fingerprint_no_match_diagnostics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    reference_kind TEXT NOT NULL,
    reference_id TEXT NOT NULL,
    reference_label TEXT NOT NULL,
    reference_filename TEXT NOT NULL,
    closest_phash_distance INTEGER,
    closest_dhash_distance INTEGER,
    closest_phash_candidate TEXT,
    closest_dhash_candidate TEXT,
    archive_has_phash INTEGER NOT NULL,
    archive_has_dhash INTEGER NOT NULL,
    archive_has_whash INTEGER NOT NULL,
    archive_has_ahash INTEGER NOT NULL,
    video_frames_searched INTEGER NOT NULL,
    crop_hashes_available INTEGER NOT NULL,
    embeddings_available INTEGER NOT NULL,
    index_coverage_complete INTEGER NOT NULL DEFAULT 0 CHECK (index_coverage_complete IN (0, 1)),
    index_coverage_details_json TEXT,
    reason TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES fingerprint_match_runs (id) ON DELETE CASCADE,
    UNIQUE (run_id, reference_kind, reference_label)
);
CREATE TABLE IF NOT EXISTS fingerprint_hash_bands (
    entity_type TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    hash_type TEXT NOT NULL,
    hash_ordinal INTEGER NOT NULL DEFAULT 0,
    band_index INTEGER NOT NULL,
    band_value INTEGER NOT NULL,
    PRIMARY KEY (entity_type, entity_id, hash_type, hash_ordinal, band_index)
);
CREATE INDEX IF NOT EXISTS idx_fingerprint_hash_bands_lookup
    ON fingerprint_hash_bands (entity_type, hash_type, band_index, band_value);
CREATE TABLE IF NOT EXISTS fingerprint_upgrade_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_type TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    scanned INTEGER NOT NULL DEFAULT 0,
    upgraded INTEGER NOT NULL DEFAULT 0,
    skipped_unchanged INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    bytes_processed INTEGER NOT NULL DEFAULT 0,
    interrupted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS legacy_archive_video_frame_fingerprints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    archive_video_id INTEGER NOT NULL,
    frame_index INTEGER NOT NULL,
    timestamp REAL NOT NULL,
    phash TEXT NOT NULL,
    dhash TEXT NOT NULL,
    preserved_at TEXT NOT NULL,
    FOREIGN KEY (archive_video_id) REFERENCES archive_videos (id) ON DELETE CASCADE,
    UNIQUE (archive_video_id, frame_index)
);
"""


CONTINUOUS_INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS continuous_index_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    objects_discovered INTEGER NOT NULL DEFAULT 0,
    objects_already_indexed INTEGER NOT NULL DEFAULT 0,
    new_images_indexed INTEGER NOT NULL DEFAULT 0,
    new_videos_indexed INTEGER NOT NULL DEFAULT 0,
    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    elapsed_seconds REAL NOT NULL DEFAULT 0,
    fingerprint_schema_version TEXT NOT NULL,
    normalization_version TEXT NOT NULL,
    algorithm_metadata_json TEXT NOT NULL
);
"""


CASE_OPERATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS case_inbox_objects (
    object_key TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    remote_identity TEXT NOT NULL,
    etag TEXT,
    version_id TEXT,
    file_size INTEGER NOT NULL CHECK (file_size >= 0),
    package_sha256 TEXT,
    package_id INTEGER,
    status TEXT NOT NULL,
    error_message TEXT,
    checked_at TEXT NOT NULL,
    imported_at TEXT,
    FOREIGN KEY (package_id) REFERENCES fingerprint_packages (id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_case_inbox_identity
    ON case_inbox_objects (object_key, remote_identity);

CREATE TABLE IF NOT EXISTS case_archive_comparisons (
    customer_case_id INTEGER NOT NULL,
    archive_media_type TEXT NOT NULL CHECK (archive_media_type IN ('image', 'video')),
    archive_id INTEGER NOT NULL,
    archive_identity TEXT NOT NULL,
    match_run_id INTEGER NOT NULL,
    compared_at TEXT NOT NULL,
    PRIMARY KEY (
        customer_case_id, archive_media_type, archive_id, archive_identity
    ),
    FOREIGN KEY (customer_case_id) REFERENCES customer_cases (id) ON DELETE CASCADE,
    FOREIGN KEY (match_run_id) REFERENCES fingerprint_match_runs (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_case_comparisons_pending
    ON case_archive_comparisons (customer_case_id, archive_media_type, archive_id);

CREATE TABLE IF NOT EXISTS case_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id TEXT NOT NULL UNIQUE,
    customer_case_id INTEGER NOT NULL,
    match_run_id INTEGER NOT NULL,
    reference_kind TEXT NOT NULL,
    reference_id TEXT NOT NULL,
    reference_label TEXT NOT NULL,
    reference_filename TEXT NOT NULL,
    match_category TEXT NOT NULL,
    final_score REAL NOT NULL,
    archive_media_type TEXT NOT NULL CHECK (archive_media_type IN ('image', 'video')),
    archive_id INTEGER NOT NULL,
    archive_identity TEXT NOT NULL,
    source_b2_key TEXT NOT NULL,
    result_b2_key TEXT,
    metadata_b2_key TEXT NOT NULL,
    metadata_uploaded INTEGER NOT NULL DEFAULT 0 CHECK (metadata_uploaded IN (0, 1)),
    telegram_entity_id TEXT,
    channel_name TEXT,
    channel_title TEXT,
    channel_username TEXT,
    channel_link TEXT,
    source_link TEXT,
    message_id INTEGER,
    message_date TEXT,
    message_link TEXT,
    media_type TEXT NOT NULL,
    sha256_exact INTEGER,
    phash_distance INTEGER,
    dhash_distance INTEGER,
    whash_distance INTEGER,
    ahash_distance INTEGER,
    crop_evidence TEXT,
    video_timestamp REAL,
    video_start REAL,
    video_end REAL,
    matched_frame_evidence_json TEXT,
    evidence_summary TEXT NOT NULL,
    copy_status TEXT NOT NULL DEFAULT 'pending',
    is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (customer_case_id) REFERENCES customer_cases (id) ON DELETE CASCADE,
    FOREIGN KEY (match_run_id) REFERENCES fingerprint_match_runs (id) ON DELETE CASCADE,
    UNIQUE (
        customer_case_id, reference_kind, reference_label,
        archive_media_type, archive_id, archive_identity, match_category
    )
);
CREATE INDEX IF NOT EXISTS idx_case_matches_case_current
    ON case_matches (customer_case_id, is_current, match_category);
CREATE INDEX IF NOT EXISTS idx_case_matches_source
    ON case_matches (customer_case_id, source_b2_key, archive_identity);

CREATE TABLE IF NOT EXISTS case_media_copies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_case_id INTEGER NOT NULL,
    source_b2_key TEXT NOT NULL,
    source_identity TEXT NOT NULL,
    result_b2_key TEXT NOT NULL,
    copy_status TEXT NOT NULL,
    copied_at TEXT,
    error_message TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (customer_case_id) REFERENCES customer_cases (id) ON DELETE CASCADE,
    UNIQUE (customer_case_id, source_b2_key, source_identity),
    UNIQUE (customer_case_id, result_b2_key)
);
"""


MATCH_EMAIL_NOTIFICATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS match_email_notifications (
    notification_id TEXT PRIMARY KEY,
    match_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    recipient TEXT NOT NULL COLLATE NOCASE,
    status TEXT NOT NULL CHECK (
        status IN (
            'PENDING', 'SENDING', 'SENT', 'FAILED_RETRYABLE',
            'FAILED_PERMANENT'
        )
    ),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    created_at TEXT NOT NULL,
    last_attempt_at TEXT,
    next_attempt_at TEXT,
    sent_at TEXT,
    last_error TEXT,
    provider_message_id TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (match_id) REFERENCES case_matches (match_id) ON DELETE CASCADE,
    UNIQUE (match_id, recipient)
);
CREATE INDEX IF NOT EXISTS idx_match_email_delivery
    ON match_email_notifications (status, next_attempt_at, created_at);
CREATE INDEX IF NOT EXISTS idx_match_email_case
    ON match_email_notifications (case_id, status);
"""


MIGRATION_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "reference_images": (
        ("original_width", "INTEGER"), ("original_height", "INTEGER"),
        ("aspect_ratio", "REAL"), ("whash", "TEXT"), ("ahash", "TEXT"),
        ("crop_resistant_phash_json", "TEXT"),
        ("fingerprint_spec_version", "TEXT"), ("fingerprint_schema_version", "TEXT"),
        ("normalization_version", "TEXT"),
        ("algorithm_metadata_json", "TEXT"),
        ("visual_embedding_json", "TEXT"), ("embedding_model_sha256", "TEXT"),
        ("fingerprint_upgrade_status", "TEXT NOT NULL DEFAULT 'pending'"),
        ("legacy_phash", "TEXT"), ("legacy_dhash", "TEXT"),
    ),
    "media_objects": (
        ("original_width", "INTEGER"), ("original_height", "INTEGER"),
        ("aspect_ratio", "REAL"), ("whash", "TEXT"), ("ahash", "TEXT"),
        ("crop_resistant_phash_json", "TEXT"),
        ("fingerprint_spec_version", "TEXT"), ("fingerprint_schema_version", "TEXT"),
        ("normalization_version", "TEXT"),
        ("algorithm_metadata_json", "TEXT"),
        ("visual_embedding_json", "TEXT"), ("embedding_model_sha256", "TEXT"),
        ("fingerprint_upgrade_status", "TEXT NOT NULL DEFAULT 'pending'"),
        ("fingerprint_upgrade_error", "TEXT"),
        ("legacy_phash", "TEXT"), ("legacy_dhash", "TEXT"),
        ("object_version_id", "TEXT"), ("telegram_entity_id", "TEXT"),
        ("channel_title", "TEXT"), ("username", "TEXT"),
        ("source_link", "TEXT"), ("message_date", "TEXT"),
        ("message_link", "TEXT"), ("b2_metadata_json", "TEXT"),
    ),
    "reference_videos": (
        ("fps", "REAL"), ("fingerprint_spec_version", "TEXT"),
        ("fingerprint_schema_version", "TEXT"),
        ("normalization_version", "TEXT"), ("algorithm_metadata_json", "TEXT"),
        ("embedding_model_sha256", "TEXT"),
        ("fingerprint_upgrade_status", "TEXT NOT NULL DEFAULT 'pending'"),
    ),
    "archive_videos": (
        ("fps", "REAL"), ("fingerprint_spec_version", "TEXT"),
        ("fingerprint_schema_version", "TEXT"),
        ("normalization_version", "TEXT"), ("algorithm_metadata_json", "TEXT"),
        ("embedding_model_sha256", "TEXT"),
        ("fingerprint_upgrade_status", "TEXT NOT NULL DEFAULT 'pending'"),
        ("fingerprint_upgrade_error", "TEXT"),
        ("object_version_id", "TEXT"), ("telegram_entity_id", "TEXT"),
        ("channel_title", "TEXT"), ("username", "TEXT"),
        ("source_link", "TEXT"), ("message_date", "TEXT"),
        ("message_link", "TEXT"), ("b2_metadata_json", "TEXT"),
    ),
    "reference_video_frames": (
        ("whash", "TEXT"), ("visual_embedding_json", "TEXT"),
        ("fingerprint_spec_version", "TEXT"), ("fingerprint_schema_version", "TEXT"),
        ("normalization_version", "TEXT"),
        ("algorithm_metadata_json", "TEXT"),
        ("legacy_phash", "TEXT"), ("legacy_dhash", "TEXT"),
    ),
    "archive_video_frames": (
        ("whash", "TEXT"), ("visual_embedding_json", "TEXT"),
        ("fingerprint_spec_version", "TEXT"), ("fingerprint_schema_version", "TEXT"),
        ("normalization_version", "TEXT"),
        ("algorithm_metadata_json", "TEXT"),
        ("legacy_phash", "TEXT"), ("legacy_dhash", "TEXT"),
    ),
    "index_runs": (
        ("objects_scanned", "INTEGER NOT NULL DEFAULT 0"),
        ("fatal_error", "TEXT"),
        ("scan_complete", "INTEGER NOT NULL DEFAULT 0"),
    ),
    "video_index_runs": (
        ("fatal_error", "TEXT"),
        ("scan_complete", "INTEGER NOT NULL DEFAULT 0"),
    ),
    "fingerprint_match_runs": (
        ("customer_case_id", "INTEGER"),
        ("index_coverage_complete", "INTEGER NOT NULL DEFAULT 0"),
        ("index_coverage_details_json", "TEXT"),
    ),
    "fingerprint_no_match_diagnostics": (
        ("reference_label", "TEXT"),
        ("closest_phash_candidate", "TEXT"),
        ("closest_dhash_candidate", "TEXT"),
        ("index_coverage_complete", "INTEGER NOT NULL DEFAULT 0"),
        ("index_coverage_details_json", "TEXT"),
    ),
    "fingerprint_match_results": (("reference_label", "TEXT"),),
    "customer_cases": (
        ("status", "TEXT NOT NULL DEFAULT 'ACTIVE'"),
        ("last_searched_at", "TEXT"),
        ("last_error", "TEXT"),
        ("updated_at", "TEXT"),
    ),
}


def _migrate_diagnostic_reference_identity(connection: sqlite3.Connection) -> None:
    """Use package-local labels so duplicate-content references stay distinct."""

    row = connection.execute(
        """
        SELECT sql FROM sqlite_master
        WHERE type = 'table' AND name = 'fingerprint_no_match_diagnostics'
        """
    ).fetchone()
    schema = "" if row is None else "".join(str(row[0] or "").lower().split())
    if "unique(run_id,reference_kind,reference_label)" in schema:
        return
    connection.executescript(
        """
        ALTER TABLE fingerprint_no_match_diagnostics
            RENAME TO fingerprint_no_match_diagnostics_pre_cases;
        CREATE TABLE fingerprint_no_match_diagnostics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            reference_kind TEXT NOT NULL,
            reference_id TEXT NOT NULL,
            reference_label TEXT NOT NULL,
            reference_filename TEXT NOT NULL,
            closest_phash_distance INTEGER,
            closest_dhash_distance INTEGER,
            closest_phash_candidate TEXT,
            closest_dhash_candidate TEXT,
            archive_has_phash INTEGER NOT NULL,
            archive_has_dhash INTEGER NOT NULL,
            archive_has_whash INTEGER NOT NULL,
            archive_has_ahash INTEGER NOT NULL,
            video_frames_searched INTEGER NOT NULL,
            crop_hashes_available INTEGER NOT NULL,
            embeddings_available INTEGER NOT NULL,
            index_coverage_complete INTEGER NOT NULL DEFAULT 0,
            index_coverage_details_json TEXT,
            reason TEXT NOT NULL,
            FOREIGN KEY (run_id) REFERENCES fingerprint_match_runs (id) ON DELETE CASCADE,
            UNIQUE (run_id, reference_kind, reference_label)
        );
        INSERT INTO fingerprint_no_match_diagnostics (
            id, run_id, reference_kind, reference_id, reference_label,
            reference_filename, closest_phash_distance,
            closest_dhash_distance, closest_phash_candidate,
            closest_dhash_candidate, archive_has_phash, archive_has_dhash,
            archive_has_whash, archive_has_ahash, video_frames_searched,
            crop_hashes_available, embeddings_available,
            index_coverage_complete, index_coverage_details_json, reason
        )
        SELECT id, run_id, reference_kind, reference_id,
               COALESCE(reference_label, printf('legacy_reference_%d', id)),
               reference_filename, closest_phash_distance,
               closest_dhash_distance, closest_phash_candidate,
               closest_dhash_candidate, archive_has_phash, archive_has_dhash,
               archive_has_whash, archive_has_ahash, video_frames_searched,
               crop_hashes_available, embeddings_available,
               index_coverage_complete, index_coverage_details_json, reason
        FROM fingerprint_no_match_diagnostics_pre_cases;
        DROP TABLE fingerprint_no_match_diagnostics_pre_cases;
        """
    )


def _backfill_customer_cases(connection: sqlite3.Connection) -> None:
    """Create stable case records for packages imported before case support."""

    next_number = int(
        connection.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM customer_cases").fetchone()[0]
    )
    packages = connection.execute(
        """
        SELECT p.* FROM fingerprint_packages p
        LEFT JOIN customer_cases c ON c.package_id = p.id
        WHERE c.id IS NULL
        ORDER BY p.id
        """
    ).fetchall()
    for package in packages:
        package_id = int(package["id"])
        image_count = int(connection.execute(
            "SELECT COUNT(*) FROM package_image_references WHERE package_id = ?",
            (package_id,),
        ).fetchone()[0])
        video_count = int(connection.execute(
            "SELECT COUNT(*) FROM package_video_references WHERE package_id = ?",
            (package_id,),
        ).fetchone()[0])
        connection.execute(
            """
            INSERT INTO customer_cases (
                case_id, package_id, package_filename, package_sha256,
                imported_at, active, image_reference_count,
                video_reference_count
            ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                f"CASE_{next_number:03d}",
                package_id,
                Path(str(package["source_path"])).name,
                package["source_sha256"],
                package["imported_at"],
                image_count,
                video_count,
            ),
        )
        next_number += 1


def _migrate_fingerprint_package_schema(connection: sqlite3.Connection) -> None:
    """Upgrade the 1.1 package tables without losing imported audit history."""

    package_columns = {
        str(row["name"])
        for row in connection.execute("PRAGMA table_info(fingerprint_packages)")
    }
    if "include_original_filenames" not in package_columns:
        connection.execute(
            """
            ALTER TABLE fingerprint_packages
            ADD COLUMN include_original_filenames INTEGER NOT NULL DEFAULT 1
            CHECK (include_original_filenames IN (0, 1))
            """
        )

    image_columns = {
        str(row["name"])
        for row in connection.execute("PRAGMA table_info(package_image_references)")
    }
    image_schema_row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'package_image_references'"
    ).fetchone()
    image_schema = "" if image_schema_row is None else str(image_schema_row[0] or "")
    normalized_schema = "".join(image_schema.lower().split())
    if (
        {"reference_label", "original_filename"}.issubset(image_columns)
        and "unique(package_id,reference_label)" in normalized_schema
    ):
        return

    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.executescript(
            """
            ALTER TABLE package_video_frames RENAME TO package_video_frames_v110;
            ALTER TABLE package_image_references RENAME TO package_image_references_v110;
            ALTER TABLE package_video_references RENAME TO package_video_references_v110;

            CREATE TABLE package_image_references (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                package_id INTEGER NOT NULL,
                reference_id TEXT NOT NULL,
                reference_label TEXT NOT NULL,
                original_filename TEXT,
                filename TEXT NOT NULL,
                sha256 TEXT,
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                aspect_ratio REAL NOT NULL,
                phash TEXT NOT NULL,
                dhash TEXT NOT NULL,
                whash TEXT NOT NULL,
                ahash TEXT NOT NULL,
                crop_resistant_phash_json TEXT NOT NULL,
                visual_embedding_json TEXT,
                FOREIGN KEY (package_id) REFERENCES fingerprint_packages (id) ON DELETE CASCADE,
                UNIQUE (package_id, reference_label)
            );
            CREATE TABLE package_video_references (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                package_id INTEGER NOT NULL,
                reference_id TEXT NOT NULL,
                reference_label TEXT NOT NULL,
                original_filename TEXT,
                filename TEXT NOT NULL,
                sha256 TEXT,
                duration REAL NOT NULL,
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                fps REAL NOT NULL,
                frame_interval REAL NOT NULL,
                FOREIGN KEY (package_id) REFERENCES fingerprint_packages (id) ON DELETE CASCADE,
                UNIQUE (package_id, reference_label)
            );
            CREATE TABLE package_video_frames (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                package_video_id INTEGER NOT NULL,
                frame_index INTEGER NOT NULL,
                timestamp REAL NOT NULL,
                phash TEXT NOT NULL,
                dhash TEXT NOT NULL,
                whash TEXT NOT NULL,
                visual_embedding_json TEXT,
                FOREIGN KEY (package_video_id) REFERENCES package_video_references (id) ON DELETE CASCADE,
                UNIQUE (package_video_id, frame_index)
            );

            INSERT INTO package_image_references (
                id, package_id, reference_id, reference_label, original_filename,
                filename, sha256, width, height, aspect_ratio, phash, dhash,
                whash, ahash, crop_resistant_phash_json, visual_embedding_json
            )
            SELECT id, package_id, reference_id, printf('reference_%03d', id),
                   filename, filename, sha256, width, height, aspect_ratio,
                   phash, dhash, whash, ahash, crop_resistant_phash_json,
                   visual_embedding_json
            FROM package_image_references_v110;

            INSERT INTO package_video_references (
                id, package_id, reference_id, reference_label, original_filename,
                filename, sha256, duration, width, height, fps, frame_interval
            )
            SELECT id, package_id, reference_id, printf('reference_%03d', id),
                   filename, filename, sha256, duration, width, height, fps,
                   frame_interval
            FROM package_video_references_v110;

            INSERT INTO package_video_frames (
                id, package_video_id, frame_index, timestamp, phash, dhash,
                whash, visual_embedding_json
            )
            SELECT id, package_video_id, frame_index, timestamp, phash, dhash,
                   whash, visual_embedding_json
            FROM package_video_frames_v110;

            DROP TABLE package_video_frames_v110;
            DROP TABLE package_image_references_v110;
            DROP TABLE package_video_references_v110;

            CREATE INDEX IF NOT EXISTS idx_package_images_sha256
                ON package_image_references (sha256);
            CREATE INDEX IF NOT EXISTS idx_package_images_phash
                ON package_image_references (phash);
            CREATE INDEX IF NOT EXISTS idx_package_videos_sha256
                ON package_video_references (sha256);
            CREATE INDEX IF NOT EXISTS idx_package_video_frames_video
                ON package_video_frames (package_video_id, frame_index);
            """
        )
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


def _mark_incompatible_fingerprint_rows(connection: sqlite3.Connection) -> None:
    """Make every non-current local fingerprint ineligible for matching."""

    metadata = serialized_algorithm_metadata()
    for table in ("reference_images", "media_objects", "reference_videos", "archive_videos"):
        connection.execute(
            f"""
            UPDATE {table}
            SET fingerprint_upgrade_status = 'pending'
            WHERE fingerprint_upgrade_status = 'complete'
              AND (
                    fingerprint_schema_version IS NULL
                 OR fingerprint_schema_version != ?
                 OR normalization_version IS NULL
                 OR normalization_version != ?
                 OR algorithm_metadata_json IS NULL
                 OR algorithm_metadata_json != ?
              )
            """,
            (FINGERPRINT_SCHEMA_VERSION, NORMALIZATION_VERSION, metadata),
        )
    connection.execute(
        """
        DELETE FROM fingerprint_hash_bands
        WHERE entity_type = 'archive_image'
          AND entity_id IN (
              SELECT id FROM media_objects
              WHERE fingerprint_upgrade_status != 'complete'
          )
        """
    )
    connection.execute(
        """
        DELETE FROM fingerprint_hash_bands
        WHERE entity_type = 'archive_video_frame'
          AND entity_id IN (
              SELECT f.id
              FROM archive_video_frames f
              JOIN archive_videos v ON v.id = f.archive_video_id
              WHERE v.fingerprint_upgrade_status != 'complete'
          )
        """
    )


def _apply_additive_migrations(connection: sqlite3.Connection) -> None:
    """Apply only additive, idempotent changes to legacy persistent indexes."""

    connection.executescript(FINGERPRINT_PACKAGE_SCHEMA)
    connection.executescript(CONTINUOUS_INDEX_SCHEMA)
    connection.executescript(CASE_OPERATION_SCHEMA)
    connection.executescript(MATCH_EMAIL_NOTIFICATION_SCHEMA)
    for table, columns in MIGRATION_COLUMNS.items():
        existing = {
            str(row["name"])
            for row in connection.execute(f"PRAGMA table_info({table})")
        }
        for column, declaration in columns:
            if column not in existing:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {declaration}"
                )
    connection.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (2, CURRENT_TIMESTAMP)"
    )
    _migrate_fingerprint_package_schema(connection)
    _migrate_diagnostic_reference_identity(connection)
    _backfill_customer_cases(connection)
    connection.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (3, CURRENT_TIMESTAMP)"
    )
    _mark_incompatible_fingerprint_rows(connection)
    connection.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (4, CURRENT_TIMESTAMP)"
    )
    connection.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (5, CURRENT_TIMESTAMP)"
    )
    connection.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (6, CURRENT_TIMESTAMP)"
    )
    connection.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (7, CURRENT_TIMESTAMP)"
    )
    connection.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (8, CURRENT_TIMESTAMP)"
    )
    connection.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (9, CURRENT_TIMESTAMP)"
    )


def replace_hash_bands(
    connection: sqlite3.Connection,
    entity_type: str,
    entity_id: int,
    hashes: dict[str, str | tuple[str, ...] | list[str] | None],
) -> None:
    """Persist eight 8-bit bands per 64-bit hash for cheap candidate lookup."""
    connection.execute(
        "DELETE FROM fingerprint_hash_bands WHERE entity_type = ? AND entity_id = ?",
        (entity_type, entity_id),
    )
    rows: list[tuple[str, int, str, int, int, int]] = []
    for hash_type, raw_values in hashes.items():
        if raw_values is None:
            continue
        values = raw_values if isinstance(raw_values, (tuple, list)) else (raw_values,)
        for ordinal, value in enumerate(values):
            if not isinstance(value, str) or len(value) != 16:
                continue
            try:
                numeric = int(value, 16)
            except ValueError:
                continue
            for band_index in range(8):
                shift = (7 - band_index) * 8
                rows.append(
                    (
                        entity_type,
                        entity_id,
                        hash_type,
                        ordinal,
                        band_index,
                        (numeric >> shift) & 0xFF,
                    )
                )
    connection.executemany(
        """
        INSERT INTO fingerprint_hash_bands (
            entity_type, entity_id, hash_type, hash_ordinal, band_index, band_value
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def query_hash_band_candidates(
    connection: sqlite3.Connection,
    entity_type: str,
    hash_type: str,
    hashes: tuple[str, ...],
) -> set[int]:
    """Return archive IDs sharing at least one exact 8-bit band."""
    candidates: set[int] = set()
    for value in hashes:
        try:
            numeric = int(value, 16)
        except (TypeError, ValueError):
            continue
        for band_index in range(8):
            shift = (7 - band_index) * 8
            band_value = (numeric >> shift) & 0xFF
            rows = connection.execute(
                """
                SELECT DISTINCT entity_id FROM fingerprint_hash_bands
                WHERE entity_type = ? AND hash_type = ?
                  AND band_index = ? AND band_value = ?
                """,
                (entity_type, hash_type, band_index, band_value),
            )
            candidates.update(int(row[0]) for row in rows)
    return candidates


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
    original_width: int | None = None
    original_height: int | None = None
    aspect_ratio: float | None = None
    whash: str | None = None
    ahash: str | None = None
    crop_resistant_phash_json: str | None = None
    fingerprint_spec_version: str | None = None
    fingerprint_schema_version: str | None = None
    normalization_version: str | None = None
    algorithm_metadata_json: str | None = None
    visual_embedding_json: str | None = None
    embedding_model_sha256: str | None = None
    fingerprint_upgrade_status: str = "pending"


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
    original_width: int | None = None
    original_height: int | None = None
    aspect_ratio: float | None = None
    whash: str | None = None
    ahash: str | None = None
    crop_resistant_phash_json: str | None = None
    fingerprint_spec_version: str | None = None
    fingerprint_schema_version: str | None = None
    normalization_version: str | None = None
    algorithm_metadata_json: str | None = None
    visual_embedding_json: str | None = None
    embedding_model_sha256: str | None = None
    fingerprint_upgrade_status: str = "pending"
    fingerprint_upgrade_error: str | None = None
    object_version_id: str | None = None
    telegram_entity_id: str | None = None
    channel_title: str | None = None
    username: str | None = None
    source_link: str | None = None
    message_date: str | None = None
    message_link: str | None = None
    b2_metadata_json: str | None = None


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
    whash: str | None = None
    visual_embedding_json: str | None = None
    fingerprint_spec_version: str | None = None
    fingerprint_schema_version: str | None = None
    normalization_version: str | None = None
    algorithm_metadata_json: str | None = None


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
    fps: float | None = None
    fingerprint_spec_version: str | None = None
    fingerprint_schema_version: str | None = None
    normalization_version: str | None = None
    algorithm_metadata_json: str | None = None
    embedding_model_sha256: str | None = None
    fingerprint_upgrade_status: str = "pending"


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
    fps: float | None = None
    fingerprint_spec_version: str | None = None
    fingerprint_schema_version: str | None = None
    normalization_version: str | None = None
    algorithm_metadata_json: str | None = None
    embedding_model_sha256: str | None = None
    fingerprint_upgrade_status: str = "pending"
    fingerprint_upgrade_error: str | None = None
    object_version_id: str | None = None
    telegram_entity_id: str | None = None
    channel_title: str | None = None
    username: str | None = None
    source_link: str | None = None
    message_date: str | None = None
    message_link: str | None = None
    b2_metadata_json: str | None = None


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
        _apply_additive_migrations(connection)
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
            indexed_at,
            original_width,
            original_height,
            aspect_ratio,
            whash,
            ahash,
            crop_resistant_phash_json,
            fingerprint_spec_version,
            fingerprint_schema_version,
            normalization_version,
            algorithm_metadata_json,
            visual_embedding_json,
            embedding_model_sha256,
            fingerprint_upgrade_status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(file_path) DO UPDATE SET
            filename = excluded.filename,
            file_size = excluded.file_size,
            width = excluded.width,
            height = excluded.height,
            image_format = excluded.image_format,
            sha256 = excluded.sha256,
            phash = excluded.phash,
            dhash = excluded.dhash,
            indexed_at = excluded.indexed_at,
            original_width = excluded.original_width,
            original_height = excluded.original_height,
            aspect_ratio = excluded.aspect_ratio,
            whash = excluded.whash,
            ahash = excluded.ahash,
            crop_resistant_phash_json = excluded.crop_resistant_phash_json,
            fingerprint_spec_version = excluded.fingerprint_spec_version,
            fingerprint_schema_version = excluded.fingerprint_schema_version,
            normalization_version = excluded.normalization_version,
            algorithm_metadata_json = excluded.algorithm_metadata_json,
            visual_embedding_json = excluded.visual_embedding_json,
            embedding_model_sha256 = excluded.embedding_model_sha256,
            fingerprint_upgrade_status = excluded.fingerprint_upgrade_status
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
            record.original_width,
            record.original_height,
            record.aspect_ratio,
            record.whash,
            record.ahash,
            record.crop_resistant_phash_json,
            record.fingerprint_spec_version,
            record.fingerprint_schema_version or record.fingerprint_spec_version,
            record.normalization_version,
            record.algorithm_metadata_json,
            record.visual_embedding_json,
            record.embedding_model_sha256,
            record.fingerprint_upgrade_status,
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
            error_message,
            original_width,
            original_height,
            aspect_ratio,
            whash,
            ahash,
            crop_resistant_phash_json,
            fingerprint_spec_version,
            fingerprint_schema_version,
            normalization_version,
            algorithm_metadata_json,
            visual_embedding_json,
            embedding_model_sha256,
            fingerprint_upgrade_status,
            fingerprint_upgrade_error,
            object_version_id,
            telegram_entity_id,
            channel_title,
            username,
            source_link,
            message_date,
            message_link,
            b2_metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            error_message = excluded.error_message,
            original_width = excluded.original_width,
            original_height = excluded.original_height,
            aspect_ratio = excluded.aspect_ratio,
            whash = excluded.whash,
            ahash = excluded.ahash,
            crop_resistant_phash_json = excluded.crop_resistant_phash_json,
            fingerprint_spec_version = excluded.fingerprint_spec_version,
            fingerprint_schema_version = excluded.fingerprint_schema_version,
            normalization_version = excluded.normalization_version,
            algorithm_metadata_json = excluded.algorithm_metadata_json,
            visual_embedding_json = excluded.visual_embedding_json,
            embedding_model_sha256 = excluded.embedding_model_sha256,
            fingerprint_upgrade_status = excluded.fingerprint_upgrade_status,
            fingerprint_upgrade_error = excluded.fingerprint_upgrade_error,
            object_version_id = excluded.object_version_id,
            telegram_entity_id = excluded.telegram_entity_id,
            channel_title = excluded.channel_title,
            username = excluded.username,
            source_link = excluded.source_link,
            message_date = excluded.message_date,
            message_link = excluded.message_link,
            b2_metadata_json = excluded.b2_metadata_json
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
            record.original_width,
            record.original_height,
            record.aspect_ratio,
            record.whash,
            record.ahash,
            record.crop_resistant_phash_json,
            record.fingerprint_spec_version,
            record.fingerprint_schema_version or record.fingerprint_spec_version,
            record.normalization_version,
            record.algorithm_metadata_json,
            record.visual_embedding_json,
            record.embedding_model_sha256,
            record.fingerprint_upgrade_status,
            record.fingerprint_upgrade_error,
            record.object_version_id,
            record.telegram_entity_id,
            record.channel_title,
            record.username,
            record.source_link,
            record.message_date,
            record.message_link,
            record.b2_metadata_json,
        ),
    )
    media_id = int(
        connection.execute(
            "SELECT id FROM media_objects WHERE object_key = ?", (record.object_key,)
        ).fetchone()[0]
    )
    crop_hashes: tuple[str, ...] = ()
    if record.crop_resistant_phash_json:
        try:
            decoded = json.loads(record.crop_resistant_phash_json)
            if isinstance(decoded, list):
                crop_hashes = tuple(str(value) for value in decoded)
        except (TypeError, ValueError):
            crop_hashes = ()
    replace_hash_bands(
        connection,
        "archive_image",
        media_id,
        {
            "phash": record.phash,
            "dhash": record.dhash,
            "whash": record.whash,
            "ahash": record.ahash,
            "crop": crop_hashes,
        },
    )


def get_reference_images(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return all indexed references in stable ID order."""
    return connection.execute(
        """
        SELECT * FROM reference_images
        WHERE fingerprint_upgrade_status = 'complete'
        ORDER BY id
        """
    ).fetchall()


def get_indexed_media_objects(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return archive rows with complete hashes and an indexed status."""
    return connection.execute(
        """
        SELECT *
        FROM media_objects
        WHERE LOWER(status) = 'indexed'
          AND fingerprint_upgrade_status = 'complete'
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
    objects_scanned: int | None = None,
    fatal_error: str | None = None,
    scan_complete: bool = False,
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
            elapsed_seconds = ?,
            objects_scanned = ?,
            fatal_error = ?,
            scan_complete = ?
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
            total_seen if objects_scanned is None else objects_scanned,
            fatal_error,
            int(scan_complete),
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
            indexed_at, error_message, fps, fingerprint_spec_version,
            fingerprint_schema_version, normalization_version,
            algorithm_metadata_json, embedding_model_sha256,
            fingerprint_upgrade_status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(file_path) DO UPDATE SET
            filename = excluded.filename, file_size = excluded.file_size,
            sha256 = excluded.sha256, duration = excluded.duration,
            width = excluded.width, height = excluded.height,
            codec_name = excluded.codec_name,
            container_name = excluded.container_name,
            metadata_json = excluded.metadata_json,
            frame_interval = excluded.frame_interval, status = excluded.status,
            indexed_at = excluded.indexed_at,
            error_message = excluded.error_message,
            fps = excluded.fps,
            fingerprint_spec_version = excluded.fingerprint_spec_version,
            fingerprint_schema_version = excluded.fingerprint_schema_version,
            normalization_version = excluded.normalization_version,
            algorithm_metadata_json = excluded.algorithm_metadata_json,
            embedding_model_sha256 = excluded.embedding_model_sha256,
            fingerprint_upgrade_status = excluded.fingerprint_upgrade_status
        """,
        (
            record.file_path, record.filename, record.file_size, record.sha256,
            record.duration, record.width, record.height, record.codec_name,
            record.container_name, record.metadata_json, record.frame_interval,
            record.status, record.indexed_at, record.error_message,
            record.fps, record.fingerprint_spec_version,
            record.fingerprint_schema_version or record.fingerprint_spec_version,
            record.normalization_version, record.algorithm_metadata_json,
            record.embedding_model_sha256,
            record.fingerprint_upgrade_status,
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
            reference_video_id, frame_index, timestamp, phash, dhash, whash,
            visual_embedding_json, fingerprint_spec_version,
            fingerprint_schema_version, normalization_version,
            algorithm_metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ((video_id, f.frame_index, f.timestamp, f.phash, f.dhash, f.whash,
          f.visual_embedding_json, f.fingerprint_spec_version,
          f.fingerprint_schema_version or f.fingerprint_spec_version,
          f.normalization_version, f.algorithm_metadata_json) for f in frames),
    )
    return video_id


def get_indexed_reference_videos(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT * FROM reference_videos
        WHERE LOWER(status) = 'indexed'
          AND fingerprint_upgrade_status = 'complete'
        ORDER BY id
        """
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
            error_message, decode_seconds, fps, fingerprint_spec_version,
            fingerprint_schema_version, normalization_version,
            algorithm_metadata_json, embedding_model_sha256,
            fingerprint_upgrade_status, fingerprint_upgrade_error,
            object_version_id, telegram_entity_id, channel_title, username,
            source_link, message_date, message_link, b2_metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            decode_seconds = excluded.decode_seconds,
            fps = excluded.fps,
            fingerprint_spec_version = excluded.fingerprint_spec_version,
            fingerprint_schema_version = excluded.fingerprint_schema_version,
            normalization_version = excluded.normalization_version,
            algorithm_metadata_json = excluded.algorithm_metadata_json,
            embedding_model_sha256 = excluded.embedding_model_sha256,
            fingerprint_upgrade_status = excluded.fingerprint_upgrade_status,
            fingerprint_upgrade_error = excluded.fingerprint_upgrade_error,
            object_version_id = excluded.object_version_id,
            telegram_entity_id = excluded.telegram_entity_id,
            channel_title = excluded.channel_title,
            username = excluded.username,
            source_link = excluded.source_link,
            message_date = excluded.message_date,
            message_link = excluded.message_link,
            b2_metadata_json = excluded.b2_metadata_json
        """,
        (
            record.object_key, record.channel_name, record.message_id,
            record.file_size, record.etag, record.last_modified, record.sha256,
            record.duration, record.width, record.height, record.codec_name,
            record.container_name, record.metadata_json, record.frame_interval,
            record.status, record.indexed_at, record.error_message,
            record.decode_seconds,
            record.fps, record.fingerprint_spec_version,
            record.fingerprint_schema_version or record.fingerprint_spec_version,
            record.normalization_version, record.algorithm_metadata_json,
            record.embedding_model_sha256,
            record.fingerprint_upgrade_status, record.fingerprint_upgrade_error,
            record.object_version_id, record.telegram_entity_id,
            record.channel_title, record.username, record.source_link,
            record.message_date, record.message_link, record.b2_metadata_json,
        ),
    )
    video_id = int(get_archive_video(connection, record.object_key)["id"])
    connection.execute(
        "DELETE FROM archive_video_frames WHERE archive_video_id = ?", (video_id,)
    )
    connection.executemany(
        """
        INSERT INTO archive_video_frames (
            archive_video_id, frame_index, timestamp, phash, dhash, whash,
            visual_embedding_json, fingerprint_spec_version,
            fingerprint_schema_version, normalization_version,
            algorithm_metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ((video_id, f.frame_index, f.timestamp, f.phash, f.dhash, f.whash,
          f.visual_embedding_json, f.fingerprint_spec_version,
          f.fingerprint_schema_version or f.fingerprint_spec_version,
          f.normalization_version, f.algorithm_metadata_json) for f in frames),
    )
    for row in connection.execute(
        "SELECT id, phash, dhash, whash FROM archive_video_frames WHERE archive_video_id = ?",
        (video_id,),
    ):
        replace_hash_bands(
            connection,
            "archive_video_frame",
            int(row["id"]),
            {"phash": row["phash"], "dhash": row["dhash"], "whash": row["whash"]},
        )
    return video_id


def get_indexed_archive_videos(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT * FROM archive_videos
        WHERE LOWER(status) = 'indexed'
          AND fingerprint_upgrade_status = 'complete'
        ORDER BY id
        """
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
    fatal_error: str | None = None,
    scan_complete: bool = False,
) -> None:
    connection.execute(
        """
        UPDATE video_index_runs SET finished_at = ?, interrupted = ?,
            objects_scanned = ?, total_seen = ?, indexed = ?,
            skipped_unchanged = ?, errors = ?, bytes_processed = ?,
            decode_seconds = ?, elapsed_seconds = ?, fatal_error = ?,
            scan_complete = ? WHERE id = ?
        """,
        (finished_at, int(interrupted), objects_scanned, total_seen, indexed,
         skipped_unchanged, errors, bytes_processed, decode_seconds,
         elapsed_seconds, fatal_error, int(scan_complete), run_id),
    )


def get_latest_video_index_run(connection: sqlite3.Connection) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM video_index_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
