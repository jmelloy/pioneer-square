"""Call-scoped provider JSON, captured before normalization and without auth headers."""

import asyncio
import json
import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

try:
    from util.api_latency import ApiCallMetrics, track_api_call
except ImportError:  # pragma: no cover - standalone proxy import layout
    from backend.util.api_latency import ApiCallMetrics, track_api_call


class ProviderCallMetadata(BaseModel):
    provider: str | None = Field(default=None, max_length=128)
    api_method: str | None = Field(default=None, max_length=128)
    region: str | None = Field(
        default=None,
        max_length=128,
        description="Request endpoint region, not cross-region execution.",
    )
    elapsed_ms: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    elapsed_ms_source: Literal["monotonic", "timestamps"] | None = None
    provider_latency_ms: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    http_status: int | None = Field(default=None, ge=100, le=599)
    outcome: Literal["success", "error", "timeout", "cancelled"] | None = None
    error_code: str | None = Field(default=None, max_length=256)
    request_id: str | None = Field(default=None, max_length=256)


_payloads: ContextVar[dict[str, Any] | None] = ContextVar("provider_audit_payloads", default=None)


@contextmanager
def capture_provider_payloads() -> Iterator[dict[str, Any]]:
    payloads: dict[str, Any] = {}
    token = _payloads.set(payloads)
    try:
        yield payloads
    finally:
        _payloads.reset(token)


def record_provider_metadata(metadata: dict[str, Any]) -> None:
    if (payloads := _payloads.get()) is not None:
        values = ProviderCallMetadata.model_validate(metadata).model_dump(exclude_none=True)
        if values:
            payloads.setdefault("metadata", {}).update(values)


def record_provider_error(exc: BaseException) -> None:
    if (payloads := _payloads.get()) is None:
        return
    if isinstance(exc, asyncio.CancelledError):
        outcome = "cancelled"
    elif isinstance(exc, (TimeoutError, httpx.TimeoutException)) or type(exc).__name__ in {
        "APITimeoutError",
        "ReadTimeoutError",
        "ConnectTimeoutError",
    }:
        outcome = "timeout"
    else:
        outcome = "error"
    metadata = payloads.setdefault("metadata", {})
    # Keep a proxy/provider's specific timeout or cancellation when a wrapper raises later.
    if metadata.get("outcome") not in {"error", "timeout", "cancelled"}:
        metadata["outcome"] = outcome
    metadata.setdefault("error_code", type(exc).__name__)


@contextmanager
def track_provider_call(
    provider: str, endpoint: str, method: str, *, region: str | None = None
) -> Iterator[ApiCallMetrics]:
    """Measure the provider call, excluding audit uploads; nested adapters own their timing."""
    start = time.monotonic()
    with track_api_call(provider, endpoint, method=method) as call:
        try:
            yield call
        except BaseException as exc:
            record_provider_error(exc)
            raise
        finally:
            if (payloads := _payloads.get()) is not None:
                metadata = payloads.setdefault("metadata", {})
                values = {
                    "provider": provider,
                    "api_method": method,
                    "elapsed_ms": (time.monotonic() - start) * 1000,
                    "elapsed_ms_source": "monotonic",
                    "outcome": "success",
                }
                if region:
                    values["region"] = region
                if isinstance(call.status_code, int) and 100 <= call.status_code <= 599:
                    values["http_status"] = call.status_code
                # Converse/Responses metadata takes precedence over the outer SDK-shaped wrapper.
                for key, value in values.items():
                    metadata.setdefault(key, value)


def record_provider_request(body: dict[str, Any]) -> None:
    if (payloads := _payloads.get()) is not None:
        payloads["raw_request"] = deepcopy(body)


def record_provider_response(body: dict[str, Any]) -> None:
    if (payloads := _payloads.get()) is not None:
        payloads["raw_response"] = deepcopy(body)
        values: dict[str, Any] = {}
        metrics = body.get("metrics")
        latency = metrics.get("latencyMs") if isinstance(metrics, dict) else None
        if isinstance(latency, (int, float)) and not isinstance(latency, bool):
            if math.isfinite(latency) and latency >= 0:
                values["provider_latency_ms"] = latency
        response_metadata = body.get("ResponseMetadata")
        response_metadata = response_metadata if isinstance(response_metadata, dict) else {}
        if (
            isinstance(response_metadata.get("RequestId"), str)
            and len(response_metadata["RequestId"]) <= 256
        ):
            values["request_id"] = response_metadata["RequestId"]
        status = response_metadata.get("HTTPStatusCode")
        if isinstance(status, int) and 100 <= status <= 599:
            values["http_status"] = status
        error = body.get("Error") or body.get("error") or {}
        if isinstance(error, dict):
            code = error.get("Code") or error.get("code") or error.get("type")
            if isinstance(code, str) and len(code) <= 256:
                values["error_code"] = code
        record_provider_metadata(values)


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
    values: dict[str, Any] = {"http_status": response.status_code}
    request_id = (
        response.headers.get("x-request-id")
        or response.headers.get("request-id")
        or response.headers.get("x-amzn-requestid")
    )
    if request_id and len(request_id) <= 256:
        values["request_id"] = request_id
    record_provider_metadata(values)
    try:
        body = response.json()
        if isinstance(body, dict):
            record_provider_response(body)
    except ValueError:
        pass
