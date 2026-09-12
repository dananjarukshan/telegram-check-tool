"""Best-effort Telegram source metadata extraction for B2 media objects."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from app.b2_client import B2ObjectInfo


PUBLIC_USERNAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")


@dataclass(frozen=True, slots=True)
class B2TelegramMetadata:
    """Source fields safe to persist alongside a fingerprint."""

    object_version_id: str | None = None
    telegram_entity_id: str | None = None
    channel_title: str | None = None
    username: str | None = None
    source_link: str | None = None
    message_id: int | None = None
    message_date: str | None = None
    message_link: str | None = None
    b2_metadata_json: str | None = None


def _clean(value: Any) -> str | None:
    cleaned = "" if value is None else str(value).strip()
    return cleaned or None


def _metadata_value(metadata: Mapping[str, Any], *names: str) -> str | None:
    for name in names:
        value = _clean(metadata.get(name))
        if value is not None:
            return value
    return None


def _message_id(value: str | None, fallback: int | None) -> int | None:
    if value is None:
        return fallback
    try:
        parsed = int(value)
    except ValueError:
        return fallback
    return parsed if parsed > 0 else fallback


def _public_username(value: str | None) -> str | None:
    username = None if value is None else value.lstrip("@").strip()
    return username if username and PUBLIC_USERNAME_PATTERN.fullmatch(username) else None


def _safe_public_telegram_link(value: str | None) -> str | None:
    """Return only public username-based Telegram links, never invite links."""
    if value is None:
        return None
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if parsed.scheme.casefold() != "https" or parsed.hostname not in {
        "t.me", "www.t.me", "telegram.me", "www.telegram.me",
    }:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if not parts or parts[0].casefold() == "joinchat" or parts[0].startswith("+"):
        return None
    if PUBLIC_USERNAME_PATTERN.fullmatch(parts[0]) is None:
        return None
    return value


def read_b2_telegram_metadata(
    client: Any,
    bucket_name: str,
    obj: B2ObjectInfo,
    *,
    fallback_channel_title: str | None,
    fallback_message_id: int | None,
) -> B2TelegramMetadata:
    """Read optional object metadata without making it a fingerprint prerequisite.

    A denied or unsupported HEAD request never prevents hashing. Public Telegram
    URLs are constructed only when a valid public username and message ID exist.
    """

    response: Mapping[str, Any] = {}
    head_object = getattr(client, "head_object", None)
    if callable(head_object):
        try:
            candidate = head_object(Bucket=bucket_name, Key=obj.key)
            if isinstance(candidate, Mapping):
                response = candidate
        except Exception:
            response = {}

    raw_metadata = response.get("Metadata", {})
    if not isinstance(raw_metadata, Mapping):
        raw_metadata = {}
    metadata = {
        str(key).strip().casefold().replace("_", "-"): str(value).strip()
        for key, value in raw_metadata.items()
        if _clean(key) is not None and _clean(value) is not None
    }

    entity_id = _metadata_value(
        metadata,
        "telegram-entity-id",
        "telegram-chat-id",
        "entity-id",
        "chat-id",
        "channel-id",
    )
    title = _metadata_value(
        metadata,
        "telegram-title",
        "channel-title",
        "group-title",
        "chat-title",
        "title",
    ) or fallback_channel_title
    username = _public_username(
        _metadata_value(
            metadata,
            "telegram-username",
            "channel-username",
            "group-username",
            "username",
        )
    )
    message_id = _message_id(
        _metadata_value(metadata, "telegram-message-id", "message-id"),
        fallback_message_id,
    )
    source_link = _safe_public_telegram_link(_metadata_value(
        metadata,
        "telegram-source-link",
        "source-link",
        "channel-link",
        "group-link",
        "chat-link",
    ))
    message_link = _safe_public_telegram_link(_metadata_value(
        metadata,
        "telegram-message-link",
        "message-link",
    ))
    if username is not None:
        source_link = source_link or f"https://t.me/{username}"
        if message_id is not None:
            message_link = message_link or f"https://t.me/{username}/{message_id}"

    version_id = _clean(response.get("VersionId")) or obj.version_id
    serialized_metadata = (
        json.dumps(metadata, sort_keys=True, separators=(",", ":"))
        if metadata
        else None
    )
    return B2TelegramMetadata(
        object_version_id=version_id,
        telegram_entity_id=entity_id,
        channel_title=title,
        username=username,
        source_link=source_link,
        message_id=message_id,
        message_date=_metadata_value(
            metadata,
            "telegram-message-date",
            "message-date",
            "date",
        ),
        message_link=message_link,
        b2_metadata_json=serialized_metadata,
    )
