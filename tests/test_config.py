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
    assert config.b2_index_workers == 2
    assert config.run_mode == "full"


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


def test_sqlite_uses_durable_single_worker_settings(tmp_path: Path) -> None:
    from app.database import open_database

    with open_database(tmp_path / "data" / "media_index.db") as connection:
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
