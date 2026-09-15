"""Offline SMTP/B2 tests for the durable match-email outbox."""

from __future__ import annotations

import smtplib
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.config import AppConfig, load_config
from app.database import open_database
from app.email_notifications import (
    FAILED_PERMANENT,
    FAILED_RETRYABLE,
    SENT,
    EmailDeliverySummary,
    enqueue_match_notifications,
    get_email_status,
    process_email_outbox,
)


NOW = "2026-09-15T00:00:00+00:00"


class RecordingSMTP:
    messages: list[object] = []
    login_calls: list[tuple[str, str]] = []
    send_error: Exception | None = None
    login_error: Exception | None = None

    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs

    def ehlo(self) -> None:
        return None

    def starttls(self, *, context) -> None:
        assert context is not None

    def login(self, username: str, password: str) -> None:
        self.login_calls.append((username, password))
        if self.login_error is not None:
            raise self.login_error

    def send_message(self, message):
        if self.send_error is not None:
            raise self.send_error
        self.messages.append(message)
        return {}

    def quit(self) -> None:
        return None

    def close(self) -> None:
        return None


@pytest.fixture(autouse=True)
def mocked_smtp(monkeypatch):
    RecordingSMTP.messages = []
    RecordingSMTP.login_calls = []
    RecordingSMTP.send_error = None
    RecordingSMTP.login_error = None
    monkeypatch.setattr("app.email_notifications.smtplib.SMTP_SSL", RecordingSMTP)
    monkeypatch.setattr("app.email_notifications.smtplib.SMTP", RecordingSMTP)
    return RecordingSMTP


def _email_config(tmp_path: Path, **overrides: str) -> AppConfig:
    values = {
        "B2_ENDPOINT_URL": "https://example.invalid",
        "B2_KEY_ID": "mock-key-id",
        "B2_APPLICATION_KEY": "mock-application-key",
        "B2_BUCKET_NAME": "test-bucket",
        "B2_ARCHIVE_PREFIX": "archive/",
        "MATCH_EMAIL_ENABLED": "true",
        "MATCH_EMAIL_SMTP_HOST": "smtp.example.invalid",
        "MATCH_EMAIL_SMTP_PORT": "465",
        "MATCH_EMAIL_SMTP_SECURITY": "ssl",
        "MATCH_EMAIL_USERNAME": "sender@example.com",
        "MATCH_EMAIL_APP_PASSWORD": "not-a-real-app-password",
        "MATCH_EMAIL_FROM": "Telegram Checker <sender@example.com>",
        "MATCH_EMAIL_TO": "alerts@example.com",
        "MATCH_EMAIL_REVIEW_CANDIDATES": "false",
        "MATCH_EMAIL_ATTACH_MAX_MB": "20",
        "MATCH_EMAIL_LINK_EXPIRY_SECONDS": "86400",
        "MATCH_EMAIL_MAX_RETRIES": "5",
    }
    values.update(overrides)
    return load_config(project_root=tmp_path, environ=values)


def _seed_notification(
    config: AppConfig,
    *,
    match_id: str = "MATCH_EMAIL_TEST_001",
    category: str = "EXACT_FILE_MATCH",
    media_type: str = "image",
    file_size: int = 128,
    private: bool = False,
    video_timestamp: float | None = None,
    video_start: float | None = None,
    video_end: float | None = None,
) -> tuple[str, int]:
    with open_database(config.database_path) as connection:
        connection.execute(
            """
            INSERT INTO fingerprint_packages (
                source_path, source_sha256, generator_version,
                fingerprint_schema_version, normalization_version,
                algorithm_metadata_json, library_versions_json,
                embedding_settings_json, include_original_filenames, imported_at
            ) VALUES (?, ?, '1.2.0', '1.2.0', 'test-normalization',
                      '{}', '{}', '{}', 1, ?)
            """,
            (f"package-{match_id}", "a" * 64, NOW),
        )
        package_id = int(connection.execute(
            "SELECT last_insert_rowid()"
        ).fetchone()[0])
        connection.execute(
            """
            INSERT INTO customer_cases (
                case_id, package_id, package_filename, package_sha256,
                imported_at, active, image_reference_count, video_reference_count
            ) VALUES ('CASE_EMAIL', ?, 'reference_fingerprints.json', ?, ?, 1, 1, 1)
            """,
            (package_id, "a" * 64, NOW),
        )
        customer_case_id = int(connection.execute(
            "SELECT last_insert_rowid()"
        ).fetchone()[0])
        connection.execute(
            """
            INSERT INTO fingerprint_match_runs (
                package_id, customer_case_id, started_at, thresholds_json
            ) VALUES (?, ?, ?, '{}')
            """,
            (package_id, customer_case_id, NOW),
        )
        run_id = int(connection.execute(
            "SELECT last_insert_rowid()"
        ).fetchone()[0])

        object_key = (
            "archive/videos/matched_clip.mp4"
            if media_type == "video"
            else "archive/images/matched_image.jpg"
        )
        if media_type == "video":
            connection.execute(
                """
                INSERT INTO archive_videos (
                    object_key, channel_name, message_id, file_size,
                    frame_interval, status, indexed_at
                ) VALUES (?, 'Fallback Channel', 777, ?, 0.25, 'indexed', ?)
                """,
                (object_key, file_size, NOW),
            )
        else:
            connection.execute(
                """
                INSERT INTO media_objects (
                    object_key, channel_name, message_id, file_size,
                    status, indexed_at
                ) VALUES (?, 'Fallback Channel', 777, ?, 'indexed', ?)
                """,
                (object_key, file_size, NOW),
            )
        archive_id = int(connection.execute(
            "SELECT last_insert_rowid()"
        ).fetchone()[0])
        channel_link = (
            "https://t.me/+PrivateInviteHash"
            if private else "https://t.me/public_news"
        )
        message_link = (
            "https://t.me/joinchat/PrivateMessageHash"
            if private else "https://t.me/public_news/777"
        )
        username = None if private else "public_news"
        connection.execute(
            """
            INSERT INTO case_matches (
                match_id, customer_case_id, match_run_id, reference_kind,
                reference_id, reference_label, reference_filename,
                match_category, final_score, archive_media_type, archive_id,
                archive_identity, source_b2_key, result_b2_key,
                metadata_b2_key, channel_name, channel_title,
                channel_username, channel_link, source_link, message_id,
                message_date, message_link, media_type, sha256_exact,
                phash_distance, dhash_distance, whash_distance,
                ahash_distance, crop_evidence, video_timestamp, video_start,
                video_end, evidence_summary, copy_status, is_current,
                created_at, updated_at
            ) VALUES (
                ?, ?, ?, ?, 'image_sha256:reference', 'reference_003',
                'reference.jpg', ?, 0.987654, ?, ?, 'etag:identity:size:128',
                ?, 'case-results/CASE_EMAIL/matched_media/result.bin',
                'case-results/CASE_EMAIL/metadata/result.json',
                'Fallback Channel', 'Example Public Group', ?, ?, ?, 777,
                '2026-09-15T10:30:00+00:00', ?, ?, ?, 1, 2, 3, 4,
                'crop_match_score=0.912345', ?, ?, ?,
                'deterministic evidence', 'copied', 1, ?, ?
            )
            """,
            (
                match_id,
                customer_case_id,
                run_id,
                "video" if media_type == "video" else "image",
                category,
                media_type,
                archive_id,
                object_key,
                username,
                channel_link,
                channel_link,
                message_link,
                media_type,
                1 if category in {"EXACT_FILE_MATCH", "EXACT_VIDEO_MATCH"} else 0,
                video_timestamp,
                video_start,
                video_end,
                NOW,
                NOW,
            ),
        )
        inserted = enqueue_match_notifications(
            connection,
            config,
            match_id=match_id,
            case_id="CASE_EMAIL",
            match_category=category,
            created_at=NOW,
        )
    return match_id, inserted


def _b2_client(payload: bytes = b"matched-media") -> MagicMock:
    client = MagicMock()

    def download(bucket: str, key: str, destination: str) -> None:
        assert bucket == "test-bucket"
        assert key
        Path(destination).write_bytes(payload)

    client.download_file.side_effect = download
    client.generate_presigned_url.return_value = (
        "https://secure.example.invalid/download?signature=temporary"
    )
    return client


def _body(message) -> str:
    return message.get_body(preferencelist=("plain",)).get_content()


def _notification_row(config: AppConfig, match_id: str):
    with open_database(config.database_path) as connection:
        return connection.execute(
            "SELECT * FROM match_email_notifications WHERE match_id = ?",
            (match_id,),
        ).fetchone()


def test_exact_match_email_contains_required_metadata(
    tmp_path: Path, mocked_smtp
) -> None:
    config = _email_config(tmp_path)
    match_id, inserted = _seed_notification(config)

    summary = process_email_outbox(config, client=_b2_client())

    assert inserted == 1
    assert summary == EmailDeliverySummary(attempted=1, sent=1)
    assert len(mocked_smtp.messages) == 1
    message = mocked_smtp.messages[0]
    assert message["Subject"] == (
        "[Telegram Match] CASE_EMAIL | EXACT_FILE_MATCH | Example Public Group"
    )
    body = _body(message)
    assert "This media matched reference_003 as EXACT_FILE_MATCH." in body
    for expected in (
        "Case ID: CASE_EMAIL",
        "Reference ID: image_sha256:reference",
        "Reference label: reference_003",
        "Final score: 0.987654",
        "Telegram username: @public_news",
        "Channel/group public link: https://t.me/public_news",
        "Message ID: 777",
        "Direct message link: https://t.me/public_news/777",
        "Source B2 key: archive/images/matched_image.jpg",
        "SHA256 exact: yes",
        "pHash distance: 1",
        "dHash distance: 2",
        "wHash distance: 3",
        "aHash distance: 4",
        "Crop evidence: crop_match_score=0.912345",
    ):
        assert expected in body
    row = _notification_row(config, match_id)
    assert row["status"] == SENT
    assert row["sent_at"] is not None
    assert row["provider_message_id"] == message["Message-ID"]


def test_similar_match_email_is_sent(tmp_path: Path, mocked_smtp) -> None:
    config = _email_config(tmp_path)
    _seed_notification(
        config,
        match_id="MATCH_SIMILAR",
        category="STRONG_VISUAL_MATCH",
    )

    summary = process_email_outbox(config, client=_b2_client())

    assert summary.sent == 1
    assert "STRONG_VISUAL_MATCH" in mocked_smtp.messages[0]["Subject"]
    assert "SHA256 exact: no" in _body(mocked_smtp.messages[0])


def test_review_candidate_is_ignored_by_default(
    tmp_path: Path, mocked_smtp
) -> None:
    config = _email_config(tmp_path)
    _, inserted = _seed_notification(
        config, match_id="MATCH_REVIEW", category="REVIEW_CANDIDATE"
    )

    summary = process_email_outbox(config, client=_b2_client())

    assert inserted == 0
    assert summary.attempted == 0
    assert mocked_smtp.messages == []


def test_duplicate_match_does_not_create_or_send_twice(
    tmp_path: Path, mocked_smtp
) -> None:
    config = _email_config(tmp_path)
    match_id, inserted = _seed_notification(config, match_id="MATCH_DUPLICATE")
    with open_database(config.database_path) as connection:
        duplicate = enqueue_match_notifications(
            connection,
            config,
            match_id=match_id,
            case_id="CASE_EMAIL",
            match_category="EXACT_FILE_MATCH",
            created_at=NOW,
        )

    first = process_email_outbox(config, client=_b2_client())
    second = process_email_outbox(config, client=_b2_client())

    assert (inserted, duplicate) == (1, 0)
    assert first.sent == 1
    assert second.attempted == 0
    assert len(mocked_smtp.messages) == 1


def test_restart_does_not_resend_sent_notification(
    tmp_path: Path, mocked_smtp
) -> None:
    config = _email_config(tmp_path)
    _seed_notification(config, match_id="MATCH_RESTART")
    assert process_email_outbox(config, client=_b2_client()).sent == 1
    sent_before_restart = get_email_status(config.database_path)

    reloaded = _email_config(tmp_path)
    after_restart = process_email_outbox(reloaded, client=_b2_client())

    assert sent_before_restart.sent == 1
    assert after_restart.attempted == 0
    assert len(mocked_smtp.messages) == 1


def test_smtp_temporary_failure_is_persisted_with_backoff(
    tmp_path: Path, mocked_smtp
) -> None:
    config = _email_config(tmp_path)
    match_id, _ = _seed_notification(config, match_id="MATCH_TEMPORARY")
    mocked_smtp.send_error = smtplib.SMTPDataError(451, b"temporary")

    summary = process_email_outbox(config, client=_b2_client())

    row = _notification_row(config, match_id)
    assert summary.retryable_failures == 1
    assert row["status"] == FAILED_RETRYABLE
    assert row["attempt_count"] == 1
    assert row["next_attempt_at"] is not None
    assert "temporary" in row["last_error"].casefold()


def test_retry_sends_retryable_notification(
    tmp_path: Path, mocked_smtp
) -> None:
    config = _email_config(tmp_path)
    match_id, _ = _seed_notification(config, match_id="MATCH_RETRY")
    mocked_smtp.send_error = smtplib.SMTPDataError(451, b"temporary")
    assert process_email_outbox(config, client=_b2_client()).retryable_failures == 1

    mocked_smtp.send_error = None
    retried = process_email_outbox(config, client=_b2_client(), force=True)

    row = _notification_row(config, match_id)
    assert retried.sent == 1
    assert row["status"] == SENT
    assert row["attempt_count"] == 2


def test_smtp_permanent_failure_is_not_retryable(
    tmp_path: Path, mocked_smtp
) -> None:
    config = _email_config(tmp_path)
    match_id, _ = _seed_notification(config, match_id="MATCH_PERMANENT")
    mocked_smtp.login_error = smtplib.SMTPAuthenticationError(
        535, b"authentication rejected"
    )

    summary = process_email_outbox(config, client=_b2_client())

    row = _notification_row(config, match_id)
    assert summary.permanent_failures == 1
    assert row["status"] == FAILED_PERMANENT
    assert row["next_attempt_at"] is None
    assert "not-a-real-app-password" not in row["last_error"]


def test_image_is_attached_and_temp_file_is_removed(
    tmp_path: Path, mocked_smtp
) -> None:
    config = _email_config(tmp_path)
    _seed_notification(config, match_id="MATCH_IMAGE_ATTACHMENT")
    client = _b2_client(b"\xff\xd8image-bytes\xff\xd9")

    assert process_email_outbox(config, client=client).sent == 1

    attachments = list(mocked_smtp.messages[0].iter_attachments())
    assert len(attachments) == 1
    assert attachments[0].get_filename() == "matched_image.jpg"
    assert not list(config.temp_dir.glob("match_email_*"))


def test_small_video_is_attached(tmp_path: Path, mocked_smtp) -> None:
    config = _email_config(tmp_path)
    _seed_notification(
        config,
        match_id="MATCH_SMALL_VIDEO",
        category="EXACT_VIDEO_MATCH",
        media_type="video",
        file_size=512,
        video_timestamp=1.25,
        video_start=1.0,
        video_end=1.5,
    )

    assert process_email_outbox(config, client=_b2_client(b"video")).sent == 1

    attachment = list(mocked_smtp.messages[0].iter_attachments())[0]
    assert attachment.get_filename() == "matched_clip.mp4"
    assert attachment.get_content_type() == "video/mp4"


def test_large_media_uses_presigned_link_without_failing(
    tmp_path: Path, mocked_smtp
) -> None:
    config = _email_config(
        tmp_path, MATCH_EMAIL_ATTACH_MAX_MB="0.0001"
    )
    _seed_notification(
        config,
        match_id="MATCH_LARGE",
        file_size=10_000,
    )
    client = _b2_client()

    summary = process_email_outbox(config, client=client)

    assert summary.sent == 1
    assert list(mocked_smtp.messages[0].iter_attachments()) == []
    body = _body(mocked_smtp.messages[0])
    assert "Matched media is too large for email attachment." in body
    assert "Secure download link (expires in 24 hours):" in body
    assert "https://secure.example.invalid/download" in body
    client.download_file.assert_not_called()
    client.generate_presigned_url.assert_called_once_with(
        "get_object",
        Params={
            "Bucket": "test-bucket",
            "Key": "case-results/CASE_EMAIL/matched_media/result.bin",
        },
        ExpiresIn=86_400,
    )


def test_private_channel_does_not_expose_invite_hash(
    tmp_path: Path, mocked_smtp
) -> None:
    config = _email_config(tmp_path)
    _seed_notification(
        config, match_id="MATCH_PRIVATE", private=True
    )

    assert process_email_outbox(config, client=_b2_client()).sent == 1

    body = _body(mocked_smtp.messages[0])
    assert "PrivateInviteHash" not in body
    assert "PrivateMessageHash" not in body
    assert body.count("Private / no public link available.") == 2


def test_video_timestamps_are_prominent(tmp_path: Path, mocked_smtp) -> None:
    config = _email_config(tmp_path)
    _seed_notification(
        config,
        match_id="MATCH_VIDEO_TIMES",
        category="VIDEO_CLIP_MATCH",
        media_type="video",
        video_timestamp=12.5,
        video_start=10.25,
        video_end=14.75,
    )

    assert process_email_outbox(config, client=_b2_client()).sent == 1

    body = _body(mocked_smtp.messages[0])
    assert "VIDEO MATCH TIMING" in body
    assert "Matched timestamp: 12.5" in body
    assert "Matched start: 10.25" in body
    assert "Matched end: 14.75" in body


def test_temp_attachment_is_removed_after_smtp_failure(
    tmp_path: Path, mocked_smtp
) -> None:
    config = _email_config(tmp_path)
    _seed_notification(config, match_id="MATCH_TEMP_CLEANUP")
    mocked_smtp.send_error = smtplib.SMTPDataError(451, b"temporary")

    summary = process_email_outbox(config, client=_b2_client())

    assert summary.retryable_failures == 1
    assert not list(config.temp_dir.glob("match_email_*"))
