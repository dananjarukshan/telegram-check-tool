"""Long-running Render Background Worker entry point."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from threading import Event

from app.b2_client import B2Error, validate_b2_configuration
from app.config import AppConfig, load_config
from app.continuous_index import (
    ContinuousCycleSummary,
    ContinuousIndexSummary,
    continuous_index,
)
from app.main import _graceful_shutdown_signals
from app.matcher import MatchThresholds
from app.orchestrator import RunAllSummary, rotating_run_logger, run_all_pipeline


RENDER_PERSISTENT_ROOT = Path("/var/data")
TEMP_FILE_PATTERNS = (
    "b2_image_*",
    "b2_video_*",
    "b2_case_*",
    "match_email_*",
)


class WorkerConfigurationError(ValueError):
    """The worker cannot safely use the selected production configuration."""


def is_render_environment(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether Render's service environment markers are present."""
    values = os.environ if environ is None else environ
    render_flag = values.get("RENDER", "").strip().casefold()
    return render_flag in {"1", "true", "yes"} or bool(
        values.get("RENDER_SERVICE_ID", "").strip()
    )


def _configured_paths(config: AppConfig) -> tuple[tuple[str, Path], ...]:
    return (
        ("DATA_DIR", config.data_dir),
        ("REFERENCE_DIR", config.reference_dir),
        ("REPORT_DIR", config.report_dir),
        ("LOG_DIR", config.log_dir),
        ("TEMP_DIR", config.temp_dir),
    )


def validate_worker_configuration(
    config: AppConfig, *, persistent_root: str | Path | None = None
) -> None:
    """Validate full-mode credentials, thresholds, and persistent storage."""
    validate_b2_configuration(config)
    MatchThresholds(
        phash_strong_max=config.phash_strong_max,
        phash_review_max=config.phash_review_max,
    )
    validate_worker_storage(config, persistent_root=persistent_root)


def validate_worker_storage(
    config: AppConfig, *, persistent_root: str | Path | None = None
) -> None:
    """Create required directories and optionally enforce the Render disk root."""
    if persistent_root is not None:
        root = Path(persistent_root).expanduser().resolve(strict=False)
        for variable_name, directory in _configured_paths(config):
            resolved = directory.resolve(strict=False)
            try:
                resolved.relative_to(root)
            except ValueError as error:
                raise WorkerConfigurationError(
                    f"{variable_name} must be located under {root} on Render"
                ) from error

    config.create_directories()


def cleanup_stale_temporary_media(temp_dir: str | Path) -> tuple[int, int]:
    """Remove only stale temporary files owned by media/email processing."""
    directory = Path(temp_dir)
    directory.mkdir(parents=True, exist_ok=True)
    removed = 0
    failures = 0
    for pattern in TEMP_FILE_PATTERNS:
        for path in directory.glob(pattern):
            if not (path.is_file() or path.is_symlink()):
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                failures += 1
    return removed, failures


def _stdout(message: str) -> None:
    print(message, flush=True)


def _emit_worker_message(
    config: AppConfig, message: str, output: Callable[[str], None]
) -> None:
    output(message)
    with rotating_run_logger(config.log_dir) as logger:
        logger.info(message)


def _idle_until_shutdown(stop_event: Event) -> None:
    """Block efficiently until a process signal requests shutdown."""
    stop_event.wait()


def run_render_worker(
    config: AppConfig,
    *,
    stop_event: Event | None = None,
    persistent_root: str | Path | None = None,
    pipeline: Callable[..., RunAllSummary] = run_all_pipeline,
    continuous_runner: Callable[..., ContinuousIndexSummary] = continuous_index,
    output: Callable[[str], None] = _stdout,
) -> int:
    """Idle safely or run/resume one workload according to ``RUN_MODE``."""
    shutdown_event = stop_event or Event()

    try:
        if config.run_mode == "idle":
            validate_worker_storage(config, persistent_root=persistent_root)
        else:
            validate_worker_configuration(config, persistent_root=persistent_root)
    except (B2Error, OSError, ValueError) as error:
        output(f"Worker configuration validation failed: {error}")
        return 2

    _emit_worker_message(
        config,
        f"Render worker configuration validated (RUN_MODE={config.run_mode}).",
        output,
    )
    for variable_name, directory in _configured_paths(config):
        _emit_worker_message(config, f"{variable_name}: {directory}", output)
    _emit_worker_message(config, f"SQLite database: {config.database_path}", output)

    removed, cleanup_failures = cleanup_stale_temporary_media(config.temp_dir)
    if removed or cleanup_failures:
        _emit_worker_message(
            config,
            "Startup temporary-media cleanup: "
            f"removed={removed}, failures={cleanup_failures}",
            output,
        )

    if config.run_mode == "idle":
        _emit_worker_message(
            config,
            "Worker ready - RUN_MODE=idle - production processing not started",
            output,
        )
        if not shutdown_event.is_set():
            _idle_until_shutdown(shutdown_event)
        _emit_worker_message(config, "Worker shutdown complete.", output)
        return 0

    if config.continuous_mode:
        _emit_worker_message(
            config,
            "Continuous B2 index enabled: "
            f"interval={config.b2_scan_interval_minutes:g} minutes, "
            f"image_workers={config.image_workers}, "
            f"video_workers={config.video_workers}",
            output,
        )

        def report_cycle(cycle: ContinuousCycleSummary) -> None:
            _emit_worker_message(
                config,
                "Continuous index cycle complete: "
                f"cycle={cycle.cycle_number}, "
                f"objects_discovered={cycle.objects_discovered}, "
                f"objects_already_indexed={cycle.objects_already_indexed}, "
                f"new_images={cycle.new_images_indexed}, "
                f"new_videos={cycle.new_videos_indexed}, "
                f"case_packages_imported={0 if cycle.case_inbox is None else cycle.case_inbox.imported_packages}, "
                f"active_cases_processed={len(cycle.case_processing)}, "
                f"emails_attempted={cycle.email_delivery.attempted}, "
                f"emails_sent={cycle.email_delivery.sent}, "
                f"email_retryable_failures={cycle.email_delivery.retryable_failures}, "
                f"email_permanent_failures={cycle.email_delivery.permanent_failures}, "
                f"gb_downloaded={cycle.gigabytes_downloaded:.6f}, "
                f"failures={cycle.failures}, "
                f"rate={cycle.objects_per_second:.2f}/sec",
                output,
            )

        try:
            continuous_summary = continuous_runner(
                config,
                stop_event=shutdown_event,
                cycle_callback=report_cycle,
            )
        except KeyboardInterrupt:
            shutdown_event.set()
            _emit_worker_message(
                config,
                "Shutdown requested; committed index checkpoints were preserved.",
                output,
            )
            return 0
        except Exception:
            _emit_worker_message(
                config,
                "FAILED: unexpected continuous index error; credentials were not displayed.",
                output,
            )
            return 1
        finally:
            removed, cleanup_failures = cleanup_stale_temporary_media(config.temp_dir)
            if removed or cleanup_failures:
                _emit_worker_message(
                    config,
                    "Shutdown temporary-media cleanup: "
                    f"removed={removed}, failures={cleanup_failures}",
                    output,
                )
        if continuous_summary.fatal_error is not None:
            _emit_worker_message(
                config,
                f"FAILED: {continuous_summary.fatal_error}",
                output,
            )
            return 1
        _emit_worker_message(config, "Worker shutdown complete.", output)
        return 0

    try:
        summary = pipeline(
            config,
            stop_event=shutdown_event,
            output=output,
        )
    except KeyboardInterrupt:
        shutdown_event.set()
        _emit_worker_message(
            config,
            "Shutdown requested; committed checkpoints were preserved.",
            output,
        )
        return 0
    except Exception:
        _emit_worker_message(
            config,
            "FAILED: unexpected local worker error; credentials were not displayed.",
            output,
        )
        return 1
    finally:
        removed, cleanup_failures = cleanup_stale_temporary_media(config.temp_dir)
        if removed or cleanup_failures:
            _emit_worker_message(
                config,
                "Shutdown temporary-media cleanup: "
                f"removed={removed}, failures={cleanup_failures}",
                output,
            )

    if summary.interrupted:
        _emit_worker_message(
            config,
            "Shutdown requested; the workflow stopped safely and checkpoints were preserved.",
            output,
        )
        return 0
    if summary.fatal_error is not None:
        _emit_worker_message(config, f"FAILED: {summary.fatal_error}", output)
        return 1

    _emit_worker_message(
        config,
        "COMPLETED: the current workload finished successfully.",
        output,
    )
    if shutdown_event.is_set():
        _emit_worker_message(config, "Worker shutdown complete.", output)
        return 0

    _emit_worker_message(
        config,
        "IDLE: B2 will not be rescanned; waiting efficiently for SIGTERM.",
        output,
    )
    _idle_until_shutdown(shutdown_event)
    _emit_worker_message(config, "Worker shutdown complete.", output)
    return 0


def main() -> int:
    """Load production configuration and run with cooperative signal handling."""
    try:
        config = load_config()
    except ValueError as error:
        _stdout(f"Worker configuration validation failed: {error}")
        return 2

    stop_event = Event()
    persistent_root = RENDER_PERSISTENT_ROOT if is_render_environment() else None
    try:
        with _graceful_shutdown_signals(stop_event):
            return run_render_worker(
                config,
                stop_event=stop_event,
                persistent_root=persistent_root,
            )
    except KeyboardInterrupt:
        stop_event.set()
        _stdout("Worker shutdown complete.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
