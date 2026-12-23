"""Provider timing, outcome, and invocation correlation remain distinct from audit storage."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from foreman import provider_audit, runner
from foreman.provider_audit import (
    capture_provider_payloads,
    record_http_exchange,
    record_provider_response,
    track_provider_call,
)
from pydantic import ValidationError
from ws_types import ForemanApiResponseMsg


def test_nested_adapter_owns_provider_elapsed_time(monkeypatch):
    ticks = iter([1, 2, 2.025, 4])
    monkeypatch.setattr(provider_audit, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    with capture_provider_payloads() as payloads:
        with track_provider_call("bedrock", "model", "InvokeModel"):
            with track_provider_call("bedrock", "model", "Converse", region="us-east-1") as call:
                call.status_code = 200
                record_provider_response(
                    {"metrics": {"latencyMs": 17}, "ResponseMetadata": {"RequestId": "aws-id"}}
                )
    metadata = payloads["metadata"]
    assert metadata["elapsed_ms"] == pytest.approx(25)
    assert metadata["elapsed_ms_source"] == "monotonic"
    assert metadata["provider_latency_ms"] == 17
    assert metadata["region"] == "us-east-1"
    assert metadata["api_method"] == "Converse"
    assert metadata["request_id"] == "aws-id"
    assert metadata["outcome"] == "success"


@pytest.mark.parametrize(
    "exc,outcome",
    [
        (RuntimeError("no token in error_code"), "error"),
        (httpx.ReadTimeout("slow"), "timeout"),
        (asyncio.CancelledError(), "cancelled"),
    ],
)
def test_provider_failures_are_measured(exc, outcome):
    with capture_provider_payloads() as payloads:
        with pytest.raises(type(exc)):
            with track_provider_call("bedrock", "model", "Converse", region="us-east-1"):
                raise exc
    metadata = payloads["metadata"]
    assert metadata["outcome"] == outcome
    assert metadata["error_code"] == type(exc).__name__
    assert metadata["elapsed_ms"] >= 0
    assert "no token" not in str(metadata)


def test_http_error_keeps_provider_error_code_and_request_id():
    response = httpx.Response(
        429,
        json={"error": {"type": "rate_limit_error"}},
        headers={"request-id": "provider-id"},
        request=httpx.Request("POST", "https://provider.test/messages", json={}),
    )
    with capture_provider_payloads() as payloads:
        with pytest.raises(httpx.HTTPStatusError):
            with track_provider_call("anthropic", "model", "messages.create"):
                record_http_exchange(response)
                response.raise_for_status()
    assert payloads["metadata"]["error_code"] == "rate_limit_error"
    assert payloads["metadata"]["request_id"] == "provider-id"
    assert payloads["metadata"]["http_status"] == 429
    assert payloads["metadata"]["outcome"] == "error"


@pytest.mark.parametrize(
    "metadata", [{"elapsed_ms": -1}, {"elapsed_ms": float("nan")}, {"outcome": "made-up"}]
)
def test_proxy_metadata_is_validated(metadata):
    with pytest.raises(ValidationError):
        ForemanApiResponseMsg(requestId="request", providerMetadata=metadata)


async def test_all_calls_in_one_run_share_an_id_but_next_run_does_not(monkeypatch):
    create = AsyncMock(return_value=7)
    save = AsyncMock()
    response = SimpleNamespace(usage=SimpleNamespace(), content=[], stop_reason="end_turn")
    result = runner._LLMCallResult(response, {}, "provider-id", "bedrock", "model")
    monkeypatch.setattr(runner, "_create_api_request_log", create)
    monkeypatch.setattr(runner, "_save_provider_payloads", save)
    monkeypatch.setattr(runner, "_complete_api_request_log", AsyncMock())
    monkeypatch.setattr(runner, "_call_llm", AsyncMock(return_value=result))
    first = runner.RealLLM(
        "guild", None, "owner", "chat", None, "bedrock", "model", conversation_id=1, guild_pk=3
    )
    second = runner.RealLLM(
        "guild", None, "owner", "chat", None, "bedrock", "model", conversation_id=1
    )
    await first.call(system_blocks=[], messages=[], tools=[])
    await first.call(system_blocks=[], messages=[], tools=[])
    await second.call(system_blocks=[], messages=[], tools=[])
    ids = [call.kwargs["foreman_run_id"] for call in create.await_args_list]
    assert [call.kwargs["guild_pk"] for call in create.await_args_list] == [3, 3, None]
    assert ids[0] == ids[1] == first.foreman_run_id
    assert ids[2] == second.foreman_run_id != ids[0]
    assert all(call.args[1]["metadata"]["outcome"] == "success" for call in save.await_args_list)
