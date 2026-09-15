# Telegram Check Tool

An independent Python project for building a persistent image/video fingerprint
index and comparing user-supplied references with media stored in Backblaze B2.

## Current scope

The current offline version provides:

- environment-based configuration
- portable `pathlib` directory handling
- safe creation of local working directories
- exact SHA-256 hashing from original image bytes
- EXIF-aware pHash and dHash calculation using an in-memory normalized image
- persistent SQLite indexing at `data/media_index.db`
- safe re-indexing and corrupt-image isolation
- hash-only image reference import from `image_hashes.txt`
- FFmpeg/ffprobe video metadata and deterministic sampled-frame fingerprints
- exact-video, ordered perceptual-video, and image-hash-in-video matching
- `status`, `hash-references`, `reference-stats`, `match`, and report-export commands
- provider-independent exact and perceptual image comparison
- bounded read-only B2 connection testing
- resumable, read-only B2 image indexing with bounded concurrency
- detailed match, channel-summary, and totals-only report generation
- a Docker-based Render Background Worker that runs once and then idles
- offline configuration, hashing, indexing, matching, reporting, and CLI tests

Supported image formats are `.jpg`, `.jpeg`, `.png`, `.webp`, and `.bmp`;
supported video formats are `.mp4`, `.mov`, `.mkv`, and `.webm`. The tool never
connects to Telegram. B2 is accessed only by explicit indexing/test commands or
`RUN_MODE=full`, using read/list operations; matching and report export are local.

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

## Hash-only image references and reference videos

Place the block-formatted `image_hashes.txt` in `REFERENCE_DIR` and import it
without requiring any original image files:

```bash
python -m app.main import-hash-references
```

The importer validates every block independently, normalizes the four supplied
64-bit perceptual hashes, and updates records by a deterministic source/filename
identity. These references have no SHA-256 value, so their results are always
perceptual candidates.

Index local `.mp4`, `.mov`, `.mkv`, and `.webm` reference files with:

```bash
python -m app.main index-reference-videos
```

Each video keeps its original-file SHA-256, FFmpeg metadata, and pHash/dHash/wHash
fingerprints sampled by FFmpeg. `VIDEO_FRAME_INTERVAL_SEC=0.25` is the default;
unchanged videos at the same interval skip decoding on later runs.

## Offline matching

The primary customer-case input is the generator-produced
`reference_fingerprints.json`; original reference media is not required:

```bash
python -m app.main import-fingerprint-package reference_fingerprints.json
python -m app.main cases
python -m app.main match-case CASE_001
```

Every distinct package import receives a persistent `CASE_NNN` record containing
the package filename, exact package SHA-256, import time, active state, and image
and video reference counts. Identical re-imports resume the same case. A changed
package uploaded at the same path creates a new case without deleting the old
one. Cases can be retained but excluded from searching with
`deactivate-case CASE_001`, then restored with `activate-case CASE_001`.

Package import validates schema/normalization/algorithm metadata, exact hash
lengths and lowercase hexadecimal serialization, privacy labels, and ordered
video-frame structure. Embeddings are optional. Incompatible packages are
rejected before any production B2 indexing or searching.

The package's human-readable `hash_library_versions.ffmpeg` runtime/build string
is diagnostic metadata and may differ between generator and checker platforms.
Such a difference is logged as a warning and does not reject an otherwise
compatible package. The declared video sampling contract, pinned
fingerprint-affecting library versions, and canonical image/video self-test
remain mandatory compatibility gates.

Customer-case results use `EXACT_FILE_MATCH` only for identical image SHA-256
bytes and `EXACT_VIDEO_MATCH` only for identical video SHA-256 bytes. Perceptual
image results are `VERY_STRONG_VISUAL_MATCH`, `STRONG_VISUAL_MATCH`,
`CROPPED_OR_EDITED_MATCH`, `IMAGE_FOUND_IN_VIDEO`, or `REVIEW_CANDIDATE`.
Reencoded/clipped videos use `VIDEO_CLIP_MATCH` and require multiple
chronologically ordered frame matches. Hash distances are XOR bit counts, never
hex-character differences.

For every reference lacking a confident match, `reference_summary.csv` reports
the closest pHash/dHash distances, wHash/aHash/crop/video-frame availability,
and `index_coverage_complete`. An incomplete scan is labeled provisional so it
cannot be mistaken for a complete-index `NO_CONFIDENT_MATCH`.

The legacy local-media matcher remains available with `match --legacy` for
offline/internal workflows.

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

The same command also compares hash-only image references with archive images
and indexed archive-video frames, and compares reference videos with archive
videos. Video results are either `EXACT_VIDEO` or `PERCEPTUAL_VIDEO`; perceptual
results require ordered multi-frame evidence and never pass from one isolated
frame.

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
python -m app.main index-b2 --limit 20 --workers 1
```

Preview the same selection without downloading or changing media rows:

```bash
python -m app.main index-b2 --dry-run --limit 20
```

The indexer scans every paginator page under the configured prefix, filters to
supported image extensions, and uses object key, B2 version/ETag identity, and
size for resumability.
Each object is downloaded to a unique temporary file, indexed, committed to
SQLite, and immediately removed. Video and unrelated files are ignored. No B2
write operation is used.

Show statistics for the most recent run:

```bash
python -m app.main index-stats
```

Index a conservative bounded batch of changed B2 videos with one decoder:

```bash
python -m app.main index-b2-videos --limit 10 --workers 1
python -m app.main video-index-stats
```

Video objects use the same read-only pagination and object-key/ETag/size resume
model as images. Downloads use `b2_video_*` temporary files that are deleted
after processing. Frame images are streamed through an FFmpeg raw-video pipe
and are never persisted.

Run the initial historical scan and then poll for new or changed media every ten
minutes:

```bash
python -m app.main continuous-index
python -m app.main continuous-index --limit 20
```

`CONTINUOUS_MODE=true` enables this behavior in the Render worker.
`B2_SCAN_INTERVAL_MINUTES=10`, `IMAGE_WORKERS=1`, and `VIDEO_WORKERS=1` are the
conservative defaults. Each completed cycle is recorded in SQLite and reports
objects discovered, unchanged objects, new images/videos, download volume,
failures, rate, and fingerprint versions.

## Full resumable pipeline

Run every stage in order from a Windows or Linux terminal:

```bash
python -m app.main run-all
```

Use a measured worker count when appropriate:

```bash
python -m app.main run-all --workers 2
```

The command imports `image_hashes.txt`, checkpoints changed image and video
references, initializes the read-only B2 client, resumes eligible image and
video indexes, rebuilds image/video matches, and atomically exports all reports.
Unchanged B2 objects are not downloaded. Re-running safely resumes from the
object-key, B2 version/ETag identity, and size checkpoints stored in SQLite.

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

The Docker image installs Debian's `ffmpeg` package, which supplies both
`ffmpeg` and `ffprobe` for video processing. Video concurrency defaults to one
decoder for a 1-CPU/2-GB worker.

`render.yaml` declares one Starter Background Worker in Virginia, a Docker build,
a 300-second graceful shutdown delay, and a 1 GB persistent disk mounted at
`/var/data`. The supplied Blueprint uses `RUN_MODE=full` and
`CONTINUOUS_MODE=true`, so it resumes the historical index and then polls without
redownloading unchanged objects. Render disk sizes can be increased but not
decreased, so review the size before creating the service if reference files or
temporary objects can exceed that capacity.

The Blueprint maps persistent state as follows:

- `DATA_DIR=/var/data/data` for `media_index.db` and its SQLite WAL files
- `REFERENCE_DIR=/var/data/reference_media` for reference inputs
- `REPORT_DIR=/var/data/RESULTS` for CSV and text reports
- `LOG_DIR=/var/data/logs` for rotating run logs
- `TEMP_DIR=/var/data/temp` for uniquely named temporary downloads

Render prompts for `B2_ENDPOINT_URL`, `B2_KEY_ID`, `B2_APPLICATION_KEY`, and
`B2_BUCKET_NAME` because each is declared with `sync: false`. The non-secret
`B2_ARCHIVE_PREFIX`, thresholds, and `IMAGE_WORKERS` remain editable environment
variables. No credential value belongs in `render.yaml` or the Docker image.

Video settings are exposed as `VIDEO_FRAME_INTERVAL_SEC=0.25`,
`VIDEO_WORKERS=1`, `VIDEO_FRAME_PHASH_MAX=6`,
`VIDEO_MIN_ORDERED_FRAMES=3`, and `VIDEO_MIN_MATCH_RATIO=0.6`.

The production safety gate accepts exactly two values:

- `RUN_MODE=idle` starts successfully and waits without listing, downloading,
  scanning, hashing, or matching any B2 media.
- `RUN_MODE=full` runs/resumes the existing full workflow and returns to the
  existing safe idle state after completion when continuous mode is disabled.
- `RUN_MODE=full` plus `CONTINUOUS_MODE=true` continuously updates only the
  persistent B2 fingerprint index until SIGTERM or Ctrl+C.

When `RUN_MODE` is absent, the worker retains its previous full-run behavior. This
keeps local Windows behavior unchanged. Change the Render environment variable
from `full` to `idle` whenever production B2 processing should be paused, then
deploy or restart the worker.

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

In `RUN_MODE=full`, the worker validates configuration. With
`CONTINUOUS_MODE=true` it completes the historical B2 index and then waits on an
efficient timed event before every incremental rescan; otherwise it runs the
full match/report workflow once and waits without rescanning.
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

## Safety boundary

The application has no Telegram connectivity and never writes to B2. Archive
video bytes are retained only in bounded indexer-owned temporary files, while
sampled frames exist only in the FFmpeg pipe and in-memory hashing step.
