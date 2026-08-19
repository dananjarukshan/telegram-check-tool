"""Offline tests for the read-only Backblaze B2 connection layer."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from botocore.exceptions import ClientError

from app.b2_client import (
    B2AuthenticationError,
    B2ConfigurationError,
    create_s3_client,
    list_archive_objects,
)
from app.config import AppConfig, load_config
from app.main import main


def configured_b2(tmp_path: Path, *, prefix: str = "archive/images/") -> AppConfig:
    return load_config(
        project_root=tmp_path,
        environ={
            "B2_ENDPOINT_URL": "https://example.invalid",
            "B2_KEY_ID": "dummy-key-id-value",
            "B2_APPLICATION_KEY": "dummy-application-key-value",
            "B2_BUCKET_NAME": "example-bucket",
            "B2_ARCHIVE_PREFIX": prefix,
        },
    )


def paginator_client(pages: list[dict]) -> tuple[Mock, Mock]:
    paginator = Mock()
    paginator.paginate.return_value = pages
    client = Mock()
    client.get_paginator.return_value = paginator
    return client, paginator


def test_missing_credentials_stops_before_client_creation(tmp_path: Path) -> None:
    config = load_config(project_root=tmp_path, environ={})

    with patch("app.b2_client.boto3.client") as client_factory:
        with pytest.raises(B2ConfigurationError, match="configuration is incomplete"):
            list_archive_objects(config)

    client_factory.assert_not_called()


def test_boto3_client_uses_endpoint_credentials_retries_and_timeouts(
    tmp_path: Path,
) -> None:
    config = configured_b2(tmp_path)

    with patch("app.b2_client.boto3.client") as client_factory:
        create_s3_client(config)

    args, kwargs = client_factory.call_args
    assert args == ("s3",)
    assert kwargs["endpoint_url"] == config.b2_endpoint_url
    assert kwargs["aws_access_key_id"] == config.b2_key_id
    assert kwargs["aws_secret_access_key"] == config.b2_application_key
    assert kwargs["config"].connect_timeout == 5
    assert kwargs["config"].read_timeout == 15
    assert kwargs["config"].retries["mode"] == "standard"
    assert kwargs["config"].retries["max_attempts"] == 3


def test_authentication_exception_is_sanitized(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    client, paginator = paginator_client([])
    paginator.paginate.side_effect = ClientError(
        {
            "Error": {
                "Code": "AccessDenied",
                "Message": "dummy-key-id-value dummy-application-key-value",
            },
            "ResponseMetadata": {"HTTPStatusCode": 403},
        },
        "ListObjectsV2",
    )

    with pytest.raises(B2AuthenticationError) as raised:
        list_archive_objects(config, client=client)

    message = str(raised.value)
    assert "authorization failed" in message
    assert "dummy-key-id-value" not in message
    assert "dummy-application-key-value" not in message


def test_empty_prefix_result_is_successful(tmp_path: Path) -> None:
    config = configured_b2(tmp_path, prefix="empty/")
    client, paginator = paginator_client([{}])

    result = list_archive_objects(config, client=client)

    assert result.bucket_name == "example-bucket"
    assert result.archive_prefix == "empty/"
    assert result.objects == ()
    client.get_paginator.assert_called_once_with("list_objects_v2")
    paginator.paginate.assert_called_once_with(
        Bucket="example-bucket",
        Prefix="empty/",
        PaginationConfig={"MaxItems": 5, "PageSize": 5},
    )


def test_successful_listing_returns_key_and_size(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    client, _ = paginator_client(
        [
            {
                "Contents": [
                    {"Key": "archive/images/one.jpg", "Size": 120},
                    {"Key": "archive/images/two.png", "Size": 345},
                ]
            }
        ]
    )

    result = list_archive_objects(config, client=client)

    assert [(item.key, item.size) for item in result.objects] == [
        ("archive/images/one.jpg", 120),
        ("archive/images/two.png", 345),
    ]


def test_paginator_never_returns_more_than_limit(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)
    client, paginator = paginator_client(
        [
            {"Contents": [{"Key": "one", "Size": 1}, {"Key": "two", "Size": 2}]},
            {
                "Contents": [
                    {"Key": "three", "Size": 3},
                    {"Key": "four", "Size": 4},
                ]
            },
            {"Contents": [{"Key": "five", "Size": 5}, {"Key": "six", "Size": 6}]},
        ]
    )

    result = list_archive_objects(config, client=client, limit=5)

    assert [item.key for item in result.objects] == [
        "one",
        "two",
        "three",
        "four",
        "five",
    ]
    assert paginator.paginate.call_count == 1


def test_cli_distinguishes_empty_prefix_from_auth_failure(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    config = configured_b2(tmp_path, prefix="empty/")
    client, _ = paginator_client([{"Contents": []}])
    monkeypatch.setattr("app.main.load_config", lambda: config)
    monkeypatch.setattr(
        "app.b2_client.boto3.client", lambda *args, **kwargs: client
    )

    assert main(["b2-test"]) == 0
    output = capsys.readouterr().out
    assert "B2 connection successful." in output
    assert "Objects shown: 0" in output
    assert "No objects found" in output
    assert "failed" not in output.lower()


def test_cli_auth_failure_never_prints_secrets(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    config = configured_b2(tmp_path)
    client, paginator = paginator_client([])
    authorization_header = "Authorization: secret-header-value"
    paginator.paginate.side_effect = ClientError(
        {
            "Error": {
                "Code": "InvalidAccessKeyId",
                "Message": (
                    "dummy-key-id-value dummy-application-key-value "
                    + authorization_header
                ),
            },
            "ResponseMetadata": {"HTTPStatusCode": 401},
        },
        "ListObjectsV2",
    )
    monkeypatch.setattr("app.main.load_config", lambda: config)
    monkeypatch.setattr(
        "app.b2_client.boto3.client", lambda *args, **kwargs: client
    )

    assert main(["b2-test"]) == 1
    output = capsys.readouterr().out
    assert "authorization failed" in output
    assert "dummy-key-id-value" not in output
    assert "dummy-application-key-value" not in output
    assert authorization_header not in output


def test_config_repr_redacts_credentials(tmp_path: Path) -> None:
    config = configured_b2(tmp_path)

    rendered = repr(config)

    assert "dummy-key-id-value" not in rendered
    assert "dummy-application-key-value" not in rendered
