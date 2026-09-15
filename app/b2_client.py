"""Read-only Backblaze B2 access through its S3-compatible API."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config as BotocoreConfig
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

from app.config import AppConfig


DEFAULT_LIST_LIMIT = 5
AUTH_ERROR_CODES = frozenset(
    {
        "AccessDenied",
        "AuthorizationHeaderMalformed",
        "ExpiredToken",
        "InvalidAccessKeyId",
        "InvalidToken",
        "SignatureDoesNotMatch",
        "Unauthorized",
    }
)


class B2Error(Exception):
    """Base class for safe, credential-free B2 errors."""


class B2ConfigurationError(B2Error):
    """Required local B2 connection configuration is missing."""


class B2AuthenticationError(B2Error):
    """B2 rejected the configured credentials or permissions."""


class B2ConnectionError(B2Error):
    """The configured B2 endpoint could not be reached safely."""


class B2RequestError(B2Error):
    """B2 returned a non-authentication service error."""


@dataclass(frozen=True, slots=True)
class B2ObjectInfo:
    """Minimal read-only metadata shown by the connection test."""

    key: str
    size: int
    etag: str | None = None
    version_id: str | None = None
    last_modified: datetime | None = None


@dataclass(frozen=True, slots=True)
class B2ListResult:
    """A bounded object-list result for one configured bucket and prefix."""

    bucket_name: str
    archive_prefix: str
    objects: tuple[B2ObjectInfo, ...]


def validate_b2_configuration(config: AppConfig) -> None:
    """Validate connection settings without exposing which secret is absent."""
    if not config.b2_configured:
        raise B2ConfigurationError(
            "B2 configuration is incomplete; check the local connection settings."
        )


def create_s3_client(config: AppConfig) -> Any:
    """Create an S3-compatible client configured for bounded read requests."""
    validate_b2_configuration(config)
    return boto3.client(
        "s3",
        endpoint_url=config.b2_endpoint_url,
        aws_access_key_id=config.b2_key_id,
        aws_secret_access_key=config.b2_application_key,
        config=BotocoreConfig(
            connect_timeout=5,
            read_timeout=15,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


def raise_safe_b2_error(error: Exception) -> None:
    """Translate SDK exceptions without copying secret-bearing messages."""
    if isinstance(error, ClientError):
        error_code = str(error.response.get("Error", {}).get("Code", ""))
        status_code = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if error_code in AUTH_ERROR_CODES or status_code in {401, 403}:
            raise B2AuthenticationError(
                "B2 authorization failed; verify the configured credentials and permissions."
            ) from None
        raise B2RequestError("B2 rejected the object-list request.") from None

    if isinstance(
        error, (ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError)
    ):
        raise B2ConnectionError(
            "Could not connect to the configured B2 endpoint within the timeout."
        ) from None

    if isinstance(error, BotoCoreError):
        raise B2ConnectionError("The B2 connection could not be completed.") from None

    raise B2RequestError("The B2 object-list request could not be completed.") from None


def iter_archive_objects(
    config: AppConfig,
    *,
    client: Any | None = None,
    max_items: int | None = None,
) -> Iterator[B2ObjectInfo]:
    """Yield object metadata from every paginator page under the archive prefix."""
    yield from iter_b2_objects(
        config,
        prefix=config.b2_archive_prefix or "",
        client=client,
        max_items=max_items,
    )


def iter_b2_objects(
    config: AppConfig,
    *,
    prefix: str,
    client: Any | None = None,
    max_items: int | None = None,
) -> Iterator[B2ObjectInfo]:
    """Yield object metadata from every page under an explicit B2 prefix."""
    if max_items is not None and max_items < 1:
        raise ValueError("max_items must be at least 1")
    validate_b2_configuration(config)
    bucket_name = config.b2_bucket_name
    if bucket_name is None:
        raise B2ConfigurationError(
            "B2 configuration is incomplete; check the local connection settings."
        )
    object_prefix = prefix.lstrip("/")

    try:
        s3_client = client if client is not None else create_s3_client(config)
        paginator = s3_client.get_paginator("list_objects_v2")
        paginate_arguments: dict[str, Any] = {
            "Bucket": bucket_name,
            "Prefix": object_prefix,
        }
        if max_items is not None:
            paginate_arguments["PaginationConfig"] = {
                "MaxItems": max_items,
                "PageSize": max_items,
            }

        yielded = 0
        for page in paginator.paginate(**paginate_arguments):
            for item in page.get("Contents", ()):
                if max_items is not None and yielded >= max_items:
                    return
                key = item.get("Key")
                if key is None:
                    continue
                last_modified = item.get("LastModified")
                yield B2ObjectInfo(
                    key=str(key),
                    size=int(item.get("Size", 0)),
                    etag=str(item["ETag"]) if item.get("ETag") is not None else None,
                    version_id=(
                        str(item["VersionId"])
                        if item.get("VersionId") is not None
                        else None
                    ),
                    last_modified=(
                        last_modified if isinstance(last_modified, datetime) else None
                    ),
                )
                yielded += 1
    except Exception as error:
        raise_safe_b2_error(error)


def copy_b2_object(
    config: AppConfig,
    source_key: str,
    result_key: str,
    *,
    client: Any | None = None,
) -> None:
    """Copy one object inside the configured bucket without downloading it."""
    validate_b2_configuration(config)
    bucket_name = config.b2_bucket_name
    if bucket_name is None:
        raise B2ConfigurationError(
            "B2 configuration is incomplete; check the local connection settings."
        )
    try:
        s3_client = client if client is not None else create_s3_client(config)
        s3_client.copy_object(
            Bucket=bucket_name,
            Key=result_key,
            CopySource={"Bucket": bucket_name, "Key": source_key},
        )
    except Exception as error:
        raise_safe_b2_error(error)


def download_b2_object(
    config: AppConfig,
    object_key: str,
    destination: str | Path,
    *,
    client: Any | None = None,
) -> None:
    """Download one private object without exposing credential-bearing errors."""
    validate_b2_configuration(config)
    bucket_name = config.b2_bucket_name
    if bucket_name is None:
        raise B2ConfigurationError(
            "B2 configuration is incomplete; check the local connection settings."
        )
    try:
        s3_client = client if client is not None else create_s3_client(config)
        s3_client.download_file(bucket_name, object_key, str(destination))
    except Exception as error:
        raise_safe_b2_error(error)


def generate_b2_presigned_url(
    config: AppConfig,
    object_key: str,
    *,
    expiry_seconds: int,
    client: Any | None = None,
) -> str:
    """Create a bounded private download URL without logging it."""
    if expiry_seconds < 1:
        raise ValueError("expiry_seconds must be at least 1")
    validate_b2_configuration(config)
    bucket_name = config.b2_bucket_name
    if bucket_name is None:
        raise B2ConfigurationError(
            "B2 configuration is incomplete; check the local connection settings."
        )
    try:
        s3_client = client if client is not None else create_s3_client(config)
        url = s3_client.generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket_name, "Key": object_key},
            ExpiresIn=expiry_seconds,
        )
    except Exception as error:
        raise_safe_b2_error(error)
    if not isinstance(url, str) or not url.strip():
        raise B2RequestError("B2 did not provide a secure media download URL.")
    return url


def put_b2_bytes(
    config: AppConfig,
    object_key: str,
    payload: bytes,
    *,
    content_type: str,
    client: Any | None = None,
) -> None:
    """Atomically replace a small generated case artifact in B2."""
    validate_b2_configuration(config)
    bucket_name = config.b2_bucket_name
    if bucket_name is None:
        raise B2ConfigurationError(
            "B2 configuration is incomplete; check the local connection settings."
        )
    try:
        s3_client = client if client is not None else create_s3_client(config)
        s3_client.put_object(
            Bucket=bucket_name,
            Key=object_key,
            Body=payload,
            ContentType=content_type,
        )
    except Exception as error:
        raise_safe_b2_error(error)


def list_archive_objects(
    config: AppConfig,
    *,
    limit: int = DEFAULT_LIST_LIMIT,
    client: Any | None = None,
) -> B2ListResult:
    """List at most ``limit`` objects without downloading or modifying data."""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    validate_b2_configuration(config)
    bucket_name = config.b2_bucket_name
    if bucket_name is None:
        raise B2ConfigurationError(
            "B2 configuration is incomplete; check the local connection settings."
        )
    archive_prefix = config.b2_archive_prefix or ""

    objects = tuple(iter_archive_objects(config, client=client, max_items=limit))

    return B2ListResult(
        bucket_name=bucket_name,
        archive_prefix=archive_prefix,
        objects=objects,
    )
