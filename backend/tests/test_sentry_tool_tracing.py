"""Tool child spans use the real SDK with an in-memory transport, never the network."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import auth_deps
import pytest
import sentry_sdk
from foreman import tools
from sentry_sdk.transport import Transport


class MemoryTransport(Transport):
    def __init__(self):
        super().__init__()
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)

    def spans(self):
        sentry_sdk.flush()
        return [
            span
            for envelope in self.envelopes
            for item in envelope.items
            if item.headers["type"] == "span"
            for span in json.loads(item.get_bytes())["items"]
        ]

    def serialized(self):
        return b"\n".join(envelope.serialize() for envelope in self.envelopes)


@pytest.fixture
def monitoring():
    previous_client = sentry_sdk.get_global_scope().client
    transport = MemoryTransport()
    sentry_sdk.init(
        dsn="https://public@example.invalid/1",
        transport=transport,
        traces_sample_rate=1.0,
        default_integrations=False,
        enable_backpressure_handling=False,
    )
    try:
        yield transport
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(previous_client)


@pytest.fixture
def tool_sessions(monkeypatch):
    sessions = []

    async def get_db():
        db = AsyncMock()
        db.get.return_value = SimpleNamespace(guild_id=12)
        sessions.append(db)
        return db

    monkeypatch.setattr(tools, "get_db", get_db)
    monkeypatch.setattr(auth_deps, "get_guild_pk", AsyncMock(return_value=12))
    return sessions


def tool_call(name, call_id="tool-call"):
    return SimpleNamespace(name=name, id=call_id, input={"private": "PRIVATE_TOOL_ARGUMENT"})


async def test_exec_tools_parallel_spans_share_turn_parent(monitoring, tool_sessions, monkeypatch):
    entered = []
    both_entered = asyncio.Event()

    async def handler(inp, ctx):
        assert inp == {"private": "PRIVATE_TOOL_ARGUMENT"}
        assert ctx.guild_id == "g1"
        assert ctx.conversation_id == 23
        assert ctx.user_id == "user-1"
        assert tools._api_calls_ctx.get() == []
        entered.append(ctx.db)
        if len(entered) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=1)
        tools._record_api_call("/private-path", 200, {"x-github-request-id": "PRIVATE_REQUEST_ID"})
        return "PRIVATE_TOOL_RESULT", False

    names = ["get_task_status", "schedule_check_in"]
    for name in names:
        monkeypatch.setitem(
            tools._TOOL_REGISTRY, name, tools.ForemanTool(name, tools._CTX_DB, handler)
        )
    original_context = tools._api_calls_ctx.get()
    with sentry_sdk.start_span(name="Foreman turn") as parent:
        results = await tools.exec_tools(
            "g1",
            [tool_call(name, str(index)) for index, name in enumerate(names)],
            "user-1",
            conversation_id=23,
        )
        assert sentry_sdk.get_current_span() is parent

    spans = monitoring.spans()
    children = [span for span in spans if span["name"].startswith("execute_tool ")]
    assert len(children) == 2
    assert {span["trace_id"] for span in children} == {parent.trace_id}
    assert {span["parent_span_id"] for span in children} == {parent.span_id}
    assert len({span["span_id"] for span in children}) == 2
    assert {span["attributes"]["gen_ai.tool.name"]["value"] for span in children} == set(names)
    for child in children:
        attributes = child["attributes"]
        assert attributes["sentry.op"]["value"] == "gen_ai.execute_tool"
        assert attributes["gen_ai.operation.name"]["value"] == "execute_tool"
        assert attributes["pioneer.guild_id"]["value"] == "g1"
        assert attributes["pioneer.conversation_id"]["value"] == "23"
        assert child["status"] == "ok"
    assert [result["tool_use_id"] for result in results] == ["0", "1"]
    assert all(result["content"] == "PRIVATE_TOOL_RESULT" for result in results)
    assert all(len(result["api_calls"]) == 1 for result in results)
    assert len(tool_sessions) == 3
    assert len(entered) == 2
    assert entered[0] is not entered[1]
    assert tool_sessions[0] not in entered
    for db in tool_sessions:
        db.close.assert_awaited_once()
    assert tools._api_calls_ctx.get() is original_context
    payload = monitoring.serialized()
    for private in (
        b"PRIVATE_TOOL_ARGUMENT",
        b"PRIVATE_TOOL_RESULT",
        b"PRIVATE_REQUEST_ID",
        b"/private-path",
    ):
        assert private not in payload


@pytest.mark.parametrize("raises", [False, True])
async def test_exec_one_tool_failure_status_excludes_error_text(
    monitoring, tool_sessions, monkeypatch, raises
):
    async def handler(inp, ctx):
        if raises:
            raise RuntimeError("PRIVATE_TOOL_ERROR")
        return "PRIVATE_TOOL_ERROR", True

    name = "get_task_status"
    monkeypatch.setitem(tools._TOOL_REGISTRY, name, tools.ForemanTool(name, tools._CTX_DB, handler))
    with sentry_sdk.start_span(name="Foreman turn"):
        result = await tools._exec_one_tool("g1", tool_call(name))

    assert result["is_error"] is True
    assert "PRIVATE_TOOL_ERROR" in result["content"]
    child = next(span for span in monitoring.spans() if span["name"] == f"execute_tool {name}")
    assert child["status"] == "error"
    assert "pioneer.conversation_id" not in child["attributes"]
    assert b"PRIVATE_TOOL_ERROR" not in monitoring.serialized()
    assert b"PRIVATE_TOOL_ARGUMENT" not in monitoring.serialized()
    tool_sessions[0].close.assert_awaited_once()


async def test_exec_one_tool_unknown_name_is_private(monitoring, monkeypatch):
    get_db = AsyncMock()
    monkeypatch.setattr(tools, "get_db", get_db)
    original_context = tools._api_calls_ctx.get()
    with sentry_sdk.start_span(name="Foreman turn") as parent:
        result = await tools._exec_one_tool("g1", tool_call("PRIVATE_UNKNOWN_TOOL"))

    assert result["is_error"] is True
    assert "PRIVATE_UNKNOWN_TOOL" in result["content"]
    child = next(span for span in monitoring.spans() if span["name"] == "execute_tool unknown")
    assert child["attributes"]["gen_ai.tool.name"]["value"] == "unknown"
    assert child["parent_span_id"] == parent.span_id
    assert child["status"] == "error"
    assert b"PRIVATE_UNKNOWN_TOOL" not in monitoring.serialized()
    assert b"PRIVATE_TOOL_ARGUMENT" not in monitoring.serialized()
    get_db.assert_not_awaited()
    assert tools._api_calls_ctx.get() is original_context
