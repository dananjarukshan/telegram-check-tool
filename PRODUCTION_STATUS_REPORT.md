# Production Status Report

Audit date: 2026-09-15 (Asia/Colombo)

Scope: the complete checked-out telegram-check-tool repository at the commit below, including application modules, Docker and Render configuration, database migrations, CLI registration, compatibility specification, and the complete automated test suite. No production B2 request was made. Tests used local synthetic fixtures and mocked B2 clients.

## Executive status

The service is configured as a single Render background worker with a persistent disk. The checked-in production configuration starts the worker in full, continuous mode, polls the customer-case inbox, incrementally indexes image and video objects, matches all active cases, exports results locally and to B2, then waits ten minutes before the next cycle.

Fingerprint algorithms have complete image and video coverage under ReferenceFingerprintGenerator schema 1.2.0. The canonical self-test passes all nine checks. The full automated suite passes all 126 tests. Human-readable FFmpeg build text is diagnostic only; schema, normalization, algorithm metadata, deterministic vectors, frame sampling, and frame hashes remain compatibility-critical.

## 1. Current git commit/version

- Branch: main
- Commit: f6133f80ab0e9deb410d031a5604661926a0a6fd
- Short revision / git describe: f6133f8
- Commit date: 2026-09-15T09:45:07+05:30
- Commit subject: Fix cross-platform fingerprint package compatibility
- Application version: 0.5.0
- Source worktree state at the start of the audit: clean
- This report is the only file created by this audit; application code and configuration were not changed.

## 2. Docker CMD / Render entry point

The Docker image is based on python:3.12-slim-bookworm and installs Debian's ffmpeg package. Both startup declarations resolve to the same command:

    Dockerfile CMD:  python -m app.render_worker
    render.yaml:     python -m app.render_worker

Render service shape:

- Type: background worker
- Runtime: Docker
- Region: Virginia
- Plan: starter
- Instances: 1
- Docker context: repository root
- Dockerfile: ./Dockerfile
- Maximum shutdown delay: 300 seconds
- Persistent disk: telegram-check-data, mounted at /var/data, size 1 GB

The operational entry point is app.render_worker, not app.main run-all and not a web server.

## 3. RUN_MODE=idle behavior

The worker loads configuration, applies the Render persistent-path safety check, creates the configured directories, configures the rotating run log, and removes only stale worker temporary files matching b2_image_*, b2_video_*, or b2_case_* in TEMP_DIR.

In idle mode it then:

- reports that production processing has not started;
- does not validate B2 credentials;
- does not construct a B2 client;
- does not list, download, upload, copy, index, or match B2 data;
- does not initialize the processing pipeline;
- ignores CONTINUOUS_MODE for processing purposes;
- waits efficiently for SIGINT or SIGTERM and exits cleanly with status 0.

Idle is therefore a safe deployment/diagnostic mode, but it performs no useful indexing or matching.

## 4. RUN_MODE=full behavior

Full mode validates the complete B2 configuration, image thresholds, video thresholds, and persistent paths before processing.

With CONTINUOUS_MODE=true, it enters the continuous workflow documented in sections 5, 6, and 7.

With CONTINUOUS_MODE=false, it runs the one-shot all-pipeline workflow exactly once:

1. Validate B2 configuration and, when configured, the local reference package.
2. Import hash-only reference images from image_hashes.txt.
3. Fingerprint local reference images.
4. Fingerprint local reference videos.
5. Create the B2 client.
6. Index B2 archive images.
7. Index B2 archive videos.
8. Poll the customer-case inbox.
9. Process all active customer cases.
10. Run the legacy/local-reference image matcher.
11. Run hash-only image, image-in-video, and reference-video matching.
12. Import and match the configured local ReferenceFingerprintGenerator package, if present.
13. Export the legacy aggregate reports.

After a successful non-continuous run, the Render worker remains alive waiting for a shutdown signal. It does not rescan B2. A fatal error returns status 1. A cooperative shutdown/interruption preserves completed commits and returns status 0.

## 5. CONTINUOUS_MODE behavior

Continuous mode first validates the local fingerprint runtime. If the default reference_fingerprints.json exists, it is also loaded and compatibility-validated.

Each cycle performs these operations in order:

1. Poll B2_CASE_INBOX_PREFIX for customer packages.
2. Scan/index archive images under B2_ARCHIVE_PREFIX.
3. If image indexing succeeded, scan/index archive videos under the same prefix.
4. If video indexing succeeded, process every active customer case.
5. Persist a continuous_index_cycles database row with cycle counts, schema version, normalization version, and algorithm metadata.
6. Log the cycle summary.
7. Wait B2_SCAN_INTERVAL_MINUTES × 60 seconds, interruptibly, and repeat.

Case polling occurs before archive indexing. A newly imported case is first checked against the archive rows already in SQLite; the active-case pass later in that same cycle also checks media newly indexed by the image/video passes.

The first successful cycle over an empty database is the historical scan. Later cycles still list the complete configured prefix, but unchanged objects are rejected by metadata before HEAD/download/fingerprinting.

Continuous Render mode intentionally does not invoke the one-shot run-all orchestrator. Consequently, it does not automatically rescan local REFERENCE_DIR images/videos, import image_hashes.txt, rebuild legacy global match tables, or export the legacy root reports. It is the customer-case continuous workflow.

## 6. Exact historical B2 indexing workflow

Image and video indexers independently paginate list_objects_v2 across the complete B2_ARCHIVE_PREFIX. The image pass accepts .jpg, .jpeg, .png, .webp, and .bmp. The video pass accepts .mp4, .mov, .mkv, and .webm. Unsupported objects are ignored. Since the passes are separate, the archive prefix is listed once for images and again for videos during every complete cycle.

For each supported object, the indexer compares the listing metadata with the existing SQLite row. A row is reusable only when all applicable conditions match:

- prior status is indexed;
- object size matches;
- source identity matches, preferring version ID, then normalized ETag, then last-modified time;
- fingerprint schema version matches;
- normalization version matches;
- algorithm metadata matches;
- fingerprint upgrade status is complete;
- for video, the configured frame interval also matches.

New, changed, errored, legacy, or incomplete objects become work candidates. A CLI --limit limits eligible changed/new work, not unchanged skips.

For each non-dry-run candidate, a bounded worker pool:

1. Performs a best-effort HEAD request to obtain Telegram/source metadata. HEAD failure alone does not prevent fingerprinting.
2. Downloads the object into a unique file in TEMP_DIR.
3. Calculates the complete fingerprint record.
4. Upserts the archive row and, for video, its frame rows.
5. Commits that completed object independently.
6. Deletes the temporary download in a finally path.

Image indexing records exact SHA-256, normalized dimensions/format, all configured perceptual hashes, crop-resistant hashes, aspect ratio, compatibility metadata, optional embedding data, source metadata, and complete upgrade status.

Video indexing records exact SHA-256, media/container properties, sampling interval, deterministic frame timestamps and hashes, compatibility metadata, optional embedding data, source metadata, and complete upgrade status.

Errored rows remain retryable. Authentication, configuration, connection, or scan-level failures are fatal to the current run/cycle. Indexing itself only lists, heads, and downloads B2 objects; it does not mutate archive objects.

## 7. Exact new/changed B2 object polling workflow

Every cycle performs another full metadata listing. It is incremental in processing, not in listing.

For an existing object key:

- version ID is the preferred change identity;
- otherwise normalized ETag is used;
- otherwise last-modified time is used;
- size must also match;
- video sampling configuration and all current fingerprint-compatibility metadata must match.

An unchanged complete row is skipped without HEAD, download, or recalculation. A changed object at the same key is downloaded, fingerprinted, and upserted into the same archive media row.

Case comparison identity is separate from the row ID. It uses version ID when available, otherwise ETag plus size, otherwise exact content SHA-256, with an indexed-time/size fallback. Case comparisons are keyed by case, media type, archive row, and that archive identity. Therefore:

- genuinely new objects are compared once per active case;
- unchanged objects are not compared again;
- a changed object at an existing key gets a new identity and is compared again;
- if the new content no longer matches, the prior current match for that archive row is deactivated during result materialization.

B2 deletions are not reconciled by the current indexer; a remotely deleted object can remain represented in SQLite until another administrative process addresses it.

## 8. B2 scan interval configuration

- Setting: B2_SCAN_INTERVAL_MINUTES
- Checked-in Render value: 10
- Application default: 10.0
- Validation: must be a positive number
- Effective checked-in delay: 600 seconds after a completed cycle

The delay uses a shutdown event wait, so SIGINT/SIGTERM interrupts it immediately rather than waiting for the full interval.

## 9. Persistent SQLite path

The database path is always:

    DATA_DIR/media_index.db

The checked-in Render configuration sets DATA_DIR=/var/data/data, so production SQLite is:

    /var/data/data/media_index.db

SQLite is configured with foreign keys enabled, a 30-second busy timeout, WAL journaling, and FULL synchronous durability. Schema migrations currently advance through database schema version 8. The persistent disk also holds references, reports, logs, and temporary workspace under their configured /var/data paths.

## 10. Image/video fingerprint completeness

Image normalization and fingerprints:

- Normalization version: exif-transpose-rgb-white-v1.
- Semantics: apply EXIF orientation, composite alpha/transparency over white, convert to RGB, then use one immutable normalized byte snapshot.
- Exact file SHA-256.
- pHash: hash_size=8, highfreq_factor=4.
- dHash: hash_size=8, horizontal orientation.
- wHash: hash_size=8, Haar wavelet, remove_max_haar_ll=true.
- aHash: hash_size=8.
- Crop-resistant fingerprint: limit=null, segment_threshold=128, min_segment_size=500, segmentation_image_size=300; serialized segment hashes are sorted.
- Aspect ratio and normalized image dimensions/format.
- Canonical perceptual-hash serialization.
- Optional embedding and embedding-model compatibility metadata when configured.

Video normalization and fingerprints:

- Exact file SHA-256.
- FFmpeg/imageio-ffmpeg RGB24 decoding.
- Sampling filter: fps=fps=N/M:start_time=0:round=near:eof_action=pass, with N/M derived deterministically from the configured decimal interval.
- Default/Render interval: 0.25 seconds.
- Timestamp semantics: frame i is i × interval, rounded to nine decimal places; the duration cutoff is duration minus 1e-9.
- Per-frame pHash, dHash, and wHash using the same declared image hash settings.
- Duration and source FPS rounded to six decimal places.
- Width, height, codec/container properties, algorithm metadata, and complete upgrade status.
- Optional video embedding and model compatibility metadata when configured.

Matching only treats indexed rows as current-compatible when upgrade status is complete and the schema, normalization, and algorithm metadata are current.

## 11. ReferenceFingerprintGenerator schema compatibility version

ReferenceFingerprintGenerator 1.2.0 is the compatibility authority:

- Generator version: 1.2.0
- fingerprint_schema_version: 1.2.0
- normalization_version: exif-transpose-rgb-white-v1

Compatibility-critical checks remain strict for required metadata, schema, normalization semantics, hash size, pHash/dHash/wHash/aHash settings, crop-resistant parameters and serialization, perceptual-hash serialization, video sampling interval/filter/timestamps, declared critical library versions, and canonical expected hashes/timestamps.

The literal human-readable FFmpeg runtime/build string is informational diagnostic metadata. A Windows string such as 7.1-essentials_build-www.gyan.dev and a Linux string such as 7.0.2-static do not by themselves make a package incompatible. When that is the only difference, import is accepted and a warning explains that the fingerprint specification and canonical self-test are compatible. A real video algorithm or sampling difference is still rejected.

## 12. fingerprint-self-test status

Command executed offline:

    .venv/Scripts/python.exe -m app.main fingerprint-self-test

Result:

    FINGERPRINT SELF TEST PASSED
    Checks completed: 9

The nine mandatory checks cover:

1. Required compatibility-critical library versions.
2. SHA-256 vector.
3. pHash vector.
4. dHash vector.
5. wHash vector.
6. aHash vector.
7. Crop-resistant fingerprint vector.
8. Video frame timestamp vector.
9. Video frame hash vector.

No assertion was disabled or weakened.

## 13. Known image-match test status

PASS in the current 126-test suite.

Coverage includes exact-file matches, generated exact/resized/JPEG-recompressed/unrelated classification, canonical normalized-byte exactness, EXIF orientation, transparency over white, resize/recompression behavior, crop/edit behavior, score thresholds, and duplicate-prevention/idempotency.

## 14. Known video-match test status

PASS in the current 126-test suite.

Coverage includes deterministic canonical frame timestamps and hashes, exact video SHA-256 matching, ordered short-clip detection inside a longer video, image-found-in-video evidence, package video categories, and rejection of a single-frame accidental video match.

## 15. Customer-case import workflow

Remote inbox workflow:

1. List B2_CASE_INBOX_PREFIX.
2. Accept only keys shaped exactly as:

       <B2_CASE_INBOX_PREFIX><CASE_ID>/reference_fingerprints.json

3. Require CASE_ID to match [A-Z0-9][A-Z0-9_.-]{0,127}.
4. Compare remote identity using version ID, else ETag plus size, else last-modified plus size.
5. Skip a package whose remote identity was already handled unchanged.
6. Download to a unique b2_case_* temporary file.
7. Strictly validate and import it against schema 1.2.0 and the canonical self-test.
8. Record the imported or rejected package state.
9. Delete the temporary file.
10. Process the case against already indexed media.

A new package creates an active case. Re-importing identical package content is idempotent. A changed package at the same source is retained as a superseded package record, updates the existing case, clears its prior comparisons, deactivates its prior current matches, and causes a complete rematch for the new reference set.

Local CLI workflow:

    python -m app.main import-case <path-to-reference_fingerprints.json>

import-fingerprint-package is an alias for the same case-import operation. Both import and immediately process the case. If a case ID is not supplied by the package/import context, the service allocates CASE_001, CASE_002, and so on.

## 16. Active/disabled case behavior

New/imported cases are active with status ACTIVE. Continuous processing selects active cases only.

Deactivation/disable:

- sets active=false and status=DISABLED;
- retains the case, package history, comparisons, matches, reports, and copied-result records;
- prevents continuous processing;
- causes an explicit match-case attempt to be rejected.

Activation/enable sets active=true and status=ACTIVE, then processes the case. Existing comparisons for unchanged archive identities are reused; pending/new/changed identities are processed. There is no case-deletion CLI command.

## 17. Historical matching behavior

Case import immediately matches the new case against every compatible, complete archive image and video currently in SQLite. This is the historical search. Per-reference progress and comparison rows are committed incrementally, so interruption does not require starting completed work again.

Changing a case package intentionally invalidates the old comparison set and performs a full historical rematch under the new package. Unchanged package re-import does not duplicate work.

## 18. Future-new-media matching behavior

After historical matching, every successful continuous cycle processes only archive identities not previously compared for each active case. Newly indexed media and changed media are checked; unchanged media is skipped.

Matches are upserted with deterministic identifiers. Reprocessing a changed archive object replaces current truth for that archive row: obsolete current matches are deactivated, new matches become current, result copies are reconciled, and reports are regenerated.

## 19. Case result directory structure

Local checked-in Render result root:

    /var/data/RESULTS/case-results/<CASE_ID>/
        matches_detailed.csv
        channel_summary.csv
        reference_summary.csv
        match_summary.json
        run_summary.txt
        metadata/
            MATCH_<24-UPPERCASE-HEX>.json

The equivalent B2 artifact prefix is:

    <B2_CASE_RESULTS_PREFIX><CASE_ID>/

The five summary/detail files are uploaded there; confident-match metadata is uploaded under metadata/. Metadata IDs are deterministic hashes of the case, reference, archive identity, media type, and category. Review candidates remain in reports but do not receive individual metadata JSON.

Local report writes are atomic. Each refresh removes stale local MATCH_*.json metadata that no longer belongs to a current confident match.

## 20. Matched-original-media copy behavior

Matched originals are copied inside B2 using server-side copy_object. They are not downloaded and re-uploaded by the case delivery path.

Destination:

    <B2_CASE_RESULTS_PREFIX><CASE_ID>/matched_media/
        <16-lowercase-hex>_<sanitized-source-basename>

The 16-character prefix is the first part of SHA-256(source key + NUL + archive identity), making the destination stable for one source identity and distinct for changed versions.

All confident categories are eligible for copy. REVIEW_CANDIDATE is copied only when COPY_REVIEW_CANDIDATES=true. The checked-in Render setting is false, so review candidates are reported but their original media is not copied.

Copy state is persisted. A successful prior copy is reused without another B2 call. Pending/error copies can be retried in later processing. If no B2 client is supplied to a local-only operation, copy state remains pending.

## 21. Exact/similar/review match categories

Customer-case categories:

- Exact:
  - EXACT_FILE_MATCH for identical image bytes/SHA-256.
  - EXACT_VIDEO_MATCH for identical video bytes/SHA-256.
- Confident similar:
  - VERY_STRONG_VISUAL_MATCH.
  - STRONG_VISUAL_MATCH.
  - CROPPED_OR_EDITED_MATCH.
  - IMAGE_FOUND_IN_VIDEO.
  - VIDEO_CLIP_MATCH.
- Manual review:
  - REVIEW_CANDIDATE.
- Reference summary diagnostic:
  - NO_CONFIDENT_MATCH; this is not treated as a normal confident match row.

The similar categories combine the declared pHash/dHash/wHash/aHash, aspect-ratio, crop-resistant, and optional embedding evidence. The checked-in defaults use pHash distances 6 for strong and 10 for review, crop scores 0.82/0.65, embedding scores 0.92/0.82, aggregate scores 0.90/0.78/0.62, and support-hash rules. Video uses ordered evidence, a default maximum frame pHash distance of 6, a minimum ordered chain of 3 where the reference length allows it, and a minimum ordered match ratio of 0.6.

Legacy/global matching uses its older report labels EXACT, PERCEPTUAL_STRONG, PERCEPTUAL_REVIEW, EXACT_VIDEO, PERCEPTUAL_VIDEO, and IMAGE_HASH_IN_VIDEO_CANDIDATE. Those labels do not replace the customer-case categories above.

## 22. All CLI commands

The complete current app.main command surface is:

1. status
2. hash-references
3. import-hash-references
4. index-reference-videos
5. reference-stats
6. match [--phash-strong-max N] [--phash-review-max N] [--fingerprint-package PATH] [--legacy]
7. import-fingerprint-package <path>
8. import-case <path>
9. cases
10. list-cases
11. activate-case CASE_ID
12. enable-case CASE_ID
13. deactivate-case CASE_ID
14. disable-case CASE_ID
15. match-case CASE_ID
16. case-stats CASE_ID
17. export-case CASE_ID
18. fingerprint-self-test
19. export-reports
20. b2-test
21. index-b2 [--limit N] [--workers N] [--dry-run]
22. index-stats
23. upgrade-image-index [--limit N] [--dry-run]
24. index-b2-videos [--limit N] [--workers N] [--dry-run]
25. video-index-stats
26. upgrade-video-index [--limit N] [--dry-run]
27. continuous-index [--limit N]
28. run-all [--workers N]

Aliases:

- import-fingerprint-package and import-case run the same local case import.
- cases and list-cases are equivalent.
- activate-case and enable-case are equivalent.
- deactivate-case and disable-case are equivalent.

b2-test performs a read-only bounded listing test. It was not run during this audit.

## 23. Required Render environment variables

Secrets must be entered only in Render's secret environment UI and must never be committed:

| Variable | Required production value/purpose |
|---|---|
| B2_ENDPOINT_URL | B2 S3-compatible endpoint; secret-configured, no value in source |
| B2_KEY_ID | B2 application key ID; secret-configured |
| B2_APPLICATION_KEY | B2 application key; secret-configured |
| B2_BUCKET_NAME | Target bucket name; secret-configured |
| B2_ARCHIVE_PREFIX | telegram-media/ |
| B2_CASE_INBOX_PREFIX | reference-cases/inbox/ |
| B2_CASE_RESULTS_PREFIX | case-results/ |
| RUN_MODE | full |
| CONTINUOUS_MODE | true |
| B2_SCAN_INTERVAL_MINUTES | 10 |
| DATA_DIR | /var/data/data |
| REFERENCE_DIR | /var/data/reference_media |
| REPORT_DIR | /var/data/RESULTS |
| LOG_DIR | /var/data/logs |
| TEMP_DIR | /var/data/temp |
| COPY_REVIEW_CANDIDATES | false |
| PHASH_STRONG_MAX | 6 |
| PHASH_REVIEW_MAX | 10 |
| IMAGE_WORKERS | 1 |
| VIDEO_FRAME_INTERVAL_SEC | 0.25 |
| VIDEO_WORKERS | 1 |
| VIDEO_FRAME_PHASH_MAX | 6 |
| VIDEO_MIN_ORDERED_FRAMES | 3 |
| VIDEO_MIN_MATCH_RATIO | 0.6 |

REFERENCE_FINGERPRINTS_PATH is not explicitly set in render.yaml. Its effective default is:

    /var/data/reference_media/reference_fingerprints.json

EMBEDDING_MODEL_PATH is also not set. Therefore embeddings are optional/inactive in the checked-in production configuration. The main requirements do not install onnxruntime; requirements-embedding.txt is the optional embedding dependency set.

Additional matcher settings have validated application defaults even though render.yaml does not repeat them: HASH_CANDIDATE_MAX=18, DHASH_SUPPORT_MAX=10, WHASH_SUPPORT_MAX=10, AHASH_SUPPORT_MAX=10, ASPECT_RATIO_MAX_DIFFERENCE=0.08, CROP_STRONG_MIN=0.82, CROP_REVIEW_MIN=0.65, EMBEDDING_STRONG_MIN=0.92, EMBEDDING_REVIEW_MIN=0.82, SCORE_VERY_STRONG_MIN=0.90, SCORE_STRONG_MIN=0.78, SCORE_REVIEW_MIN=0.62, and MATCH_CANDIDATE_LIMIT=500.

On Render, all five configured filesystem roots must resolve beneath /var/data or the worker refuses to start.

## 24. Restart/resume/idempotency behavior

- SQLite, references, reports, and logs survive restart on the mounted persistent disk.
- Startup removes only stale named worker downloads from TEMP_DIR.
- Each completed image, video, reference, comparison checkpoint, and copy state is committed incrementally.
- Unchanged complete archive objects are skipped by metadata.
- Error/incomplete archive objects are retried.
- Unchanged case packages are skipped by remote/content identity.
- Completed case comparisons for the same archive identity are reused.
- Changed package content deliberately resets that case's comparison truth and rematches.
- Changed archive object identity deliberately triggers a fresh comparison.
- Match IDs and matched-media destinations are deterministic, preventing duplicate logical results/copies.
- Local reports are atomically replaced; B2 report uploads overwrite the deterministic result keys.
- The interruption/resume automated test passes without duplicate results.
- SQLite WAL plus a single configured Render instance avoids an intended multi-writer topology.

A fatal continuous-cycle failure exits the worker with status 1; process restart policy then belongs to Render. A normal SIGTERM/SIGINT cooperatively stops waits/work, preserves committed progress, cleans temporary files, and exits status 0.

## 25. Current email/notification functionality

There is no email, SMTP, webhook, paging, chat notification, or external alert implementation in the current repository.

Operational visibility consists of:

- stdout/stderr captured by Render;
- the rotating application log at /var/data/logs/run.log;
- maximum log size 5 MB with 3 backups;
- SQLite run/cycle/status records;
- local case reports;
- B2 case report artifacts and matched-media copies.

Operators must currently monitor Render logs/process health or add an external monitoring layer.

## 26. Latest full automated-test result

Command executed:

    .venv/Scripts/python.exe -m pytest -q

Result:

    126 passed in 88.22s (0:01:28)

This was an offline run using local synthetic fixtures and mocked B2 behavior. It did not contact production B2.

## 27. Known production limitations

1. Continuous mode is case-centric. It does not automatically run local-reference/hash-manifest ingestion, legacy global matching, or legacy root-report export.
2. Each cycle lists the complete archive prefix twice, once for image candidates and once for video candidates. Unchanged content avoids download/fingerprinting, but B2 listing cost grows with the archive.
3. Remote deletions are not pruned from SQLite automatically.
4. The configured deployment is one worker with one local SQLite database. Horizontal multi-instance processing is not coordinated and should not be enabled without a different concurrency design.
5. The checked-in persistent disk is 1 GB. SQLite/WAL, reports, logs, references, and temporary downloads share that capacity; a single downloaded video must fit.
6. Optional visual embeddings are not enabled in the checked-in Render build/configuration.
7. There are no email or external failure notifications.
8. Fatal scan/authentication failures terminate the process; recovery depends on correcting configuration/network state and Render's restart behavior.
9. Metadata-based change detection depends on the best available B2 identity. Version ID is strongest; ETag/last-modified fallbacks inherit the metadata guarantees of the S3-compatible endpoint.
10. COPY_REVIEW_CANDIDATES=false means review candidates are visible in reports but their original objects are intentionally not copied to the case result prefix.
11. A successful RUN_MODE=full, CONTINUOUS_MODE=false deployment remains alive but never polls again. Continuous production requires CONTINUOUS_MODE=true.
12. No production B2 integration test was performed in this audit by explicit instruction; production credentials, permissions, prefixes, object volume, and network behavior remain deployment-time dependencies.

# Exact Production Start Procedure

These settings leave the service running continuously as the current design intends.

## A. Release gate

Deploy commit:

    f6133f80ab0e9deb410d031a5604661926a0a6fd

Before deploying, run in the repository's configured Python environment:

    python -m pytest -q
    python -m app.main fingerprint-self-test

Expected release-gate results for this commit:

    126 passed
    FINGERPRINT SELF TEST PASSED
    Checks completed: 9

The self-test is a release/diagnostic command; the long-running process is app.render_worker.

## B. Render service and disk

Create or update the service from the checked-in render.yaml, or configure the equivalent values manually:

    Service type:          Background Worker
    Runtime:               Docker
    Region:                Virginia
    Plan:                  Starter
    Instances:             1
    Docker context:        .
    Dockerfile:            ./Dockerfile
    Start command:         python -m app.render_worker
    Shutdown allowance:    300 seconds
    Persistent disk name:  telegram-check-data
    Persistent mount:      /var/data
    Persistent disk size:  1 GB

Do not deploy multiple instances against this SQLite disk.

## C. Set production environment

Set these literal non-secret values:

    RUN_MODE=full
    CONTINUOUS_MODE=true
    B2_SCAN_INTERVAL_MINUTES=10
    B2_ARCHIVE_PREFIX=telegram-media/
    B2_CASE_INBOX_PREFIX=reference-cases/inbox/
    B2_CASE_RESULTS_PREFIX=case-results/
    COPY_REVIEW_CANDIDATES=false
    DATA_DIR=/var/data/data
    REFERENCE_DIR=/var/data/reference_media
    REPORT_DIR=/var/data/RESULTS
    LOG_DIR=/var/data/logs
    TEMP_DIR=/var/data/temp
    PHASH_STRONG_MAX=6
    PHASH_REVIEW_MAX=10
    IMAGE_WORKERS=1
    VIDEO_FRAME_INTERVAL_SEC=0.25
    VIDEO_WORKERS=1
    VIDEO_FRAME_PHASH_MAX=6
    VIDEO_MIN_ORDERED_FRAMES=3
    VIDEO_MIN_MATCH_RATIO=0.6

Set these four values through Render's secret/environment controls using the actual production values. Do not place the values in source, this report, logs, or shell history:

    B2_ENDPOINT_URL=<production B2 S3 endpoint>
    B2_KEY_ID=<production B2 application key ID>
    B2_APPLICATION_KEY=<production B2 application key>
    B2_BUCKET_NAME=<production bucket name>

The B2 application key needs the object list/read permissions used by indexing and the write/copy permissions used for case reports and matched-media delivery, scoped to the intended bucket/prefixes.

## D. Start

Trigger a Render deploy/redeploy after the disk and environment are saved. Docker starts exactly:

    python -m app.render_worker

No second process, HTTP port, cron job, shell loop, run-all command, or continuous-index command is needed. render_worker reads RUN_MODE=full and CONTINUOUS_MODE=true and enters the continuous loop itself.

## E. Confirm continuous operation

In Render logs, confirm all of the following without printing any secret:

- the five persistent directories resolve beneath /var/data;
- RUN_MODE is full;
- continuous mode is enabled;
- the scan interval is 10 minutes;
- the customer-case inbox poll completes;
- image and video index summaries complete;
- active-case processing completes;
- a continuous cycle summary is committed;
- the worker waits and begins another cycle approximately ten minutes later.

The persistent database should be present at:

    /var/data/data/media_index.db

Case outputs should appear locally beneath:

    /var/data/RESULTS/case-results/<CASE_ID>/

and, when cases exist and B2 writes succeed, beneath:

    case-results/<CASE_ID>/

in the configured bucket.

For controlled shutdown or redeploy, allow Render to send SIGTERM and retain the configured 300-second shutdown allowance. The worker stops cooperatively and resumes from committed SQLite state on the next start.

## Audit safety statement

No secrets are present in this report. No production B2 endpoint was contacted, no production object was listed or downloaded, and no B2 object was written, copied, modified, or deleted during this audit.
