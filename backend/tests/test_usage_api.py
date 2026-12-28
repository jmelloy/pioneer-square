"""Tests for the Claude usage reporting routes (routes/usage.py).

Requires the postgres-test container (localhost:5433); see CLAUDE.md.
"""

from __future__ import annotations

from datetime import UTC, datetime

import events as events_module
import pytest
from helpers import (
    _sync_session,
    insert_conversation,
    insert_guild,
    insert_task,
    insert_worker,
    make_auth_token,
)
from models import ApiRequestLog, ConversationTask, Guild
from sqlmodel import select


def _auth(db_url: str) -> dict:
    return {"Authorization": f"Bearer {make_auth_token(db_url)}"}


def _sample_records() -> list[dict]:
    return [
        {
            "kind": "api_call",
            "call_index": 0,
            "model": "claude-opus-4-8",
            "input_tokens": 5,
            "output_tokens": 7,
            "cache_read_input_tokens": 1,
            "cache_creation_input_tokens": 2,
        },
        {
            "kind": "api_call",
            "call_index": 1,
            "model": "claude-opus-4-8",
            "input_tokens": 3,
            "output_tokens": 4,
        },
        {
            "kind": "result",
            "model": "claude-opus-4-8",
            "input_tokens": 100,
            "output_tokens": 11,
            "cost_usd": 0.5,
            "num_turns": 2,
            "stop_reason": "success",
        },
    ]


def test_report_usage_stores_rows_and_broadcasts(client, monkeypatch):
    test_client, db_url = client
    insert_guild(db_url, "guseu1")
    insert_worker(db_url, "guseu1", "w-use01")
    insert_task(db_url, "guseu1", "t-use01", worker_id="w-use01")

    captured: list[tuple[str, dict]] = []

    async def _fake_broadcast(guild_id, message, exclude=None):
        captured.append((guild_id, message))

    monkeypatch.setattr(events_module, "broadcast", _fake_broadcast)

    resp = test_client.post(
        "/guilds/guseu1/usage",
        json={
            "task_id": "t-use01",
            "worker_id": "w-use01",
            "session_id": "sess-1",
            "repo": "owner/repo",
            "reporter": "tok/w-use01",
            "records": _sample_records(),
        },
        headers=_auth(db_url),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"stored": 3}

    # Broadcast carried the summed-vs-reported discrepancy.
    assert len(captured) == 1
    _, msg = captured[0]
    assert msg["type"] == "claude-usage"
    assert msg["taskId"] == "t-use01"
    assert msg["apiCalls"] == 2
    assert msg["summedInputTokens"] == 8
    assert msg["reportedInputTokens"] == 100
    assert msg["costUsd"] == 0.5
    assert msg["stopReason"] == "success"


def test_list_usage_returns_rows(client):
    test_client, db_url = client
    insert_guild(db_url, "guseu2")
    insert_worker(db_url, "guseu2", "w-use02")
    insert_task(db_url, "guseu2", "t-use02", worker_id="w-use02")

    post = test_client.post(
        "/guilds/guseu2/usage",
        json={"task_id": "t-use02", "worker_id": "w-use02", "records": _sample_records()},
        headers=_auth(db_url),
    )
    assert post.status_code == 200, post.text

    resp = test_client.get("/guilds/guseu2/usage", headers=_auth(db_url))
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert len(rows) == 3
    kinds = sorted(r["kind"] for r in rows)
    assert kinds == ["api_call", "api_call", "result"]
    result_row = next(r for r in rows if r["kind"] == "result")
    assert result_row["cost_usd"] == 0.5
    assert result_row["num_turns"] == 2

    # Filtering by an unrelated task returns nothing.
    empty = test_client.get("/guilds/guseu2/usage?task_id=t-nope", headers=_auth(db_url))
    assert empty.status_code == 200
    assert empty.json() == []


def test_report_usage_unknown_guild_404(client):
    test_client, db_url = client
    resp = test_client.post(
        "/guilds/nope01/usage",
        json={"task_id": "t-x", "records": _sample_records()},
        headers=_auth(db_url),
    )
    assert resp.status_code == 404


def test_report_usage_requires_auth(client):
    test_client, db_url = client
    insert_guild(db_url, "guseu3")
    resp = test_client.post(
        "/guilds/guseu3/usage",
        json={"task_id": "t-x", "records": _sample_records()},
    )
    assert resp.status_code == 401


def test_report_usage_empty_records_noop(client):
    test_client, db_url = client
    insert_guild(db_url, "guseu4")
    resp = test_client.post(
        "/guilds/guseu4/usage",
        json={"task_id": "t-x", "records": []},
        headers=_auth(db_url),
    )
    assert resp.status_code == 200
    assert resp.json() == {"stored": 0}


def _report(
    test_client, guild_id, task_id, records, headers, session_id="shared-session", marked=True
):
    if marked:
        records = [{"kind": "run_start"}, *records]
    response = test_client.post(
        f"/guilds/{guild_id}/usage",
        json={"task_id": task_id, "session_id": session_id, "records": records},
        headers=headers,
    )
    assert response.status_code == 200, response.text


def _summary(test_client, guild_id, headers, **scope):
    response = test_client.get(f"/guilds/{guild_id}/usage/summary", params=scope, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _foreman(db_url, guild_id, **values):
    with _sync_session(db_url) as session:
        guild_pk = session.scalar(select(Guild.id).where(Guild.slug == guild_id))
        row = ApiRequestLog(
            guild_id=guild_pk,
            created_at=datetime.now(UTC),
            model="foreman-model",
            **values,
        )
        session.add(row)
        session.commit()
        return row.id


def test_usage_summary_worker_models_result_fallback_and_reconciliation(client):
    test_client, db_url = client
    insert_guild(db_url, "gsum01")
    insert_task(db_url, "gsum01", "t-sum01")
    headers = _auth(db_url)
    records = _sample_records()
    records[1]["model"] = "another-model"
    _report(test_client, "gsum01", "t-sum01", records, headers)
    # A follow-up resumes the same session but is a distinct reported run.
    _report(
        test_client,
        "gsum01",
        "t-sum01",
        [
            {
                "kind": "result",
                "model": "fallback-model",
                "input_tokens": 20,
                "output_tokens": 10,
                "cache_read_input_tokens": 4,
                "cache_creation_input_tokens": 3,
                "cost_usd": 0.25,
            }
        ],
        headers,
    )
    summary = _summary(test_client, "gsum01", headers, task_id="t-sum01")
    assert summary["currency"] == "USD"
    assert summary["input_tokens"] == 28
    assert summary["output_tokens"] == 21
    assert summary["cache_read_tokens"] == 5
    assert summary["cache_write_tokens"] == 5
    assert summary["estimated_cost"] == summary["known_cost"] == 0.75
    assert summary["pricing_complete"] is summary["usage_complete"] is True
    assert len(summary["contributions"]) == 2
    mixed, fallback = summary["contributions"]
    assert mixed["model"] is None
    assert mixed["models"] == ["another-model", "claude-opus-4-8"]
    assert fallback["model"] == "fallback-model"
    assert mixed["input_tokens"] == 8  # Not the result's 100, nor 108.
    assert mixed["source"] == "worker"
    assert mixed["task_id"] == "t-sum01"
    assert mixed["session_id"] == fallback["session_id"] == "shared-session"
    assert mixed["id"] != fallback["id"]
    for _ in range(3):
        assert _summary(test_client, "gsum01", headers, task_id="t-sum01") == summary
    # A reconnect fetch replaces the snapshot; the old run is not counted twice.
    _report(test_client, "gsum01", "t-sum01", [{"kind": "result", "input_tokens": 2}], headers)
    refreshed = _summary(test_client, "gsum01", headers, task_id="t-sum01")
    assert refreshed["input_tokens"] == 30
    assert refreshed["known_cost"] == 0.75
    assert refreshed["estimated_cost"] is None
    assert refreshed["usage_complete"] is True
    assert refreshed["pricing_complete"] is False
    assert len(refreshed["contributions"]) == 3
    assert refreshed["contributions"][:2] == summary["contributions"]


def test_usage_summary_multiple_results_and_incomplete_runs(client):
    test_client, db_url = client
    insert_guild(db_url, "gsum02")
    insert_task(db_url, "gsum02", "t-sum02")
    headers = _auth(db_url)
    _report(
        test_client,
        "gsum02",
        "t-sum02",
        [
            {"kind": "api_call", "input_tokens": 2},
            {"kind": "result", "input_tokens": 200, "cost_usd": 0.1},
            {"kind": "run_start"},
            {"kind": "api_call", "input_tokens": 3},
            {"kind": "result", "input_tokens": 300, "cost_usd": 0.2},
            {"kind": "run_start"},
            {"kind": "api_call", "input_tokens": 4},
        ],
        headers,
        session_id=None,
    )
    summary = _summary(test_client, "gsum02", headers, task_id="t-sum02")
    assert summary["input_tokens"] == 9
    assert summary["known_cost"] == pytest.approx(0.3)
    assert summary["estimated_cost"] is None
    assert summary["pricing_complete"] is summary["usage_complete"] is False
    assert [c["usage_complete"] for c in summary["contributions"]] == [True, True, False]
    assert [c["session_id"] for c in summary["contributions"]] == [None] * 3


@pytest.mark.parametrize("cost,complete", [(None, False), (0.0, True), (1.0, False)])
def test_usage_summary_zero_or_missing_result_usage(client, cost, complete):
    test_client, db_url = client
    suffix = {None: "a", 0.0: "b", 1.0: "c"}[cost]
    guild_id, task_id = f"gsum0{suffix}", f"t-sum0{suffix}"
    insert_guild(db_url, guild_id)
    insert_task(db_url, guild_id, task_id)
    headers = _auth(db_url)
    _report(test_client, guild_id, task_id, [{"kind": "result", "cost_usd": cost}], headers)
    summary = _summary(test_client, guild_id, headers, task_id=task_id)
    assert summary["usage_complete"] is complete
    assert summary["pricing_complete"] is (cost is not None)
    assert summary["known_cost"] == cost
    assert summary["estimated_cost"] == (cost if complete else None)
    assert summary["input_tokens"] == summary["output_tokens"] == 0


def test_usage_summary_partial_message_coverage(client):
    test_client, db_url = client
    insert_guild(db_url, "gsum11")
    insert_task(db_url, "gsum11", "t-sum11")
    headers = _auth(db_url)
    _report(
        test_client,
        "gsum11",
        "t-sum11",
        [
            {"kind": "api_call", "input_tokens": 10},
            {"kind": "result", "cost_usd": 0.1, "stop_reason": "usage_incomplete"},
        ],
        headers,
    )
    summary = _summary(test_client, "gsum11", headers, task_id="t-sum11")
    assert summary["input_tokens"] == 10
    assert summary["usage_complete"] is False
    assert summary["estimated_cost"] is None
    assert summary["known_cost"] == 0.1


def test_usage_summary_no_rows_is_unknown(client):
    test_client, db_url = client
    insert_guild(db_url, "gsum03")
    insert_task(db_url, "gsum03", "t-sum03")
    conversation_id = insert_conversation(db_url, "gsum03")
    headers = _auth(db_url)
    task = _summary(test_client, "gsum03", headers, task_id="t-sum03")
    conversation = _summary(test_client, "gsum03", headers, conversation_id=conversation_id)
    assert (
        task
        == conversation
        == {
            "currency": "USD",
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "estimated_cost": None,
            "known_cost": None,
            "pricing_complete": False,
            "usage_complete": False,
            "contributions": [],
        }
    )


def test_usage_summary_conversation_shared_tasks_and_foreman_scope(client):
    test_client, db_url = client
    insert_guild(db_url, "gsum04")
    insert_guild(db_url, "gsum05")
    insert_task(db_url, "gsum04", "t-sum04")
    insert_task(db_url, "gsum04", "t-unlinked")
    insert_task(db_url, "gsum05", "t-foreign")
    conversation_id = insert_conversation(db_url, "gsum04")
    shared_id = insert_conversation(db_url, "gsum04")
    with _sync_session(db_url) as session:
        for conv_id, task_id in [
            (conversation_id, "t-sum04"),
            (shared_id, "t-sum04"),
            (conversation_id, "t-foreign"),
        ]:
            session.add(ConversationTask(conversation_id=conv_id, task_id=task_id))
        session.add(ConversationTask(conversation_id=conversation_id, pr_number=1, repo="a/b"))
        session.commit()
    headers = _auth(db_url)
    _report(test_client, "gsum04", "t-sum04", _sample_records(), headers)
    _report(test_client, "gsum04", "t-unlinked", _sample_records(), headers)
    _report(test_client, "gsum05", "t-foreign", _sample_records(), headers)
    finished = datetime.now(UTC)
    # The first call matches both OR arms; it must still contribute only once.
    both_id = _foreman(
        db_url,
        "gsum04",
        conversation_id=conversation_id,
        task_id="t-sum04",
        completed_at=finished,
        input_tokens=10,
        output_tokens=2,
        cache_read_tokens=3,
        cache_write_tokens=4,
        response={"usage": {"input_tokens": 99999}},
        raw_usage={"input_tokens": 99999},
    )
    direct_id = _foreman(
        db_url,
        "gsum04",
        conversation_id=conversation_id,
        completed_at=finished,
        input_tokens=20,
        output_tokens=5,
    )
    linked_id = _foreman(
        db_url, "gsum04", task_id="t-sum04", completed_at=finished, input_tokens=30, output_tokens=6
    )
    _foreman(db_url, "gsum04", task_id="t-unlinked", input_tokens=999)
    _foreman(db_url, "gsum05", conversation_id=conversation_id, task_id="t-sum04", input_tokens=999)
    # Legacy unattributed guild rows must not leak through even with a matching task.
    with _sync_session(db_url) as session:
        session.add(
            ApiRequestLog(created_at=finished, model="legacy", task_id="t-sum04", input_tokens=999)
        )
        session.commit()
    summary = _summary(test_client, "gsum04", headers, conversation_id=conversation_id)
    assert summary["input_tokens"] == 68
    assert summary["output_tokens"] == 24
    assert summary["cache_read_tokens"] == 4
    assert summary["cache_write_tokens"] == 6
    assert summary["known_cost"] == 0.5
    assert summary["estimated_cost"] is None
    assert summary["pricing_complete"] is False
    assert summary["usage_complete"] is True
    assert len(summary["contributions"]) == 4
    foreman = [c for c in summary["contributions"] if c["source"] == "foreman"]
    assert {c["id"] for c in foreman} == {f"foreman:{i}" for i in [both_id, direct_id, linked_id]}
    assert all(c["estimated_cost"] is None and not c["pricing_complete"] for c in foreman)
    assert all(c["session_id"] is None for c in foreman)
    assert _summary(test_client, "gsum04", headers, conversation_id=conversation_id) == summary
    task = _summary(test_client, "gsum04", headers, task_id="t-sum04")
    shared = _summary(test_client, "gsum04", headers, conversation_id=shared_id)
    assert task == shared
    assert task["input_tokens"] == 48
    assert len(task["contributions"]) == 3


def test_usage_summary_foreman_incomplete_and_normalized_zero(client):
    test_client, db_url = client
    insert_guild(db_url, "gsum06")
    conversation_id = insert_conversation(db_url, "gsum06")
    headers = _auth(db_url)
    _foreman(
        db_url,
        "gsum06",
        conversation_id=conversation_id,
        completed_at=datetime.now(UTC),
        input_tokens=0,
        output_tokens=0,
    )
    zero = _summary(test_client, "gsum06", headers, conversation_id=conversation_id)
    assert zero["usage_complete"] is True
    assert zero["known_cost"] is zero["estimated_cost"] is None
    assert zero["pricing_complete"] is False
    _foreman(
        db_url,
        "gsum06",
        conversation_id=conversation_id,
        completed_at=datetime.now(UTC),
        raw_usage={"input_tokens": 100},
    )
    _foreman(db_url, "gsum06", conversation_id=conversation_id, input_tokens=5, output_tokens=1)
    incomplete = _summary(test_client, "gsum06", headers, conversation_id=conversation_id)
    assert incomplete["input_tokens"] == 5
    assert incomplete["usage_complete"] is False
    assert [c["usage_complete"] for c in incomplete["contributions"]] == [True, False, False]


def test_usage_summary_not_truncated_at_raw_endpoint_limit(client):
    test_client, db_url = client
    insert_guild(db_url, "gsum07")
    insert_task(db_url, "gsum07", "t-sum07")
    headers = _auth(db_url)
    records = [{"kind": "api_call", "call_index": i, "input_tokens": 1} for i in range(2005)]
    records.append({"kind": "result", "input_tokens": 2005, "cost_usd": 2.0})
    _report(test_client, "gsum07", "t-sum07", records, headers)
    summary = _summary(test_client, "gsum07", headers, task_id="t-sum07")
    assert summary["input_tokens"] == 2005
    assert summary["known_cost"] == summary["estimated_cost"] == 2.0
    assert len(summary["contributions"]) == 1
    raw = test_client.get("/guilds/gsum07/usage?limit=99999", headers=headers)
    assert raw.status_code == 200
    assert len(raw.json()) == 2000  # Existing raw endpoint retains its cap.


def test_usage_summary_auth_and_scope_validation(client):
    test_client, db_url = client
    insert_guild(db_url, "gsum08")
    insert_guild(db_url, "gsum09", owner_user_id="another-owner")
    insert_task(db_url, "gsum09", "t-sum09")
    foreign_conversation = insert_conversation(db_url, "gsum09")
    headers = _auth(db_url)
    path = "/guilds/gsum08/usage/summary"
    assert test_client.get(path, params={"task_id": "t-sum09"}).status_code == 401
    assert (
        test_client.get(
            "/guilds/gsum09/usage/summary", params={"task_id": "t-sum09"}, headers=headers
        ).status_code
        == 403
    )
    assert (
        test_client.get(
            "/guilds/absent/usage/summary", params={"task_id": "t-sum09"}, headers=headers
        ).status_code
        == 404
    )
    for scope in [
        {},
        {"task_id": "t-sum09", "conversation_id": foreign_conversation},
        {"conversation_id": "invalid"},
    ]:
        assert test_client.get(path, params=scope, headers=headers).status_code == 422
    for scope in [
        {"task_id": "t-missing"},
        {"task_id": "t-sum09"},
        {"conversation_id": foreign_conversation},
        {"conversation_id": -1},
    ]:
        assert test_client.get(path, params=scope, headers=headers).status_code == 404


def test_usage_summary_interrupted_redirect_and_historical_coverage(client):
    test_client, db_url = client
    insert_guild(db_url, "gsum10")
    insert_task(db_url, "gsum10", "t-sum10")
    headers = _auth(db_url)
    _report(
        test_client,
        "gsum10",
        "t-sum10",
        [
            {"kind": "api_call", "model": "interrupted", "input_tokens": 50},
            {"kind": "run_start"},
            {"kind": "api_call", "model": "finished", "input_tokens": 10},
            {"kind": "result", "cost_usd": 0.1},
        ],
        headers,
    )
    summary = _summary(test_client, "gsum10", headers, task_id="t-sum10")
    assert summary["input_tokens"] == 60
    assert summary["known_cost"] == 0.1
    assert summary["estimated_cost"] is None
    assert summary["pricing_complete"] is summary["usage_complete"] is False
    assert len(summary["contributions"]) == 2
    interrupted, finished = summary["contributions"]
    assert interrupted["estimated_cost"] is None
    assert interrupted["usage_complete"] is False
    assert finished["usage_complete"] is True
    # Older workers cannot prove that their result covers every invocation or Pi message.
    _report(test_client, "gsum10", "t-sum10", _sample_records(), headers, marked=False)
    refreshed = _summary(test_client, "gsum10", headers, task_id="t-sum10")
    assert refreshed["known_cost"] == 0.6
    assert refreshed["contributions"][-1]["usage_complete"] is False
    assert refreshed["estimated_cost"] is None
