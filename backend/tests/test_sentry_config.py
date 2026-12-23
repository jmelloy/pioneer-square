"""Sentry configuration and payload checks using an in-memory transport only."""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import Mock
from uuid import uuid4

import anthropic
import httpx
import pytest
import sentry_config
import sentry_sdk
from fastapi import FastAPI, Request
from foreman.run import ForemanRun
from sentry_sdk.transport import Transport
from starlette.testclient import TestClient
from test_foreman_run import (
    FakeHistory,
    FakeLLM,
    RecordingJournal,
    ScriptedToolExecutor,
    _run_config,
    _text_block,
)


class MemoryTransport(Transport):
    def __init__(self):
        super().__init__()
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)

    def payloads(self, item_type):
        return [
            json.loads(item.get_bytes())
            for envelope in self.envelopes
            for item in envelope.items
            if item.headers["type"] == item_type
        ]

    def spans(self):
        return [
            {
                **span,
                "attributes": {key: value["value"] for key, value in span["attributes"].items()},
            }
            for payload in self.payloads("span")
            for span in payload["items"]
        ]

    def serialized(self):
        return b"\n".join(envelope.serialize() for envelope in self.envelopes)


@pytest.fixture
def monitoring(monkeypatch):
    previous_client = sentry_sdk.get_global_scope().client
    transport = MemoryTransport()
    real_init = sentry_sdk.init

    def init_with_memory_transport(**options):
        real_init(**options, transport=transport, enable_backpressure_handling=False)

    monkeypatch.setattr(sentry_sdk, "init", init_with_memory_transport)
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "development")
    sentry_config.init_sentry()
    yield transport
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(previous_client)


@pytest.mark.parametrize("dsn", [None, ""])
def test_init_sentry_without_dsn_is_noop(monkeypatch, dsn):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    if dsn is not None:
        monkeypatch.setenv("SENTRY_DSN", dsn)
    init = Mock()
    monkeypatch.setattr(sentry_sdk, "init", init)
    sentry_config.init_sentry()
    init.assert_not_called()


@pytest.mark.parametrize(
    ("environment", "expected_environment", "rate"),
    [
        (None, "production", 0.1),
        ("", "production", 0.1),
        ("production", "production", 0.1),
        ("staging", "staging", 0.1),
        ("development", "development", 1.0),
    ],
)
def test_init_sentry_environment_release_and_sampling(
    monkeypatch, environment, expected_environment, rate
):
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.delenv("SENTRY_ENVIRONMENT", raising=False)
    if environment is not None:
        monkeypatch.setenv("SENTRY_ENVIRONMENT", environment)
    monkeypatch.setenv("SENTRY_RELEASE", "backend@test-release")
    init = Mock()
    monkeypatch.setattr(sentry_sdk, "init", init)
    monkeypatch.setattr(sentry_sdk.logger, "info", Mock())
    sentry_config.init_sentry()
    options = init.call_args.kwargs
    assert options["dsn"] == "https://public@example.invalid/1"
    assert options["environment"] == expected_environment
    assert options["release"] == "backend@test-release"
    assert options["traces_sample_rate"] == rate


def test_fastapi_errors_and_traces_exclude_request_content_and_locals(monitoring):
    secret = uuid4().hex
    app = FastAPI()

    @app.post("/test-error")
    async def test_error(request: Request):
        private_local = await request.json()
        assert private_local
        raise RuntimeError("Sentry in-memory test error")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            f"/test-error?query={secret}",
            json={"prompt": secret},
            headers={"X-Private": secret, "Cookie": f"session={secret}"},
        )
    assert response.status_code == 500
    sentry_sdk.flush()
    events = monitoring.payloads("event")
    assert len(events) == 1
    assert events[0]["exception"]["values"][-1]["value"] == "Sentry in-memory test error"
    assert not events[0].get("user")
    assert not events[0].get("breadcrumbs", {}).get("values")
    assert monitoring.payloads("span")
    payload = monitoring.serialized()
    assert secret.encode() not in payload
    assert any(
        "raise RuntimeError" in frame.get("context_line", "")
        for exception in events[0]["exception"]["values"]
        for frame in exception["stacktrace"]["frames"]
    )
    for exception in events[0]["exception"]["values"]:
        for frame in exception["stacktrace"]["frames"]:
            assert not frame.get("vars")


def test_outgoing_http_spans_exclude_query_strings(monitoring):
    secret = uuid4().hex
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200))) as client:
        with sentry_sdk.start_span(name="HTTP privacy check"):
            client.get(f"https://example.invalid/api?query={secret}")
    sentry_sdk.flush()
    assert monitoring.payloads("span")
    assert secret.encode() not in monitoring.serialized()


def test_init_sentry_disables_sensitive_collection(monitoring):
    options = sentry_sdk.get_client().options
    assert options["max_request_body_size"] == "never"
    assert options["max_breadcrumbs"] == 0
    collection = options["data_collection"]
    for category in ("user_info", "database_query_data", "stack_frame_variables", "queues"):
        assert collection[category] is False
    assert collection["http_bodies"] == []
    assert collection["gen_ai"] == {"inputs": False, "outputs": False}
    assert collection["mcp"] == {"inputs": False, "outputs": False}
    assert collection["graphql"] == {"document": False, "variables": False}
    assert collection["frame_context_lines"] == 5


def test_only_explicit_sdk_logs_are_exported(monitoring):
    logging.getLogger("foreman").error("PRIVATE_EXISTING_LOG")
    sentry_sdk.logger.info("Safe explicit monitoring log")
    sentry_sdk.flush()
    payload = monitoring.serialized()
    assert b"Backend Sentry monitoring initialized" in payload
    assert b"Safe explicit monitoring log" in payload
    assert b"PRIVATE_EXISTING_LOG" not in payload
    assert not monitoring.payloads("event")


def test_anthropic_spans_keep_usage_without_prompts_or_responses(monitoring, monkeypatch):
    response = anthropic.types.Message(
        id="msg_test",
        type="message",
        role="assistant",
        model="claude-sonnet-4-6",
        content=[{"type": "text", "text": "PRIVATE_RESPONSE"}],
        stop_reason="end_turn",
        stop_sequence=None,
        usage={"input_tokens": 12, "output_tokens": 7},
    )

    with anthropic.Anthropic(api_key="not-a-real-key") as client:
        # Mock the request boundary, not the SDK's version-dependent HTTP transport.
        monkeypatch.setattr(client, "post", Mock(return_value=response))
        with sentry_sdk.start_span(name="AI privacy check"):
            client.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=20,
                system="PRIVATE_SYSTEM",
                messages=[{"role": "user", "content": "PRIVATE_PROMPT"}],
            )
    sentry_sdk.flush()
    payload = monitoring.serialized()
    assert b"gen_ai.usage.input_tokens" in payload
    assert b"gen_ai.usage.output_tokens" in payload
    assert b"claude-sonnet-4-6" in payload
    for secret in (b"PRIVATE_RESPONSE", b"PRIVATE_SYSTEM", b"PRIVATE_PROMPT", b"not-a-real-key"):
        assert secret not in payload
    assert "fastapi" in sentry_sdk.get_client().integrations
    assert "anthropic" in sentry_sdk.get_client().integrations
    assert "boto3" in sentry_sdk.get_client().integrations


def _traced_foreman_run(guild_id, conversation_id, task_id, llm=None):
    return ForemanRun(
        _run_config(guild_id=guild_id, conversation_id=conversation_id, task_id=task_id),
        llm=llm or FakeLLM([[_text_block("PRIVATE_RESPONSE")]]),
        tools=ScriptedToolExecutor({}),
        journal=RecordingJournal(),
        history=FakeHistory(),
    )


async def _execute_traced_run(run):
    await run.execute(
        "PRIVATE_PROMPT", system_blocks=[], state_preamble="", audit_system="PRIVATE_SYSTEM"
    )


def test_http_requests_without_trace_headers_have_distinct_traces(monitoring, monkeypatch):
    # The instrumented in-process test client must not add its own parent trace headers.
    monkeypatch.setitem(sentry_sdk.get_client().options, "trace_propagation_targets", [])
    app = FastAPI()

    @app.get("/trace-boundary")
    async def trace_boundary(request: Request):
        assert "sentry-trace" not in request.headers
        return {"trace_id": sentry_sdk.get_current_span().trace_id}

    with TestClient(app) as client:
        first = client.get("/trace-boundary")
        second = client.get("/trace-boundary")
    assert first.status_code == second.status_code == 200
    assert first.json()["trace_id"] != second.json()["trace_id"]


async def test_sequential_foreman_turns_start_separate_traces_and_restore_parent(monitoring):
    with sentry_sdk.start_span(name="Long-lived WebSocket") as parent:
        for conversation_id in (10, 20):
            await _execute_traced_run(_traced_foreman_run("g1", conversation_id, "t1"))
            assert sentry_sdk.get_current_span() is parent
            assert "pioneer.conversation_id" not in sentry_sdk.get_isolation_scope()._tags
    sentry_sdk.flush()
    spans = monitoring.spans()
    roots = [s for s in spans if s["name"] == "invoke_agent Foreman"]
    assert len(roots) == 2
    assert len({s["trace_id"] for s in roots}) == 2
    assert all(s["trace_id"] != parent.trace_id for s in roots)
    for root in roots:
        assert not root.get("parent_span_id")
        assert root["attributes"]["pioneer.guild_id"] == "g1"
        assert root["attributes"]["pioneer.task_id"] == "t1"
        conversation_id = root["attributes"]["pioneer.conversation_id"]
        assert root["attributes"]["gen_ai.conversation.id"] == conversation_id
        children = [s for s in spans if s.get("parent_span_id") == root["span_id"]]
        assert any(s["attributes"]["sentry.op"] == "foreman.llm" for s in children)
    payload = monitoring.serialized()
    for private in (b"PRIVATE_PROMPT", b"PRIVATE_RESPONSE", b"PRIVATE_SYSTEM"):
        assert private not in payload


async def test_concurrent_foreman_turns_do_not_mix_identifiers(monitoring):
    class YieldingLLM(FakeLLM):
        async def call(self, **kwargs):
            await asyncio.sleep(0)
            sentry_sdk.capture_message("Turn context check")
            return await super().call(**kwargs)

    runs = [
        _traced_foreman_run(
            f"g{i}", i, f"t{i}", llm=YieldingLLM([[_text_block("PRIVATE_RESPONSE")]])
        )
        for i in (1, 2)
    ]
    await asyncio.gather(*(_execute_traced_run(run) for run in runs))
    sentry_sdk.flush()
    events = monitoring.payloads("event")
    assert len(events) == 2
    roots = [s for s in monitoring.spans() if s["name"] == "invoke_agent Foreman"]
    assert len(roots) == 2
    for i in (1, 2):
        event = next(e for e in events if e["tags"]["pioneer.guild_id"] == f"g{i}")
        root = next(s for s in roots if s["attributes"]["pioneer.guild_id"] == f"g{i}")
        assert event["tags"]["pioneer.conversation_id"] == str(i)
        assert event["tags"]["pioneer.task_id"] == f"t{i}"
        assert event["contexts"]["trace"]["trace_id"] == root["trace_id"]


@pytest.mark.parametrize("error", [RuntimeError("Model unavailable"), asyncio.CancelledError()])
async def test_failed_foreman_turn_restores_trace_and_scope(monitoring, error):
    class FailingLLM:
        async def call(self, **kwargs):
            raise error

    with sentry_sdk.start_span(name="Caller") as parent:
        with pytest.raises(type(error)):
            await _execute_traced_run(_traced_foreman_run("g1", 1, "t1", llm=FailingLLM()))
        assert sentry_sdk.get_current_span() is parent
        assert "pioneer.task_id" not in sentry_sdk.get_isolation_scope()._tags
    sentry_sdk.flush()
    roots = [s for s in monitoring.spans() if s["name"] == "invoke_agent Foreman"]
    assert len(roots) == 1
    assert roots[0]["status"] == "error"


async def test_guild_turn_does_not_inherit_task_or_conversation_tags(monitoring):
    class ObservingLLM(FakeLLM):
        async def call(self, **kwargs):
            sentry_sdk.capture_message("Guild turn context check")
            return await super().call(**kwargs)

    with sentry_sdk.isolation_scope() as outer:
        outer.set_tags({"pioneer.task_id": "old-task", "pioneer.conversation_id": "99"})
        run = _traced_foreman_run(
            "g1", None, None, llm=ObservingLLM([[_text_block("PRIVATE_RESPONSE")]])
        )
        await _execute_traced_run(run)
        sentry_sdk.flush()
        event = monitoring.payloads("event")[0]
        assert "pioneer.task_id" not in event["tags"]
        assert "pioneer.conversation_id" not in event["tags"]
        assert outer._tags["pioneer.task_id"] == "old-task"
