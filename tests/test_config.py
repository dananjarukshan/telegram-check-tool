"""Offline tests for application configuration and local paths."""

from pathlib import Path

import pytest

from app.config import load_config


def test_default_project_configuration(tmp_path: Path) -> None:
    config = load_config(project_root=tmp_path, environ={})

    assert config.project_root == tmp_path.resolve()
    assert config.reference_dir == (tmp_path / "reference_media").resolve()
    assert config.data_dir == (tmp_path / "data").resolve()
    assert config.report_dir == (tmp_path / "reports").resolve()
    assert config.temp_dir == (tmp_path / "temp").resolve()
    assert config.log_dir == (tmp_path / "logs").resolve()
    assert config.database_path == (tmp_path / "data" / "media_index.db").resolve()
    assert config.phash_strong_max == 6
    assert config.phash_review_max == 10
    assert config.b2_index_workers == 1
    assert config.image_workers == 1
    assert config.run_mode == "full"
    assert config.continuous_mode is False
    assert config.b2_scan_interval_minutes == 10.0
    assert config.video_frame_interval_sec == 0.25
    assert config.video_workers == 1
    assert config.video_frame_phash_max == 6
    assert config.video_min_ordered_frames == 3
    assert config.video_min_match_ratio == 0.6
    assert config.match_email_enabled is False
    assert config.match_email_smtp_host is None
    assert config.match_email_smtp_port == 465
    assert config.match_email_smtp_security == "ssl"
    assert config.match_email_to == ()
    assert config.match_email_review_candidates is False
    assert config.match_email_attach_max_mb == 20.0
    assert config.match_email_link_expiry_seconds == 86_400
    assert config.match_email_max_retries == 5


def test_create_directories_is_safe_and_idempotent(tmp_path: Path) -> None:
    config = load_config(project_root=tmp_path, environ={})

    config.create_directories()
    config.create_directories()

    assert all(path.is_dir() for path in config.local_directories)


def test_dotenv_values_are_loaded(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "REFERENCE_DIR=inputs/references\n"
        "DATA_DIR=state\n"
        "REPORT_DIR=output/reports\n"
        "TEMP_DIR=work/temp\n"
        "LOG_DIR=output/logs\n"
        "B2_BUCKET_NAME=example-bucket\n",
        encoding="utf-8",
    )

    config = load_config(project_root=tmp_path, environ={})

    assert config.reference_dir == (tmp_path / "inputs" / "references").resolve()
    assert config.data_dir == (tmp_path / "state").resolve()
    assert config.report_dir == (tmp_path / "output" / "reports").resolve()
    assert config.temp_dir == (tmp_path / "work" / "temp").resolve()
    assert config.log_dir == (tmp_path / "output" / "logs").resolve()
    assert config.b2_bucket_name == "example-bucket"


def test_process_environment_overrides_dotenv(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("DATA_DIR=from-file\n", encoding="utf-8")

    config = load_config(
        project_root=tmp_path,
        environ={"DATA_DIR": "from-environment"},
    )

    assert config.data_dir == (tmp_path / "from-environment").resolve()


def test_missing_b2_configuration_is_safe(tmp_path: Path) -> None:
    config = load_config(project_root=tmp_path, environ={})

    assert config.b2_configured is False
    assert config.b2_endpoint_url is None
    assert config.b2_application_key is None


def test_b2_archive_prefix_is_required(tmp_path: Path) -> None:
    config = load_config(
        project_root=tmp_path,
        environ={
            "B2_ENDPOINT_URL": "https://example.invalid",
            "B2_KEY_ID": "placeholder-id",
            "B2_APPLICATION_KEY": "placeholder-key",
            "B2_BUCKET_NAME": "placeholder-bucket",
        },
    )

    assert config.b2_configured is False
    assert config.b2_archive_prefix is None


def test_relative_and_absolute_paths_use_pathlib(tmp_path: Path) -> None:
    external_temp = tmp_path.parent / f"{tmp_path.name}-external-temp"
    config = load_config(
        project_root=tmp_path,
        environ={
            "REFERENCE_DIR": "nested/reference_media",
            "TEMP_DIR": str(external_temp),
        },
    )

    assert config.reference_dir == (tmp_path / "nested" / "reference_media").resolve()
    assert config.temp_dir == external_temp.resolve()


def test_match_thresholds_load_from_environment(tmp_path: Path) -> None:
    config = load_config(
        project_root=tmp_path,
        environ={"PHASH_STRONG_MAX": "4", "PHASH_REVIEW_MAX": "12"},
    )

    assert config.phash_strong_max == 4
    assert config.phash_review_max == 12


def test_invalid_match_threshold_order_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="PHASH_REVIEW_MAX"):
        load_config(
            project_root=tmp_path,
            environ={"PHASH_STRONG_MAX": "11", "PHASH_REVIEW_MAX": "10"},
        )


def test_b2_worker_count_is_configurable(tmp_path: Path) -> None:
    config = load_config(
        project_root=tmp_path, environ={"B2_INDEX_WORKERS": "4"}
    )

    assert config.b2_index_workers == 4


def test_video_settings_are_configurable(tmp_path: Path) -> None:
    config = load_config(project_root=tmp_path, environ={
        "VIDEO_FRAME_INTERVAL_SEC": "0.25", "VIDEO_WORKERS": "2",
        "VIDEO_FRAME_PHASH_MAX": "5", "VIDEO_MIN_ORDERED_FRAMES": "4",
        "VIDEO_MIN_MATCH_RATIO": "0.75",
    })
    assert config.video_frame_interval_sec == 0.25
    assert config.video_workers == 2
    assert config.video_frame_phash_max == 5
    assert config.video_min_ordered_frames == 4
    assert config.video_min_match_ratio == 0.75


@pytest.mark.parametrize(
    "name,value", (("VIDEO_FRAME_INTERVAL_SEC", "0"), ("VIDEO_WORKERS", "0"),
                    ("VIDEO_MIN_MATCH_RATIO", "1.1"))
)
def test_invalid_video_settings_are_rejected(tmp_path: Path, name: str, value: str) -> None:
    with pytest.raises(ValueError, match=name):
        load_config(project_root=tmp_path, environ={name: value})


@pytest.mark.parametrize("configured, expected", [("idle", "idle"), ("FULL", "full")])
def test_run_mode_is_explicit_and_case_insensitive(
    tmp_path: Path, configured: str, expected: str
) -> None:
    config = load_config(
        project_root=tmp_path,
        environ={"RUN_MODE": configured},
    )

    assert config.run_mode == expected


def test_invalid_run_mode_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="RUN_MODE"):
        load_config(project_root=tmp_path, environ={"RUN_MODE": "unsafe"})


def test_match_email_settings_load_without_exposing_password(
    tmp_path: Path,
) -> None:
    config = load_config(
        project_root=tmp_path,
        environ={
            "MATCH_EMAIL_ENABLED": "true",
            "MATCH_EMAIL_SMTP_HOST": "smtp.gmail.com",
            "MATCH_EMAIL_SMTP_PORT": "587",
            "MATCH_EMAIL_SMTP_SECURITY": "TLS",
            "MATCH_EMAIL_USERNAME": "sender@example.com",
            "MATCH_EMAIL_APP_PASSWORD": "secret-app-password",
            "MATCH_EMAIL_FROM": "Sender <sender@example.com>",
            "MATCH_EMAIL_TO": "First@Example.com, second@example.com",
            "MATCH_EMAIL_REVIEW_CANDIDATES": "true",
            "MATCH_EMAIL_ATTACH_MAX_MB": "15",
            "MATCH_EMAIL_LINK_EXPIRY_SECONDS": "3600",
            "MATCH_EMAIL_MAX_RETRIES": "3",
        },
    )

    assert config.match_email_enabled is True
    assert config.match_email_smtp_security == "starttls"
    assert config.match_email_smtp_port == 587
    assert config.match_email_to == (
        "first@example.com", "second@example.com"
    )
    assert config.match_email_review_candidates is True
    assert config.match_email_attach_max_mb == 15.0
    assert config.match_email_link_expiry_seconds == 3_600
    assert config.match_email_max_retries == 3
    assert "secret-app-password" not in repr(config)


@pytest.mark.parametrize(
    "name,value",
    (
        ("MATCH_EMAIL_SMTP_PORT", "0"),
        ("MATCH_EMAIL_SMTP_SECURITY", "plain"),
        ("MATCH_EMAIL_TO", "not-an-email"),
        ("MATCH_EMAIL_ATTACH_MAX_MB", "0"),
        ("MATCH_EMAIL_LINK_EXPIRY_SECONDS", "0"),
        ("MATCH_EMAIL_MAX_RETRIES", "0"),
    ),
)
def test_invalid_match_email_settings_are_rejected(
    tmp_path: Path, name: str, value: str
) -> None:
    with pytest.raises(ValueError, match=name):
        load_config(project_root=tmp_path, environ={name: value})


def test_sqlite_uses_durable_single_worker_settings(tmp_path: Path) -> None:
    from app.database import open_database

    with open_database(tmp_path / "data" / "media_index.db") as connection:
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
