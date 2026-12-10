"""Unit tests for ECS detection in logging_config."""

from __future__ import annotations

import logging

import logging_config
import pytest

_ECS_ENV_VARS = [
    "ECS_CONTAINER_METADATA_URI",
    "ECS_CONTAINER_METADATA_URI_V4",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_EXECUTION_ENV",
]


@pytest.mark.parametrize(
    "url", ["/ws/guild?token=secret%20token", "/ws/guild?x=1&token=secret%20token&y=2"]
)
def test_upgrade_logs_redact_query_credentials(url):
    record = logging.LogRecord(
        "uvicorn.error", logging.INFO, "", 1, "WebSocket %s [accepted]", (url,), None
    )
    assert logging_config.RedactQueryTokens().filter(record)
    assert "secret" not in record.getMessage()
    assert "token=[REDACTED]" in record.getMessage()
    config = logging_config.get_logging_config()
    assert all(
        "redact_query_tokens" in handler["filters"] for handler in config["handlers"].values()
    )


def _clear_ecs_env(monkeypatch):
    for name in _ECS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_running_on_ecs_false_when_no_env_vars(monkeypatch):
    _clear_ecs_env(monkeypatch)
    assert logging_config.running_on_ecs() is False
    assert logging_config.default_log_format() == "colored"


def test_running_on_ecs_true_for_metadata_uri(monkeypatch):
    _clear_ecs_env(monkeypatch)
    monkeypatch.setenv("ECS_CONTAINER_METADATA_URI", "http://169.254.170.2/v3/x")
    assert logging_config.running_on_ecs() is True
    assert logging_config.default_log_format() == "plain"


def test_running_on_ecs_true_for_metadata_uri_v4(monkeypatch):
    _clear_ecs_env(monkeypatch)
    monkeypatch.setenv("ECS_CONTAINER_METADATA_URI_V4", "http://169.254.170.2/v4/x")
    assert logging_config.running_on_ecs() is True


def test_running_on_ecs_true_for_container_credentials(monkeypatch):
    _clear_ecs_env(monkeypatch)
    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "/v2/credentials/x")
    assert logging_config.running_on_ecs() is True


def test_running_on_ecs_true_for_execution_env(monkeypatch):
    _clear_ecs_env(monkeypatch)
    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_ECS_FARGATE")
    assert logging_config.running_on_ecs() is True


def test_running_on_ecs_false_for_unrelated_execution_env(monkeypatch):
    _clear_ecs_env(monkeypatch)
    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_Lambda_python3.11")
    assert logging_config.running_on_ecs() is False
