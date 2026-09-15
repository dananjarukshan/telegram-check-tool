"""Durable, credential-safe SMTP notifications for new customer-case matches."""

from __future__ import annotations

import hashlib
import mimetypes
import re
import smtplib
import ssl
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, parseaddr
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Any
from urllib.parse import unquote, urlsplit

from app.b2_client import (
    download_b2_object,
    generate_b2_presigned_url,
)
from app.config import AppConfig
from app.database import open_database


PENDING = "PENDING"
SENDING = "SENDING"
SENT = "SENT"
FAILED_RETRYABLE = "FAILED_RETRYABLE"
FAILED_PERMANENT = "FAILED_PERMANENT"

NOTIFIABLE_CATEGORIES = frozenset({
    "EXACT_FILE_MATCH",
    "VERY_STRONG_VISUAL_MATCH",
    "STRONG_VISUAL_MATCH",
    "CROPPED_OR_EDITED_MATCH",
    "IMAGE_FOUND_IN_VIDEO",
    "EXACT_VIDEO_MATCH",
    "VIDEO_CLIP_MATCH",
})
REVIEW_CANDIDATE = "REVIEW_CANDIDATE"

RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 3_600
SMTP_TIMEOUT_SECONDS = 30
PRIVATE_LINK_TEXT = "Private / no public link available."
TEMP_FILE_PREFIX = "match_email_"


class EmailConfigurationError(ValueError):
    """Email delivery was enabled or requested without safe complete settings."""


class RetryableEmailError(RuntimeError):
    """A temporary provider, network, or B2 preparation failure."""


class PermanentEmailError(RuntimeError):
    """A non-retryable SMTP address, authentication, or policy failure."""


@dataclass(frozen=True, slots=True)
class EmailStatusSummary:
    pending: int
    sending: int
    sent: int
    retryable_failures: int
    permanent_failures: int


@dataclass(frozen=True, slots=True)
class EmailDeliverySummary:
    attempted: int = 0
    sent: int = 0
    retryable_failures: int = 0
    permanent_failures: int = 0
    skipped: int = 0
    configuration_error: str | None = None


@dataclass(frozen=True, slots=True)
class SmtpSettings:
    host: str
    port: int
    security: str
    username: str = field(repr=False)
    app_password: str = field(repr=False)
    sender: str
    recipients: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PreparedMedia:
    object_key: str
    attachment_path: Path | None
    attachment_name: str | None
    delivery_note: str


def validate_email_configuration(
    config: AppConfig, *, require_enabled: bool = True
) -> SmtpSettings:
    """Return complete SMTP settings without including secrets in errors."""
    if require_enabled and not config.match_email_enabled:
        raise EmailConfigurationError("Match email notifications are disabled.")
    if not config.match_email_smtp_host:
        raise EmailConfigurationError("MATCH_EMAIL_SMTP_HOST is required.")
    if not config.match_email_username or not config.match_email_app_password:
        raise EmailConfigurationError(
            "SMTP username and App Password configuration is incomplete."
        )
    sender = config.match_email_from or config.match_email_username
    _, sender_address = parseaddr(sender)
    if not sender_address or "@" not in sender_address:
        raise EmailConfigurationError(
            "MATCH_EMAIL_FROM must contain a valid sender address."
        )
    if not config.match_email_to:
        raise EmailConfigurationError("MATCH_EMAIL_TO must contain a recipient.")
    return SmtpSettings(
        host=config.match_email_smtp_host,
        port=config.match_email_smtp_port,
        security=config.match_email_smtp_security,
        username=config.match_email_username,
        app_password=config.match_email_app_password,
        sender=sender,
        recipients=config.match_email_to,
    )


def enqueue_match_notifications(
    connection: Any,
    config: AppConfig,
    *,
    match_id: str,
    case_id: str,
    match_category: str,
    created_at: str,
) -> int:
    """Insert recipient-specific outbox rows in the caller's match transaction."""
    if not config.match_email_enabled:
        return 0
    if (
        match_category not in NOTIFIABLE_CATEGORIES
        and not (
            match_category == REVIEW_CANDIDATE
            and config.match_email_review_candidates
        )
    ):
        return 0

    inserted = 0
    for recipient in config.match_email_to:
        notification_id = _notification_id(match_id, recipient)
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO match_email_notifications (
                notification_id, match_id, case_id, recipient, status,
                attempt_count, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'PENDING', 0, ?, ?)
            """,
            (
                notification_id,
                match_id,
                case_id,
                recipient,
                created_at,
                created_at,
            ),
        )
        inserted += max(0, int(cursor.rowcount))
    return inserted


def get_email_status(database_path: str | Path) -> EmailStatusSummary:
    """Return durable outbox counts without opening an SMTP or B2 connection."""
    with open_database(database_path) as connection:
        counts = {
            str(row["status"]): int(row["count"])
            for row in connection.execute(
                """
                SELECT status, COUNT(*) AS count
                FROM match_email_notifications
                GROUP BY status
                """
            )
        }
    return EmailStatusSummary(
        pending=counts.get(PENDING, 0),
        sending=counts.get(SENDING, 0),
        sent=counts.get(SENT, 0),
        retryable_failures=counts.get(FAILED_RETRYABLE, 0),
        permanent_failures=counts.get(FAILED_PERMANENT, 0),
    )


def process_email_outbox(
    config: AppConfig,
    *,
    client: Any | None = None,
    stop_event: Event | None = None,
    case_id: str | None = None,
    force: bool = False,
    limit: int = 100,
) -> EmailDeliverySummary:
    """Attempt eligible outbox rows and contain every delivery failure."""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if not config.match_email_enabled:
        return EmailDeliverySummary()
    try:
        settings = validate_email_configuration(config)
    except EmailConfigurationError as error:
        return EmailDeliverySummary(configuration_error=str(error))

    shutdown = stop_event or Event()
    now = _now()
    normalized_case = None if case_id is None else case_id.strip().upper()
    parameters: list[Any] = [
        PENDING,
        FAILED_RETRYABLE,
        config.match_email_max_retries,
    ]
    due_clause = ""
    if not force:
        due_clause = "AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
        parameters.append(now)
    case_clause = ""
    if normalized_case is not None:
        case_clause = "AND case_id = ?"
        parameters.append(normalized_case)
    parameters.append(limit)

    with open_database(config.database_path) as connection:
        notification_ids = [
            str(row["notification_id"])
            for row in connection.execute(
                f"""
                SELECT notification_id
                FROM match_email_notifications
                WHERE status IN (?, ?)
                  AND attempt_count < ?
                  {due_clause}
                  {case_clause}
                ORDER BY created_at, notification_id
                LIMIT ?
                """,
                parameters,
            )
        ]

    counters = {
        "attempted": 0,
        "sent": 0,
        "retryable": 0,
        "permanent": 0,
        "skipped": 0,
    }
    for notification_id in notification_ids:
        if shutdown.is_set():
            break
        row = _claim_notification(
            config, notification_id, force=force
        )
        if row is None:
            counters["skipped"] += 1
            continue
        counters["attempted"] += 1
        temporary_path: Path | None = None
        try:
            prepared = _prepare_media(config, row, client=client)
            temporary_path = prepared.attachment_path
            message = _build_match_message(settings, row, prepared)
            provider_message_id = _send_smtp_message(settings, message)
        except PermanentEmailError as error:
            _mark_failure(
                config,
                notification_id,
                attempt_count=int(row["attempt_count"]),
                retryable=False,
                safe_error=str(error),
            )
            counters["permanent"] += 1
        except Exception as error:
            safe_error = (
                str(error)
                if isinstance(error, RetryableEmailError)
                else "Email delivery failed because of a temporary local error."
            )
            retryable = int(row["attempt_count"]) < config.match_email_max_retries
            _mark_failure(
                config,
                notification_id,
                attempt_count=int(row["attempt_count"]),
                retryable=retryable,
                safe_error=safe_error,
            )
            if retryable:
                counters["retryable"] += 1
            else:
                counters["permanent"] += 1
        else:
            _mark_sent(config, notification_id, provider_message_id)
            counters["sent"] += 1
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    return EmailDeliverySummary(
        attempted=counters["attempted"],
        sent=counters["sent"],
        retryable_failures=counters["retryable"],
        permanent_failures=counters["permanent"],
        skipped=counters["skipped"],
    )


def send_test_email(config: AppConfig) -> int:
    """Send one simple configuration test message per configured recipient."""
    settings = validate_email_configuration(config, require_enabled=False)
    sent = 0
    for recipient in settings.recipients:
        message = EmailMessage()
        message["Subject"] = "[Telegram Match] SMTP test"
        message["From"] = settings.sender
        message["To"] = recipient
        message["Date"] = formatdate(localtime=False)
        message["Message-ID"] = _message_id(
            "EMAIL_TEST_" + hashlib.sha256(
                f"{recipient}\0{_now()}".encode("utf-8")
            ).hexdigest()[:32],
            settings.sender,
        )
        message.set_content(
            "Telegram Check Tool SMTP test.\n\n"
            "This message confirms that the configured match-email sender "
            "was accepted by the SMTP provider.\n"
        )
        _send_smtp_message(settings, message)
        sent += 1
    return sent


def _claim_notification(
    config: AppConfig, notification_id: str, *, force: bool
) -> Any | None:
    now = _now()
    due_clause = "" if force else "AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
    parameters: list[Any] = [
        SENDING,
        now,
        now,
        notification_id,
        PENDING,
        FAILED_RETRYABLE,
        config.match_email_max_retries,
    ]
    if not force:
        parameters.append(now)
    with open_database(config.database_path) as connection:
        cursor = connection.execute(
            f"""
            UPDATE match_email_notifications
            SET status = ?, attempt_count = attempt_count + 1,
                last_attempt_at = ?, next_attempt_at = NULL, updated_at = ?
            WHERE notification_id = ?
              AND status IN (?, ?)
              AND attempt_count < ?
              {due_clause}
            """,
            parameters,
        )
        if cursor.rowcount != 1:
            return None
        return connection.execute(
            """
            SELECT
                n.notification_id, n.match_id, n.case_id, n.recipient,
                n.status, n.attempt_count, n.created_at AS notification_created_at,
                m.reference_id, m.reference_label, m.reference_filename,
                m.match_category, m.final_score, m.channel_name,
                m.channel_title, m.channel_username, m.channel_link,
                m.source_link, m.message_id, m.message_date, m.message_link,
                m.media_type, m.archive_media_type, m.source_b2_key,
                m.result_b2_key, m.copy_status, m.sha256_exact,
                m.phash_distance, m.dhash_distance, m.whash_distance,
                m.ahash_distance, m.crop_evidence, m.video_timestamp,
                m.video_start, m.video_end, m.evidence_summary,
                CASE
                    WHEN m.archive_media_type = 'image'
                    THEN (SELECT file_size FROM media_objects WHERE id = m.archive_id)
                    WHEN m.archive_media_type = 'video'
                    THEN (SELECT file_size FROM archive_videos WHERE id = m.archive_id)
                END AS source_file_size
            FROM match_email_notifications n
            JOIN case_matches m ON m.match_id = n.match_id
            WHERE n.notification_id = ?
            """,
            (notification_id,),
        ).fetchone()


def _prepare_media(
    config: AppConfig, row: Any, *, client: Any | None
) -> PreparedMedia:
    object_key = (
        str(row["result_b2_key"])
        if row["result_b2_key"] and str(row["copy_status"]) == "copied"
        else str(row["source_b2_key"])
    )
    raw_size = row["source_file_size"]
    file_size = None if raw_size is None else int(raw_size)
    maximum_bytes = int(config.match_email_attach_max_mb * 1024 * 1024)
    basename = _safe_attachment_name(str(row["source_b2_key"]))

    if file_size is not None and file_size <= maximum_bytes:
        config.temp_dir.mkdir(parents=True, exist_ok=True)
        suffix = PurePosixPath(basename).suffix[:20]
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=config.temp_dir,
                prefix=TEMP_FILE_PREFIX,
                suffix=suffix,
                delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
            download_b2_object(
                config, object_key, temporary_path, client=client
            )
            if temporary_path.stat().st_size <= maximum_bytes:
                return PreparedMedia(
                    object_key=object_key,
                    attachment_path=temporary_path,
                    attachment_name=basename,
                    delivery_note=f"Matched media attachment: {basename}",
                )
        except Exception as error:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise RetryableEmailError(
                "Matched media could not be downloaded for attachment."
            ) from error
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

    try:
        secure_url = generate_b2_presigned_url(
            config,
            object_key,
            expiry_seconds=config.match_email_link_expiry_seconds,
            client=client,
        )
    except Exception as error:
        raise RetryableEmailError(
            "A secure matched-media download link could not be generated."
        ) from error

    if file_size is None:
        reason = "Matched media size is unavailable, so it was not attached."
    else:
        reason = "Matched media is too large for email attachment."
    expiry = _expiry_text(config.match_email_link_expiry_seconds)
    return PreparedMedia(
        object_key=object_key,
        attachment_path=None,
        attachment_name=None,
        delivery_note=(
            f"{reason}\n"
            f"Secure download link (expires in {expiry}): {secure_url}"
        ),
    )


def _build_match_message(
    settings: SmtpSettings, row: Any, prepared: PreparedMedia
) -> EmailMessage:
    channel_name = _value(row["channel_title"]) or _value(row["channel_name"])
    subject_channel = _header_value(channel_name or "Unknown channel/group")
    category = _value(row["match_category"])
    case_id = _value(row["case_id"])
    reference_label = (
        _value(row["reference_label"])
        or _value(row["reference_filename"])
        or _value(row["reference_id"])
    )
    username = _public_username(row["channel_username"])
    public_link = (
        _safe_public_telegram_url(row["channel_link"])
        or (f"https://t.me/{username}" if username else None)
    )
    direct_link = (
        _safe_public_telegram_url(row["message_link"])
        or _safe_public_telegram_url(row["source_link"])
    )
    if direct_link is None and username and row["message_id"] is not None:
        direct_link = f"https://t.me/{username}/{int(row['message_id'])}"

    explanation_reference = reference_label or "the configured reference"
    lines = [
        f"This media matched {explanation_reference} as {category}.",
        "",
    ]
    if (
        _value(row["media_type"]).casefold() == "video"
        or category in {"IMAGE_FOUND_IN_VIDEO", "VIDEO_CLIP_MATCH", "EXACT_VIDEO_MATCH"}
    ):
        lines.extend([
            "VIDEO MATCH TIMING",
            f"Matched timestamp: {_display_number(row['video_timestamp'])}",
            f"Matched start: {_display_number(row['video_start'])}",
            f"Matched end: {_display_number(row['video_end'])}",
            "",
        ])
    lines.extend([
        "MATCH",
        f"Case ID: {_display(case_id)}",
        f"Reference ID: {_display(row['reference_id'])}",
        f"Reference label: {_display(reference_label)}",
        f"Match category: {_display(category)}",
        f"Final score: {_display_number(row['final_score'])}",
        "",
        "TELEGRAM SOURCE",
        f"Channel/group name: {_display(channel_name)}",
        f"Telegram username: {_display('@' + username if username else None)}",
        f"Channel/group public link: {public_link or PRIVATE_LINK_TEXT}",
        f"Message ID: {_display(row['message_id'])}",
        f"Message date: {_display(row['message_date'])}",
        f"Direct message link: {direct_link or PRIVATE_LINK_TEXT}",
        "",
        "MEDIA",
        f"Media type: {_display(row['media_type'])}",
        f"Source B2 key: {_display(row['source_b2_key'])}",
        "",
        "MATCH EVIDENCE",
        f"SHA256 exact: {_yes_no(row['sha256_exact'])}",
        f"pHash distance: {_display(row['phash_distance'])}",
        f"dHash distance: {_display(row['dhash_distance'])}",
        f"wHash distance: {_display(row['whash_distance'])}",
        f"aHash distance: {_display(row['ahash_distance'])}",
        f"Crop evidence: {_display(row['crop_evidence'])}",
        "",
        prepared.delivery_note,
        "",
    ])

    message = EmailMessage()
    message["Subject"] = (
        f"[Telegram Match] {_header_value(case_id)} | "
        f"{_header_value(category)} | {subject_channel}"
    )
    message["From"] = settings.sender
    message["To"] = _value(row["recipient"])
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = _message_id(
        _value(row["notification_id"]), settings.sender
    )
    message.set_content("\n".join(lines))

    if prepared.attachment_path is not None and prepared.attachment_name is not None:
        content_type, _ = mimetypes.guess_type(prepared.attachment_name)
        maintype, subtype = (
            content_type.split("/", 1)
            if content_type and "/" in content_type
            else ("application", "octet-stream")
        )
        message.add_attachment(
            prepared.attachment_path.read_bytes(),
            maintype=maintype,
            subtype=subtype,
            filename=prepared.attachment_name,
        )
    return message


def _send_smtp_message(
    settings: SmtpSettings, message: EmailMessage
) -> str:
    context = ssl.create_default_context()
    smtp: Any | None = None
    try:
        if settings.security == "ssl":
            smtp = smtplib.SMTP_SSL(
                settings.host,
                settings.port,
                timeout=SMTP_TIMEOUT_SECONDS,
                context=context,
            )
        else:
            smtp = smtplib.SMTP(
                settings.host,
                settings.port,
                timeout=SMTP_TIMEOUT_SECONDS,
            )
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
        smtp.login(settings.username, settings.app_password)
        refused = smtp.send_message(message)
        if refused:
            raise PermanentEmailError(
                "The SMTP provider rejected the configured recipient."
            )
    except smtplib.SMTPAuthenticationError:
        raise PermanentEmailError(
            "SMTP authentication was rejected; verify the configured App Password."
        ) from None
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused):
        raise PermanentEmailError(
            "The SMTP provider rejected the sender or recipient address."
        ) from None
    except smtplib.SMTPResponseException as error:
        if 400 <= int(error.smtp_code) < 500:
            raise RetryableEmailError(
                "The SMTP provider reported a temporary email delivery failure."
            ) from None
        raise PermanentEmailError(
            "The SMTP provider permanently rejected email delivery."
        ) from None
    except PermanentEmailError:
        raise
    except (smtplib.SMTPException, OSError, TimeoutError):
        raise RetryableEmailError(
            "The SMTP provider could not be reached or completed delivery."
        ) from None
    finally:
        if smtp is not None:
            try:
                smtp.quit()
            except Exception:
                try:
                    smtp.close()
                except Exception:
                    pass
    return str(message["Message-ID"])


def _mark_sent(
    config: AppConfig, notification_id: str, provider_message_id: str
) -> None:
    now = _now()
    with open_database(config.database_path) as connection:
        connection.execute(
            """
            UPDATE match_email_notifications
            SET status = 'SENT', sent_at = ?, last_error = NULL,
                next_attempt_at = NULL, provider_message_id = ?, updated_at = ?
            WHERE notification_id = ? AND status = 'SENDING'
            """,
            (now, provider_message_id, now, notification_id),
        )


def _mark_failure(
    config: AppConfig,
    notification_id: str,
    *,
    attempt_count: int,
    retryable: bool,
    safe_error: str,
) -> None:
    now_value = datetime.now(timezone.utc)
    status = FAILED_RETRYABLE if retryable else FAILED_PERMANENT
    next_attempt = None
    if retryable:
        delay = min(
            RETRY_MAX_SECONDS,
            RETRY_BASE_SECONDS * (2 ** max(0, attempt_count - 1)),
        )
        next_attempt = (now_value + timedelta(seconds=delay)).isoformat()
    now = now_value.isoformat()
    with open_database(config.database_path) as connection:
        connection.execute(
            """
            UPDATE match_email_notifications
            SET status = ?, next_attempt_at = ?, last_error = ?, updated_at = ?
            WHERE notification_id = ? AND status = 'SENDING'
            """,
            (status, next_attempt, safe_error[:300], now, notification_id),
        )


def _notification_id(match_id: str, recipient: str) -> str:
    digest = hashlib.sha256(
        f"{match_id}\0{recipient.casefold()}".encode("utf-8")
    ).hexdigest()[:32].upper()
    return f"EMAIL_{digest}"


def _message_id(notification_id: str, sender: str) -> str:
    _, sender_address = parseaddr(sender)
    domain = sender_address.rpartition("@")[2].casefold()
    if re.fullmatch(r"[a-z0-9.-]+", domain or "") is None:
        domain = "telegram-check-tool.local"
    token = re.sub(r"[^A-Za-z0-9.-]+", "-", notification_id).strip("-").casefold()
    return f"<telegram-match-{token}@{domain}>"


def _safe_attachment_name(object_key: str) -> str:
    basename = PurePosixPath(object_key).name or "matched_media"
    safe = re.sub(r"[^A-Za-z0-9._ -]+", "_", basename).strip(" .")
    return safe or "matched_media"


def _safe_public_telegram_url(value: Any) -> str | None:
    text = _value(value).strip()
    if not text:
        return None
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None
    if parsed.scheme.casefold() not in {"http", "https"}:
        return None
    hostname = (parsed.hostname or "").casefold()
    if hostname not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}:
        return None
    decoded_path = unquote(parsed.path)
    parts = [part for part in decoded_path.split("/") if part]
    if not parts:
        return None
    first = parts[0]
    if (
        first.startswith("+")
        or first.casefold() in {"joinchat", "c", "s"}
        or re.fullmatch(r"[A-Za-z0-9_]{5,32}", first) is None
    ):
        return None
    if len(parts) > 2 or (len(parts) == 2 and not parts[1].isdigit()):
        return None
    path = "/".join(parts)
    return f"https://t.me/{path}"


def _public_username(value: Any) -> str | None:
    username = _value(value).strip().lstrip("@")
    if re.fullmatch(r"[A-Za-z0-9_]{5,32}", username) is None:
        return None
    return username


def _header_value(value: Any) -> str:
    return re.sub(r"[\r\n]+", " ", _value(value)).strip() or "Not available"


def _display(value: Any) -> str:
    text = _value(value).strip()
    return text if text else "Not available"


def _display_number(value: Any) -> str:
    if value is None or value == "":
        return "Not available"
    if isinstance(value, float):
        return f"{value:.6f}".rstrip("0").rstrip(".")
    return str(value)


def _yes_no(value: Any) -> str:
    if value is None:
        return "Not available"
    return "yes" if bool(value) else "no"


def _value(value: Any) -> str:
    return "" if value is None else str(value)


def _expiry_text(seconds: int) -> str:
    if seconds % 3_600 == 0:
        hours = seconds // 3_600
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{seconds} seconds"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
