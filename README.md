# Telegram Check Tool

An independent, image-only Python project for building a persistent hash index and
comparing user-supplied reference images with media stored in Backblaze B2.

## Current scope

The current offline version provides:

- environment-based configuration
- portable `pathlib` directory handling
- safe creation of local working directories
- exact SHA-256 hashing from original image bytes
- EXIF-aware pHash and dHash calculation using an in-memory normalized image
- persistent SQLite indexing at `data/media_index.db`
- safe re-indexing and corrupt-image isolation
- `status`, `hash-references`, `reference-stats`, `match`, and report-export commands
- provider-independent exact and perceptual image comparison
- bounded read-only B2 connection testing
- resumable, read-only B2 image indexing with bounded concurrency
- detailed match, channel-summary, and totals-only report generation
- a Docker-based Render Background Worker that runs once and then idles
- offline configuration, hashing, indexing, matching, reporting, and CLI tests

Supported reference formats are `.jpg`, `.jpeg`, `.png`, `.webp`, and `.bmp`.
The tool never connects to Telegram and does not process video frames. B2 is
accessed only by explicit `b2-test` or `index-b2` commands, using read/list
operations; matching and report export are entirely local.

## Setup

Create and activate a virtual environment, then install the dependencies:

```bash
python -m venv .venv
python -m pip install -r requirements.txt
```

On Windows PowerShell, activate the environment with:

```powershell
.\.venv\Scripts\Activate.ps1
```

On Ubuntu or other Linux systems, use:

```bash
source .venv/bin/activate
```

Copy `.env.example` to `.env` only when you want to override the defaults. B2
credentials are optional at this stage and must never be committed.

## Status command

From the project root, run:

```bash
python -m app.main status
```

The command creates the configured local directories if they do not exist and
prints whether the required B2 settings are present. It never attempts a network
connection.

## Reference image hashing

Place images in `reference_media/` (subdirectories are supported), then run:

```bash
python -m app.main hash-references
```

The command hashes changed images and stores their relative paths, metadata,
SHA-256, pHash, and dHash values in `data/media_index.db`. SHA-256 is calculated
from original bytes. EXIF orientation and RGB conversion are applied only to an
in-memory copy for perceptual hashes; source files are never modified.

Run the same command again to skip unchanged files. Corrupt supported files are
reported individually without stopping the rest of the batch.

View aggregate index statistics with:

```bash
python -m app.main reference-stats
```

## Offline matching

Run the local reference-to-archive comparison with:

```bash
python -m app.main match
```

Optionally override the configured pHash boundaries for one run:

```bash
python -m app.main match --phash-strong-max 6 --phash-review-max 10
```

Exact SHA-256 equality is classified as `EXACT`. Otherwise, pHash Hamming
distance is compared with the configurable `PHASH_STRONG_MAX` and
`PHASH_REVIEW_MAX` boundaries. dHash distance is stored as supporting data. Raw
distances are not presented as universal percentage confidence values. Running
the command again rebuilds the derived match set without duplicating rows and
does not rescan B2.

Export the currently stored matches with:

```bash
python -m app.main export-reports
```

This creates `reports/matches_detailed.csv`, `reports/channel_summary.csv`, and
`reports/run_summary.txt`. Reports are written through temporary files and then
replaced, so an incomplete write does not leave a partially updated report.

## Read-only B2 connection test

After configuring the local `.env`, test the known bucket and archive prefix:

```bash
python -m app.main b2-test
```

This command uses only `list_objects_v2`, displays at most five object keys and
sizes, and does not download or modify any object. Credentials and authorization
headers are never printed. Automated tests always use mocked clients.

## B2 image indexing

Index a bounded number of changed or previously unindexed archive images:

```bash
python -m app.main index-b2 --limit 20 --workers 2
```

Preview the same selection without downloading or changing media rows:

```bash
python -m app.main index-b2 --dry-run --limit 20
```

The indexer scans every paginator page under the configured prefix, filters to
supported image extensions, and uses object key, ETag, and size for resumability.
Each object is downloaded to a unique temporary file, indexed, committed to
SQLite, and immediately removed. Video and unrelated files are ignored. No B2
write operation is used.

Show statistics for the most recent run:

```bash
python -m app.main index-stats
```

## Full resumable pipeline

Run every stage in order from a Windows or Linux terminal:

```bash
python -m app.main run-all
```

Use a measured worker count when appropriate:

```bash
python -m app.main run-all --workers 2
```

The command validates configuration, checkpoints changed references, initializes
the read-only B2 client, scans and indexes eligible images, matches the complete
local indexes, and atomically exports all reports. Unchanged B2 objects are not
downloaded. Re-running the command safely resumes from the object-key, ETag, and
size checkpoints already stored in SQLite.

Live credential-free counters are printed and written to `logs/run.log`. The log
rotates at 5 MiB and retains three backups. Ctrl+C and SIGTERM request a
cooperative shutdown: currently running downloads are allowed to clean up where
practical, temporary files are removed, SQLite connections are closed, and every
already-committed image remains available to the next run.

SQLite uses WAL journaling, full synchronous durability, foreign-key enforcement,
and a 30-second busy timeout. The deployment remains limited to one service
instance because its SQLite database lives on one attached disk.

## Render Background Worker deployment

The production container uses Python 3.12 on Debian Bookworm and starts with:

```bash
python -m app.render_worker
```

The current project has no video download or frame-extraction implementation, so
FFmpeg is intentionally not installed in the image. Video objects remain ignored,
as they are locally. Add FFmpeg only when a real video-processing path is added.

`render.yaml` declares one Starter Background Worker in Virginia, a Docker build,
a 300-second graceful shutdown delay, and a 1 GB persistent disk mounted at
`/var/data`. It defaults to `RUN_MODE=idle`, so the first deployment creates and
checks persistent directories, writes a readiness message, and waits without any
B2 access or matching. Render disk sizes can be increased but not decreased, so
review the size before creating the service if reference files or temporary
objects can exceed that capacity.

The Blueprint maps persistent state as follows:

- `DATA_DIR=/var/data/data` for `media_index.db` and its SQLite WAL files
- `REFERENCE_DIR=/var/data/reference_media` for reference inputs
- `REPORT_DIR=/var/data/RESULTS` for CSV and text reports
- `LOG_DIR=/var/data/logs` for rotating run logs
- `TEMP_DIR=/var/data/temp` for uniquely named temporary downloads

Render prompts for `B2_ENDPOINT_URL`, `B2_KEY_ID`, `B2_APPLICATION_KEY`, and
`B2_BUCKET_NAME` because each is declared with `sync: false`. The non-secret
`B2_ARCHIVE_PREFIX`, thresholds, and `B2_INDEX_WORKERS` remain editable environment
variables. No credential value belongs in `render.yaml` or the Docker image.

The production safety gate accepts exactly two values:

- `RUN_MODE=idle` starts successfully and waits without listing, downloading,
  scanning, hashing, or matching any B2 media.
- `RUN_MODE=full` runs/resumes the existing full workflow and returns to the
  existing safe idle state after completion.

When `RUN_MODE` is absent, the worker retains its previous full-run behavior. This
keeps local Windows behavior unchanged. Change the Render environment variable
from `idle` to `full` only when production processing should begin, then deploy or
restart the worker.

Before the full deployment, place any required reference images in the persistent
`REFERENCE_DIR` and perform the bounded, read-only connection check from a trusted
environment with the same B2 settings:

```bash
python -m app.main b2-test
```

For the full production run, use the Docker/Render command:

```bash
python -m app.render_worker
```

In `RUN_MODE=full`, the worker validates configuration, runs or resumes the
existing full workflow once, emits `COMPLETED`, and waits on an efficient event
without rescanning B2.
SIGTERM sets the same cooperative stop event used by the CLI. Completed object
rows are committed individually, incomplete match rebuilds roll back, temporary
downloads are removed, and the next start skips unchanged object-key/ETag/size
checkpoints. On Render, startup validation refuses to use any configured state
directory outside `/var/data`; local Windows defaults remain unchanged.

## Tests

Run the offline test suite with:

```bash
python -m pytest
```

The activated virtual environment also supports the shorter form:

```bash
pytest -q
```

## Image-only boundary

The current pipeline is image-only. Telegram connectivity, video downloads, and
video-frame analysis remain intentionally unimplemented.
