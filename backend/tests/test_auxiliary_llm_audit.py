"""Auxiliary inference must use the same persistent audit as Foreman turns."""

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from foreman import runner, tools
from helpers import _sync_session, insert_guild
from models import ApiRequestLog, Guild
from sqlalchemy import select
from worker_identity import _generate_identity


@pytest.mark.parametrize("operation", ["worker-identity", "review-pr-internal"])
@pytest.mark.parametrize("outcome", ["success", "error", "cancelled"])
async def test_auxiliary_calls_persist_request_and_outcome(client, monkeypatch, operation, outcome):
    _, db_url = client
    guild_slug = f"audit-{operation}-{outcome}"
    insert_guild(db_url, guild_slug)
    with _sync_session(db_url) as db:
        guild_pk = db.scalar(select(Guild.id).where(Guild.slug == guild_slug))
    log_query = select(ApiRequestLog).where(ApiRequestLog.guild_id == guild_pk)
    request_id = f"aux-request-{operation}-{outcome}"
    monkeypatch.delenv("PIONEER_AUDIT_BUCKET", raising=False)
    monkeypatch.setattr(runner, "_load_foreman_config", AsyncMock(return_value={}))
    monkeypatch.setattr(
        runner, "resolve_foreman_client", AsyncMock(return_value=(None, "openai", "audit-model"))
    )
    text = json.dumps(
        {"name": "Rivet"}
        if operation == "worker-identity"
        else {"verdict": "APPROVE", "summary": "- Fits the design.", "comments": []}
    )
    response = {
        "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": 20, "output_tokens": 10},
        "stop_reason": "end_turn",
    }

    async def transport(*args, **kwargs):
        # The request must be committed before the provider is contacted.
        with _sync_session(db_url) as db:
            row = db.scalars(log_query).one()
            assert row.outcome == "pending"
            assert row.messages == kwargs["messages"]
        if outcome == "error":
            raise RuntimeError("provider unavailable")
        if outcome == "cancelled":
            raise asyncio.CancelledError()
        return runner._LLMCallResult(
            runner._ProxyResponse(response), response, request_id, "openai", "audit-model"
        )

    monkeypatch.setattr(runner, "_call_llm", transport)

    async def invoke():
        if operation == "worker-identity":
            return await _generate_identity(guild_slug, "Brass hat.", ["Copper"])
        monkeypatch.setattr(tools, "_gh_api_diff", lambda *args: "+a useful change")
        monkeypatch.setattr(tools, "_gh_api_post", lambda *args: {"id": 42})
        monkeypatch.setattr(tools, "_supersede_prior_bot_reviews", AsyncMock(return_value=0))
        ctx = SimpleNamespace(
            guild_id=guild_slug,
            guild_pk=guild_pk,
            user_id=None,
            conversation_id=None,
            github_token="test-token",
            github_username="review-bot",
            github=SimpleNamespace(get=AsyncMock(return_value={"title": "Useful change"})),
        )
        return await tools._handle_review_pr_internal(
            {"pr_url": "https://github.com/example/repo/pull/1"}, ctx
        )

    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await invoke()
    elif outcome == "error" and operation == "worker-identity":
        with pytest.raises(RuntimeError, match="provider unavailable"):
            await invoke()
    else:
        await invoke()

    with _sync_session(db_url) as db:
        row = db.scalars(log_query).one()
        assert row.guild_id == guild_pk
        assert row.trigger == operation
        assert row.model == "audit-model"
        assert row.outcome == outcome
        assert row.completed_at is not None
        if operation == "worker-identity":
            assert "Brass hat." in row.messages[0]["content"]
            assert "Copper" in row.messages[0]["content"]
        else:
            assert "Useful change" in row.messages[0]["content"]
        if outcome == "success":
            assert row.response == response
            assert row.request_id == request_id
            assert row.input_tokens == 20
            assert row.output_tokens == 10
        else:
            assert row.error_code == (
                "CancelledError" if outcome == "cancelled" else "RuntimeError"
            )


@pytest.mark.parametrize(
    ("transport", "expected_callers"),
    [
        ("_call_llm", [("foreman/runner.py", "call")]),
        ("call_anthropic", [("foreman/runner.py", "_call_llm")]),
        ("call_foreman_api_proxy", [("foreman/runner.py", "_call_llm")]),
        ("call_openai_compatible", []),
    ],
)
def test_backend_transport_is_only_called_by_audited_wrapper(transport, expected_callers):
    root = Path(__file__).resolve().parents[1]
    callers = []
    for path in root.rglob("*.py"):
        if "tests" in path.relative_to(root).parts:
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for call in ast.walk(node):
                    if not isinstance(call, ast.Call):
                        continue
                    name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
                    if name == transport:
                        callers.append((str(path.relative_to(root)), node.name))
    assert sorted(callers) == expected_callers
