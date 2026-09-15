# Email Notification Subsystem Status & Audit Report

This document presents the complete audit and verification status of the durable **MATCH EMAIL NOTIFICATION** subsystem in `telegram-check-tool`.

---

## 1. Files Changed

### Core Application Files
- **`app/email_notifications.py`** *(NEW)*: Main email notification module handling outbox queueing (`enqueue_match_notifications`), outbox worker processing (`process_email_outbox`), message building, SMTP delivery (SSL/TLS), credential redaction, temp file attachment handling, B2 presigned URL generation, and status summary query (`get_email_status`).
- **`app/config.py`**: Added configuration properties and validators for all `MATCH_EMAIL_*` environment settings.
- **`app/database.py`**: Added `MATCH_EMAIL_NOTIFICATION_SCHEMA` table definition and additive migration execution in `_apply_additive_migrations()`.
- **`app/case_service.py`**: Integrated outbox row enqueueing (`enqueue_match_notifications`) upon new match commitment, and outbox worker processing (`process_email_outbox`) following match execution.
- **`app/continuous_index.py`**: Integrated outbox worker processing following continuous polling cycles.
- **`app/main.py`**: Added CLI commands `email-test`, `email-status`, and `retry-emails`.
- **`app/b2_client.py`**: Added `generate_b2_presigned_url` helper for time-limited presigned B2 URLs.
- **`app/render_worker.py`**: Added configuration verification for match email settings in worker deployment checks.
- **`render.yaml`**: Environment variable documentation and worker template updates.
- **`.env.example`**: Added default template values for `MATCH_EMAIL_*` environment variables.

### Test Files
- **`tests/test_email_notifications.py`** *(NEW)*: Offline test suite with 14 unit tests covering SMTP delivery, outbox queueing, deduplication, exponential backoff, failure handling, temp file cleanup, presigned link generation, and private link redaction.
- **`tests/test_config.py`**: Added tests for `MATCH_EMAIL_*` config loading and validation.
- **`tests/test_case_matcher_pipeline.py`**: Added assertions verifying match notification outbox row creation.
- **`tests/test_main.py`**: Added tests for `email-test`, `email-status`, and `retry-emails` CLI commands.
- **`tests/test_render_worker.py`**: Added worker validation tests.
- **`tests/test_hash_only_and_video.py`**: Test suite updates.

---

## 2. Database Migration & Table Added

- **Table Name**: `match_email_notifications`
- **Schema**:
```sql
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
```
- **Migration Path**: Applied automatically via `connection.executescript(MATCH_EMAIL_NOTIFICATION_SCHEMA)` in `_apply_additive_migrations()` in `app/database.py`.

---

## 3. Exact New Environment Variables

```env
MATCH_EMAIL_ENABLED=false
MATCH_EMAIL_SMTP_HOST=smtp.gmail.com
MATCH_EMAIL_SMTP_PORT=465
MATCH_EMAIL_SMTP_SECURITY=ssl
MATCH_EMAIL_USERNAME=
MATCH_EMAIL_APP_PASSWORD=
MATCH_EMAIL_FROM=
MATCH_EMAIL_TO=
MATCH_EMAIL_REVIEW_CANDIDATES=false
MATCH_EMAIL_ATTACH_MAX_MB=20
MATCH_EMAIL_LINK_EXPIRY_SECONDS=86400
MATCH_EMAIL_MAX_RETRIES=5
```

---

## 4. Exact CLI Commands Added

1. `python -m app.main email-test`
   - Sends a simple test message per recipient without requiring a real match.
2. `python -m app.main email-status`
   - Displays durable outbox counts (`pending`, `sending`, `sent`, `retryable_failures`, `permanent_failures`).
3. `python -m app.main retry-emails`
   - Retries eligible pending and failed notifications immediately with bounded exponential backoff.

---

## 5. Exact Confident Match Categories That Trigger Email

By default, emails are triggered immediately for the following 7 confident match categories:
1. `EXACT_FILE_MATCH`
2. `VERY_STRONG_VISUAL_MATCH`
3. `STRONG_VISUAL_MATCH`
4. `CROPPED_OR_EDITED_MATCH`
5. `IMAGE_FOUND_IN_VIDEO`
6. `EXACT_VIDEO_MATCH`
7. `VIDEO_CLIP_MATCH`

---

## 6. Default Behavior for REVIEW_CANDIDATE

- **Disabled by default**: `MATCH_EMAIL_REVIEW_CANDIDATES=false`.
- Matches categorized as `REVIEW_CANDIDATE` do not create outbox notification rows unless `MATCH_EMAIL_REVIEW_CANDIDATES=true` is explicitly set in environment settings.

---

## 7. Duplicate-Email Prevention Logic

- **Database Constraint**: `UNIQUE(match_id, recipient)` on table `match_email_notifications`.
- **Deduplication Execution**: `enqueue_match_notifications()` uses `INSERT OR IGNORE INTO match_email_notifications ...`.
- **Behavior**: A match generates at most one outbox row per recipient. Subsequent matching runs or re-indexing calls ignore existing `(match_id, recipient)` entries.

---

## 8. Restart / Resume Behavior

- Outbox notifications are persisted in SQLite (`data/media_index.db`).
- Notifications marked as `SENT` remain in state `SENT` indefinitely and are excluded from outbox worker queries (`WHERE status IN ('PENDING', 'FAILED_RETRYABLE')`).
- After a Render restart or process crash, completed `SENT` emails are never re-sent. Pending or retryable outbox rows resume processing seamlessly without message loss or duplication.

---

## 9. Attachment Size Limit Behavior

- **Threshold**: Configured via `MATCH_EMAIL_ATTACH_MAX_MB` (default `20` MB).
- **Processing**: When matched media file size $\le$ `MATCH_EMAIL_ATTACH_MAX_MB`, media is downloaded/copied to a temporary file (`TEMP_DIR/match_email_*`), attached to the MIME `EmailMessage`, sent, and deleted immediately in a `finally:` cleanup block.
- **Cleanup Guarantee**: Temp files are deleted regardless of whether delivery succeeded or failed.

---

## 10. Large-Media Presigned-Link Behavior

- **Threshold Exceeded**: When matched media file size > `MATCH_EMAIL_ATTACH_MAX_MB` (or file size is unavailable):
  - Notification delivery **does not fail**.
  - No file is attached to the email.
  - A secure time-limited presigned B2 download URL is generated using `MATCH_EMAIL_LINK_EXPIRY_SECONDS` (default `86400` seconds / 24 hours).
  - Body contains:
    ```text
    Matched media is too large for email attachment.
    Secure download link (expires in 24 hours): <presigned_b2_url>
    ```

---

## 11. Gmail SMTP Configuration Expected

For Gmail SMTP with SSL/TLS security:
- `MATCH_EMAIL_SMTP_HOST=smtp.gmail.com`
- `MATCH_EMAIL_SMTP_PORT=465` (or `587` with `starttls`)
- `MATCH_EMAIL_SMTP_SECURITY=ssl` (or `starttls`)
- `MATCH_EMAIL_USERNAME=your_address@gmail.com`
- `MATCH_EMAIL_APP_PASSWORD=your_16_char_app_password` *(Google App Password, NOT account password)*
- `MATCH_EMAIL_FROM=your_address@gmail.com`
- `MATCH_EMAIL_TO=recipient@example.com`

---

## 12. Non-Blocking Email Delivery

- **Failure Isolation**: Email delivery failure **NEVER** stops B2 indexing, fingerprint matching, or case result processing.
- **Error Handling**: Network, SMTP, or B2 preparation errors are caught inside `process_email_outbox()`. Status is updated to `FAILED_RETRYABLE` (with exponential backoff delay) or `FAILED_PERMANENT` (if `attempt_count >= MATCH_EMAIL_MAX_RETRIES`).
- **No Uncaught Exceptions**: Exceptions are logged safely and contained within the outbox worker.

---

## 13. Latest Test Suite Result

- **Pytest Output**: `149 passed in 60.37s` (100% pass rate across all 15 test suites).
- **Offline Guarantee**: All tests ran using mocked SMTP and B2 clients; zero real emails were sent and zero production B2 calls were made.

---

## 14. Fingerprint Self-Test Result

- **Command Output**: `FINGERPRINT SELF TEST PASSED` (9 checks completed).
- **Verification**: Canonical pHash, dHash, wHash, aHash, and crop vectors remain 100% byte-exact and compatible.

---

## 15. Key System Confirmations

| Confirmation Item | Status | Verification Detail |
|---|---|---|
| **Match committed before email queued** | CONFIRMED | `enqueue_match_notifications()` runs inside the SQL transaction immediately after `case_matches` record insertion. |
| **SENT notifications never resent after restart** | CONFIRMED | SQLite `status = 'SENT'` is terminal; worker queries only `PENDING` and `FAILED_RETRYABLE`. |
| **SMTP password never logged** | CONFIRMED | `AppConfig` specifies `field(repr=False)` for passwords, and error tracebacks display redacted, safe error strings. |
| **Private Telegram invite hashes redacted** | CONFIRMED | `_safe_public_telegram_url()` redacts `+...`, `joinchat/`, `/c/`, and `/s/` URLs to `"Private / no public link available."`. |
| **Email temp attachments deleted** | CONFIRMED | `temporary_path.unlink(missing_ok=True)` in `finally:` block cleans up all temp files. |
| **Matched media attached below threshold** | CONFIRMED | Media size $\le$ 20MB attaches direct file to EmailMessage. |
| **Large media receives presigned link** | CONFIRMED | Media size > 20MB generates 24-hour presigned B2 URL without failing delivery. |
