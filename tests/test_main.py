"""Offline tests for the command-line foundation."""

import signal
from pathlib import Path
from threading import Event

from PIL import Image

from app.b2_indexer import B2IndexSummary
from app.config import load_config
from app.database import finish_index_run, open_database, start_index_run
from app.email_notifications import EmailDeliverySummary
from app.main import _graceful_shutdown_signals, main, print_status
from app.matcher import MatchRunSummary
from app.orchestrator import RunAllSummary


def test_status_handles_missing_b2_configuration(
    tmp_path: Path, capsys
) -> None:
    config = load_config(project_root=tmp_path, environ={})

    print_status(config)

    output = capsys.readouterr().out
    assert "Telegram Check Tool" in output
    assert "Configuration: OK" in output
    assert f"Reference directory: {config.reference_dir}" in output
    assert f"Data directory: {config.data_dir}" in output
    assert f"Reports directory: {config.report_dir}" in output
    assert "B2 configured: No" in output
    assert "credential" not in output.lower()
    assert all(path.is_dir() for path in config.local_directories)


def test_main_status_does_not_require_b2(monkeypatch, tmp_path: Path, capsys) -> None:
    config = load_config(project_root=tmp_path, environ={})
    monkeypatch.setattr("app.main.load_config", lambda: config)

    assert main(["status"]) == 0
    assert "B2 configured: No" in capsys.readouterr().out


def test_email_cli_commands_are_offline_and_report_counts(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    config = load_config(project_root=tmp_path, environ={})
    monkeypatch.setattr("app.main.load_config", lambda: config)
    monkeypatch.setattr("app.main.send_test_email", lambda configured: 1)
    monkeypatch.setattr(
        "app.main.process_email_outbox",
        lambda configured, **options: EmailDeliverySummary(
            attempted=2, sent=1, retryable_failures=1
        ),
    )

    assert main(["email-test"]) == 0
    assert "accepted by SMTP provider: 1" in capsys.readouterr().out

    assert main(["email-status"]) == 0
    status_output = capsys.readouterr().out
    assert "Pending: 0" in status_output
    assert "Sent: 0" in status_output
    assert "Retryable failures: 0" in status_output
    assert "Permanent failures: 0" in status_output

    assert main(["retry-emails"]) == 1
    retry_output = capsys.readouterr().out
    assert "Attempted: 2" in retry_output
    assert "Sent: 1" in retry_output
    assert "Retryable failures: 1" in retry_output


def test_hash_references_and_stats_commands(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    config = load_config(project_root=tmp_path, environ={})
    config.reference_dir.mkdir()
    Image.new("RGB", (32, 24), "green").save(config.reference_dir / "sample.png")
    monkeypatch.setattr("app.main.load_config", lambda: config)

    assert main(["hash-references"]) == 0
    first_output = capsys.readouterr().out
    assert "Reference images found: 1" in first_output
    assert "Successfully indexed: 1" in first_output
    assert "Skipped unchanged: 0" in first_output
    assert "Failed: 0" in first_output

    assert main(["hash-references"]) == 0
    second_output = capsys.readouterr().out
    assert "Successfully indexed: 0" in second_output
    assert "Skipped unchanged: 1" in second_output

    assert main(["reference-stats"]) == 0
    stats_output = capsys.readouterr().out
    assert "Indexed images: 1" in stats_output
    assert "PNG: 1" in stats_output


def test_match_command_handles_missing_archive_media(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    config = load_config(project_root=tmp_path, environ={})
    monkeypatch.setattr("app.main.load_config", lambda: config)

    assert main(["match"]) == 0
    assert capsys.readouterr().out.strip() == "No indexed archive media available."


def test_match_command_passes_threshold_overrides(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    config = load_config(project_root=tmp_path, environ={})
    captured = {}

    def fake_match(database_path, thresholds):
        captured["database_path"] = database_path
        captured["thresholds"] = thresholds
        return MatchRunSummary(1, 1, 1, 0, 1, 0)

    monkeypatch.setattr("app.main.load_config", lambda: config)
    monkeypatch.setattr("app.main.match_database", fake_match)

    assert main(
        ["match", "--phash-strong-max", "4", "--phash-review-max", "8"]
    ) == 0
    output = capsys.readouterr().out
    assert captured["database_path"] == config.database_path
    assert captured["thresholds"].phash_strong_max == 4
    assert captured["thresholds"].phash_review_max == 8
    assert "Strong perceptual candidates: 1" in output


def test_match_command_rejects_reversed_thresholds(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    config = load_config(project_root=tmp_path, environ={})
    monkeypatch.setattr("app.main.load_config", lambda: config)

    assert main(
        ["match", "--phash-strong-max", "11", "--phash-review-max", "10"]
    ) == 2
    assert "Matching configuration error" in capsys.readouterr().out


def test_export_reports_command_creates_all_outputs(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    config = load_config(project_root=tmp_path, environ={})
    monkeypatch.setattr("app.main.load_config", lambda: config)

    assert main(["export-reports"]) == 0
    output = capsys.readouterr().out
    assert "Total matches exported: 0" in output
    assert (config.report_dir / "matches_detailed.csv").is_file()
    assert (config.report_dir / "channel_summary.csv").is_file()
    assert (config.report_dir / "run_summary.txt").is_file()


def test_run_all_cli_passes_worker_override(monkeypatch, tmp_path: Path) -> None:
    config = load_config(project_root=tmp_path, environ={})
    captured = {}

    def fake_run_all(config_argument, **options):
        captured["config"] = config_argument
        captured.update(options)
        return RunAllSummary(
            reference_index=None,
            b2_index=None,
            matches=None,
            reports=None,
            reference_images=0,
            elapsed_seconds=0.1,
        )

    monkeypatch.setattr("app.main.load_config", lambda: config)
    monkeypatch.setattr("app.main.run_all_pipeline", fake_run_all)

    assert main(["run-all", "--workers", "4"]) == 0
    assert captured["config"] is config
    assert captured["workers"] == 4
    assert isinstance(captured["stop_event"], Event)


def test_run_all_translates_sigterm_to_stop_event(monkeypatch) -> None:
    stop_event = Event()
    installed_handlers = {}
    original_handler = object()

    monkeypatch.setattr(signal, "getsignal", lambda signal_value: original_handler)
    monkeypatch.setattr(
        signal,
        "signal",
        lambda signal_value, handler: installed_handlers.__setitem__(
            signal_value, handler
        ),
    )

    with _graceful_shutdown_signals(stop_event):
        installed_handlers[signal.SIGTERM](signal.SIGTERM, None)
        assert stop_event.is_set()

    assert installed_handlers[signal.SIGTERM] is original_handler


def test_index_b2_cli_passes_limit_workers_and_dry_run(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    config = load_config(project_root=tmp_path, environ={})
    captured = {}

    def fake_index(config_argument, **options):
        captured.update(options)
        return B2IndexSummary(
            run_id=1,
            total_seen=0,
            indexed=0,
            skipped_unchanged=0,
            errors=0,
            bytes_processed=0,
            elapsed_seconds=0.5,
            dry_run=True,
            interrupted=False,
            would_process=(),
        )

    monkeypatch.setattr("app.main.load_config", lambda: config)
    monkeypatch.setattr("app.main.index_b2_images", fake_index)

    assert main(["index-b2", "--dry-run", "--limit", "20", "--workers", "2"]) == 0
    output = capsys.readouterr().out
    assert captured == {"limit": 20, "workers": 2, "dry_run": True}
    assert "Would process images: 0" in output
    assert "Total image objects seen: 0" in output


def test_index_stats_shows_latest_persisted_run(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    config = load_config(project_root=tmp_path, environ={})
    with open_database(config.database_path) as connection:
        run_id = start_index_run(
            connection, started_at="2026-01-01T00:00:00+00:00", dry_run=False
        )
        finish_index_run(
            connection,
            run_id=run_id,
            finished_at="2026-01-01T00:00:02+00:00",
            interrupted=False,
            total_seen=5,
            indexed=2,
            skipped_unchanged=2,
            errors=1,
            bytes_processed=500,
            elapsed_seconds=2.0,
        )
    monkeypatch.setattr("app.main.load_config", lambda: config)

    assert main(["index-stats"]) == 0
    output = capsys.readouterr().out
    assert "Total image objects seen: 5" in output
    assert "Indexed: 2" in output
    assert "Skipped unchanged: 2" in output
    assert "Errors: 1" in output
    assert "Bytes processed: 500" in output
    assert "Images/sec: 1.00" in output
