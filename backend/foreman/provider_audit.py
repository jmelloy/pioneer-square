"""Call-scoped provider JSON, captured before normalization and without auth headers."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import Any

import httpx

_payloads: ContextVar[dict[str, Any] | None] = ContextVar("provider_audit_payloads", default=None)


@contextmanager
def capture_provider_payloads() -> Iterator[dict[str, Any]]:
    payloads: dict[str, Any] = {}
    token = _payloads.set(payloads)
    try:
        yield payloads
    finally:
        _payloads.reset(token)


def record_provider_request(body: dict[str, Any]) -> None:
    if (payloads := _payloads.get()) is not None:
        payloads["raw_request"] = deepcopy(body)


def record_provider_response(body: dict[str, Any]) -> None:
    if (payloads := _payloads.get()) is not None:
        payloads["raw_response"] = deepcopy(body)


def record_http_request(request: httpx.Request) -> None:
    if _payloads.get() is None:
        return
    try:
        body = json.loads(request.content)
        if isinstance(body, dict):
            record_provider_request(body)
    except (ValueError, RuntimeError):
        pass


def record_http_exchange(response: httpx.Response) -> None:
    """Capture JSON bodies only; never copy authorization headers into the audit record."""
    if _payloads.get() is None:
        return
    try:
        record_http_request(response.request)
    except RuntimeError:
        pass
    try:
        body = response.json()
        if isinstance(body, dict):
            record_provider_response(body)
    except ValueError:
        pass
