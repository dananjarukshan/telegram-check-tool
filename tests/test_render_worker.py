"""Offline tests for the long-running Render worker wrapper."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from app.config import AppConfig, load_config
from app.orchestrator import RunAllSummary
from app.render_worker import (
    WorkerConfigurationError,
    cleanup_stale_temporary_media,
    is_render_environment,
    run_render_worker,
    validate_worker_configuration,
    validate_worker_storage,
)


def _render_config(tmp_path: Path) -> tuple[AppConfig, Path]:
    persistent_root = tmp_path / "var-data"
    config = load_config(
        project_root=tmp_path / "project",
        environ={
            "B2_ENDPOINT_URL": "https://example.invalid",
            "B2_KEY_ID": "never-log-key-id",
            "B2_APPLICATION_KEY": "never-log-application-key",
            "B2_BUCKET_NAME": "example-bucket",
            "B2_ARCHIVE_PREFIX": "telegram-media/",
            "DATA_DIR": str(persistent_root / "data"),
            "REFERENCE_DIR": str(persistent_root / "reference_media"),
            "REPORT_DIR": str(persistent_root / "RESULTS"),
            "LOG_DIR": str(persistent_root / "logs"),
            "TEMP_DIR": str(persistent_root / "temp"),
        },
    )
    return config, persistent_root


def _successful_summary() -> RunAllSummary:
    return RunAllSummary(
        reference_index=None,
        b2_index=None,
        matches=None,
        reports=None,
        reference_images=0,
        elapsed_seconds=0.1,
    )


def test_render_environment_detection_is_explicit() -> None:
    assert is_render_environment({"RENDER": "true"}) is True
    assert is_render_environment({"RENDER_SERVICE_ID": "srv-example"}) is True
    assert is_render_environment({}) is False


def test_worker_validation_requires_render_paths_on_persistent_disk(
    tmp_path: Path,
) -> None:
    config, persistent_root = _render_config(tmp_path)

    validate_worker_configuration(config, persistent_root=persistent_root)

    assert all(path.is_dir() for path in config.local_directories)
    assert config.database_path.parent == config.data_dir


def test_idle_storage_validation_does_not_require_b2(tmp_path: Path) -> None:
    persistent_root = tmp_path / "var-data"
    config = load_config(
        project_root=tmp_path / "project",
        environ={
            "RUN_MODE": "idle",
            "DATA_DIR": str(persistent_root / "data"),
            "REFERENCE_DIR": str(persistent_root / "reference_media"),
            "REPORT_DIR": str(persistent_root / "RESULTS"),
            "LOG_DIR": str(persistent_root / "logs"),
            "TEMP_DIR": str(persistent_root / "temp"),
        },
    )

    validate_worker_storage(config, persistent_root=persistent_root)

    assert config.b2_configured is False
    assert all(path.is_dir() for path in config.local_directories)


def test_worker_validation_rejects_ephemeral_render_data_path(tmp_path: Path) -> None:
    config, persistent_root = _render_config(tmp_path)
    config = load_config(
        project_root=tmp_path / "project",
        environ={
            "B2_ENDPOINT_URL": "https://example.invalid",
            "B2_KEY_ID": "placeholder-id",
            "B2_APPLICATION_KEY": "placeholder-key",
            "B2_BUCKET_NAME": "example-bucket",
            "B2_ARCHIVE_PREFIX": "telegram-media/",
            "DATA_DIR": str(tmp_path / "ephemeral-data"),
            "REFERENCE_DIR": str(persistent_root / "reference_media"),
            "REPORT_DIR": str(persistent_root / "RESULTS"),
            "LOG_DIR": str(persistent_root / "logs"),
            "TEMP_DIR": str(persistent_root / "temp"),
        },
    )

    with pytest.raises(WorkerConfigurationError, match="DATA_DIR"):
        validate_worker_configuration(config, persistent_root=persistent_root)

    assert not config.database_path.exists()


def test_stale_cleanup_only_removes_indexer_owned_files(tmp_path: Path) -> None:
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    stale = temp_dir / "b2_image_abcd.png"
    stale_email = temp_dir / "match_email_abcd.mp4"
    unrelated = temp_dir / "keep-me.txt"
    matching_directory = temp_dir / "b2_image_directory"
    stale.write_bytes(b"temporary")
    stale_email.write_bytes(b"temporary email attachment")
    unrelated.write_bytes(b"keep")
    matching_directory.mkdir()

    removed, failures = cleanup_stale_temporary_media(temp_dir)

    assert (removed, failures) == (2, 0)
    assert not stale.exists()
    assert not stale_email.exists()
    assert unrelated.is_file()
    assert matching_directory.is_dir()


def test_completed_worker_runs_pipeline_once_then_idles(
    monkeypatch, tmp_path: Path
) -> None:
    config, persistent_root = _render_config(tmp_path)
    pipeline_calls = []
    idle_calls = []
    output: list[str] = []

    def fake_pipeline(config_argument, **options):
        pipeline_calls.append((config_argument, options))
        return _successful_summary()

    def finish_idle(stop_event) -> None:
        idle_calls.append(stop_event)
        stop_event.set()

    monkeypatch.setattr("app.render_worker._idle_until_shutdown", finish_idle)

    exit_code = run_render_worker(
        config,
        persistent_root=persistent_root,
        pipeline=fake_pipeline,
        output=output.append,
    )

    assert exit_code == 0
    assert len(pipeline_calls) == 1
    assert len(idle_calls) == 1
    assert any(line.startswith("COMPLETED:") for line in output)
    assert any(line.startswith("IDLE:") for line in output)
    assert output[-1] == "Worker shutdown complete."
    log_text = (config.log_dir / "run.log").read_text(encoding="utf-8")
    assert "COMPLETED:" in log_text
    assert "IDLE:" in log_text
    assert "never-log-key-id" not in log_text
    assert "never-log-application-key" not in log_text


def test_idle_mode_never_validates_b2_or_starts_pipeline(
    monkeypatch, tmp_path: Path
) -> None:
    persistent_root = tmp_path / "var-data"
    config = load_config(
        project_root=tmp_path / "project",
        environ={
            "RUN_MODE": "idle",
            "DATA_DIR": str(persistent_root / "data"),
            "REFERENCE_DIR": str(persistent_root / "reference_media"),
            "REPORT_DIR": str(persistent_root / "RESULTS"),
            "LOG_DIR": str(persistent_root / "logs"),
            "TEMP_DIR": str(persistent_root / "temp"),
        },
    )
    pipeline = Mock(side_effect=AssertionError("idle mode must not run the pipeline"))
    b2_validation = Mock(
        side_effect=AssertionError("idle mode must not validate or initialize B2")
    )
    idle_calls = []
    output: list[str] = []

    def finish_idle(stop_event) -> None:
        idle_calls.append(stop_event)
        stop_event.set()

    monkeypatch.setattr("app.render_worker.validate_b2_configuration", b2_validation)
    monkeypatch.setattr("app.render_worker._idle_until_shutdown", finish_idle)

    exit_code = run_render_worker(
        config,
        persistent_root=persistent_root,
        pipeline=pipeline,
        output=output.append,
    )

    assert exit_code == 0
    assert all(path.is_dir() for path in config.local_directories)
    pipeline.assert_not_called()
    b2_validation.assert_not_called()
    assert len(idle_calls) == 1
    ready_message = "Worker ready - RUN_MODE=idle - production processing not started"
    assert ready_message in output
    assert ready_message in (config.log_dir / "run.log").read_text(encoding="utf-8")


def test_interrupted_worker_preserves_checkpoints_and_does_not_idle(
    monkeypatch, tmp_path: Path
) -> None:
    config, persistent_root = _render_config(tmp_path)
    output: list[str] = []

    def interrupted_pipeline(config_argument, **options):
        del config_argument
        options["stop_event"].set()
        return RunAllSummary(
            reference_index=None,
            b2_index=None,
            matches=None,
            reports=None,
            reference_images=0,
            elapsed_seconds=0.1,
            interrupted=True,
        )

    def unexpected_idle(stop_event) -> None:
        del stop_event
        raise AssertionError("an interrupted worker must not enter idle mode")

    monkeypatch.setattr("app.render_worker._idle_until_shutdown", unexpected_idle)

    exit_code = run_render_worker(
        config,
        persistent_root=persistent_root,
        pipeline=interrupted_pipeline,
        output=output.append,
    )

    assert exit_code == 0
    assert any("checkpoints were preserved" in line for line in output)
    assert not any(line.startswith("IDLE:") for line in output)


def test_production_artifacts_use_worker_and_exclude_local_state() -> None:
    project_root = Path(__file__).resolve().parent.parent
    dockerfile = (project_root / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (project_root / ".dockerignore").read_text(encoding="utf-8")
    blueprint = (project_root / "render.yaml").read_text(encoding="utf-8")

    assert dockerfile.startswith("FROM python:3.12-slim-bookworm\n")
    assert 'CMD ["python", "-m", "app.render_worker"]' in dockerfile
    assert "COPY requirements.txt ./" in dockerfile
    assert "COPY app ./app" in dockerfile
    assert "apt-get install --yes --no-install-recommends ffmpeg" in dockerfile
    for excluded in (".env", ".venv", "data", "reference_media", "reports", "logs", "temp"):
        assert excluded in dockerignore.splitlines()

    assert "type: worker" in blueprint
    assert "runtime: docker" in blueprint
    assert "region: virginia" in blueprint
    assert "dockerCommand: python -m app.render_worker" in blueprint
    assert "numInstances: 1" in blueprint
    assert "maxShutdownDelaySeconds: 300" in blueprint
    assert "mountPath: /var/data" in blueprint
    assert "- key: RUN_MODE\n        value: full" in blueprint
    assert "- key: CONTINUOUS_MODE\n        value: \"true\"" in blueprint
    assert "- key: B2_SCAN_INTERVAL_MINUTES\n        value: \"10\"" in blueprint
    assert "- key: IMAGE_WORKERS\n        value: \"1\"" in blueprint
    assert "- key: VIDEO_FRAME_INTERVAL_SEC\n        value: \"0.25\"" in blueprint
    assert "- key: VIDEO_WORKERS\n        value: \"1\"" in blueprint
    for variable_name in (
        "B2_ENDPOINT_URL",
        "B2_KEY_ID",
        "B2_APPLICATION_KEY",
        "B2_BUCKET_NAME",
    ):
        assert f"- key: {variable_name}\n        sync: false" in blueprint
    for directory in (
        "/var/data/data",
        "/var/data/reference_media",
        "/var/data/RESULTS",
        "/var/data/logs",
        "/var/data/temp",
    ):
        assert directory in blueprint
