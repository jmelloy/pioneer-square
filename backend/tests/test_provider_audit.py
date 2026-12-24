"""Provider audit capture preserves JSON before normalization without leaking auth headers."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from foreman.llm import call_anthropic, call_openai_compatible, openai_response_to_anthropic
from foreman.provider_audit import (
    capture_provider_payloads,
    record_provider_request,
    record_provider_response,
)
from foreman.providers.bedrock import (
    BedrockNativeClient,
    converse_response_to_anthropic,
    responses_output_to_anthropic,
)


def test_converse_preserves_cache_usage():
    response = {
        "usage": {
            "inputTokens": 100,
            "outputTokens": 5,
            "cacheReadInputTokens": 80,
            "cacheWriteInputTokens": 20,
        }
    }
    assert converse_response_to_anthropic(response, "kimi")["usage"] == {
        "input_tokens": 100,
        "output_tokens": 5,
        "cache_read_input_tokens": 80,
        "cache_creation_input_tokens": 20,
    }


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_openai_cached_tokens_are_not_double_counted(api):
    if api == "chat":
        usage = {"prompt_tokens": 100, "completion_tokens": 5}
        usage["prompt_tokens_details"] = {"cached_tokens": 80}
        response = openai_response_to_anthropic(
            {"choices": [{"message": {"content": "ok"}}], "usage": usage}, "model"
        )
    else:
        usage = {"input_tokens": 100, "output_tokens": 5}
        usage["input_tokens_details"] = {"cached_tokens": 80}
        response = responses_output_to_anthropic({"usage": usage}, "model")
    assert response["usage"]["input_tokens"] == 20
    assert response["usage"]["cache_read_input_tokens"] == 80


async def test_capture_is_scoped_to_each_concurrent_call():
    async def capture(value):
        with capture_provider_payloads() as payloads:
            body = {"messages": [value]}
            record_provider_request(body)
            body["messages"].append("mutated")
            await asyncio.sleep(0)
            record_provider_response({"usage": {"inputTokens": value}})
        return payloads

    first, second = await asyncio.gather(capture(1), capture(2))
    assert first == {
        "raw_request": {"messages": [1]},
        "raw_response": {"usage": {"inputTokens": 1}},
    }
    assert second["raw_request"] == {"messages": [2]}
    record_provider_response({"outside": True})
    assert "outside" not in first["raw_response"]


async def test_native_capture_keeps_wire_request_and_unstripped_response(monkeypatch):
    response = {
        "output": {"message": {"content": [{"text": "<think>private reasoning</think>answer"}]}},
        "usage": {"inputTokens": 2, "cacheReadInputTokens": 80, "cacheWriteInputTokens": 20},
        "provider_extension": {"keep": True},
    }
    client = MagicMock()
    client.converse.return_value = response
    monkeypatch.setattr("foreman.providers.bedrock._get_client", lambda *args: client)
    with capture_provider_payloads() as payloads:
        parsed, _ = await call_anthropic(
            BedrockNativeClient("us-east-1"),
            model="moonshotai.kimi-k2.5",
            max_tokens=10,
            messages=[{"role": "user", "content": "hello"}],
        )
    assert payloads["raw_request"] == client.converse.call_args.kwargs
    assert "inferenceConfig" in payloads["raw_request"]
    assert payloads["raw_response"] == response
    assert parsed.content[0].text == "answer"
    assert parsed.usage.cache_read_input_tokens == 80


async def test_anthropic_capture_uses_http_bodies_not_model_dump():
    request_body = {"model": "claude", "messages": [], "max_tokens": 10}
    response_body = {"usage": {"input_tokens": 2}, "provider_extension": True}
    http_response = httpx.Response(
        200,
        json=response_body,
        request=httpx.Request(
            "POST",
            "https://anthropic.test/messages",
            json=request_body,
            headers={"Authorization": "secret"},
        ),
    )
    parsed = SimpleNamespace(usage=SimpleNamespace(input_tokens=2, output_tokens=0))
    raw = SimpleNamespace(parse=lambda: parsed, http_response=http_response, headers={})
    client = SimpleNamespace(
        messages=SimpleNamespace(
            with_raw_response=SimpleNamespace(create=AsyncMock(return_value=raw))
        )
    )
    with capture_provider_payloads() as payloads:
        await call_anthropic(client, model="claude", max_tokens=10)
    assert payloads["raw_request"] == request_body
    assert payloads["raw_response"] == response_body
    assert payloads["metadata"]["provider"] == "anthropic"
    assert payloads["metadata"]["api_method"] == "messages.create"
    assert payloads["metadata"]["elapsed_ms"] >= 0
    assert "secret" not in str(payloads)


async def test_openai_capture_preserves_error_payload_without_auth():
    response_body = {"error": {"message": "rate limited", "type": "rate_limit"}}
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(429, json=response_body))
    )
    async with client:
        with capture_provider_payloads() as payloads:
            with pytest.raises(httpx.HTTPStatusError):
                await call_openai_compatible(
                    client,
                    model="model",
                    max_tokens=10,
                    base_url="https://openai.test/v1",
                    api_key="secret",
                )
    assert payloads["raw_response"] == response_body
    assert payloads["raw_request"]["model"] == "model"
    assert "secret" not in str(payloads)
