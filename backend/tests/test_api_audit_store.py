"""Tests for the S3 archive of Foreman API audit payloads (api_audit_store, runner hooks)."""

from __future__ import annotations

import gzip
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import api_audit_store as store
from foreman import runner
from models import ApiRequestLog


class ClientError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeS3:
    def __init__(self, fail_puts: int = 0):
        self.objects: dict[str, bytes] = {}
        self.put_calls: list[dict] = []
        self.get_calls: list[str] = []
        self.fail_puts = fail_puts

    def put_object(self, **kw):
        self.put_calls.append(kw)
        if self.fail_puts > 0:
            self.fail_puts -= 1
            raise ClientError("InternalError")
        if kw.get("IfNoneMatch") == "*" and kw["Key"] in self.objects:
            raise ClientError("PreconditionFailed")
        self.objects[kw["Key"]] = kw["Body"]

    def get_object(self, *, Bucket, Key):
        self.get_calls.append(Key)
        if Key not in self.objects:
            raise ClientError("NoSuchKey")
        body = MagicMock()
        body.read.return_value = self.objects[Key]
        return {"Body": body}


@pytest.fixture()
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setenv("PIONEER_AUDIT_BUCKET", "audit-bucket")
    monkeypatch.setattr(store, "_client", fake)
    monkeypatch.setattr(store, "RETRY_BASE_DELAY", 0)
    return fake


@pytest.fixture()
def no_s3(monkeypatch):
    monkeypatch.delenv("PIONEER_AUDIT_BUCKET", raising=False)


def _session(first_value=None):
    session = AsyncMock()
    session.add = MagicMock()
    added: list = []
    session.add.side_effect = added.append

    async def _commit():
        for obj in added:
            obj.id = 7

    session.commit = AsyncMock(side_effect=_commit)
    session.exec = AsyncMock(return_value=MagicMock(first=MagicMock(return_value=first_value)))
    session.added = added
    return session


SYSTEM = [{"type": "text", "text": "You are the foreman. " * 50}]
MESSAGES = [{"role": "user", "content": "hello"}]
EXTRA = {"max_tokens": 10, "tools": []}


async def _create(session):
    with (
        patch.object(runner, "get_db", AsyncMock(return_value=session)),
        patch.object(runner, "get_guild_pk", AsyncMock(return_value=3)),
    ):
        return await runner._create_api_request_log(
            "m",
            SYSTEM,
            MESSAGES,
            EXTRA,
            task_id=None,
            guild_id="g1",
            user_id="u",
            trigger="chat",
            conversation_id=42,
        )


# --- archival -------------------------------------------------------------------------


async def test_request_key_uses_visible_database_id(client, s3, monkeypatch):
    from helpers import _sync_session, insert_guild

    _, db_url = client
    insert_guild(db_url, "audit-log-key")
    original_put = store.put_payload

    async def check_committed_id(cfg, key, payload):
        log_id = int(key.split("/")[-2])
        with _sync_session(db_url) as db:
            row = db.get(ApiRequestLog, log_id)
            assert row is not None
            assert row.request_object_key is None
            assert row.outcome == "pending"
            assert row.foreman_run_id == "fr-key-test"
        return await original_put(cfg, key, payload)

    monkeypatch.setattr(store, "put_payload", check_committed_id)
    log_id = await runner._create_api_request_log(
        "model", SYSTEM, MESSAGES, EXTRA, guild_id="audit-log-key", foreman_run_id="fr-key-test"
    )
    with _sync_session(db_url) as db:
        row = db.get(ApiRequestLog, log_id)
        assert row.request_object_key.split("/")[-2] == str(log_id)
        assert row.request_object_key in s3.objects


async def test_request_reuses_resolved_guild_pk(client, no_s3, monkeypatch):
    from auth_deps import get_guild_pk
    from database import get_db
    from helpers import _sync_session, insert_guild

    _, db_url = client
    insert_guild(db_url, "audit-resolved-guild")
    db = await get_db()
    try:
        guild_pk = await get_guild_pk(db, "audit-resolved-guild")
    finally:
        await db.close()
    lookup = AsyncMock(side_effect=AssertionError("Guild ID already resolved"))
    monkeypatch.setattr(runner, "get_guild_pk", lookup)

    for _ in range(2):
        log_id = await runner._create_api_request_log(
            "model", SYSTEM, MESSAGES, EXTRA, guild_id="audit-resolved-guild", guild_pk=guild_pk
        )
        with _sync_session(db_url) as db:
            assert db.get(ApiRequestLog, log_id).guild_id == guild_pk
    lookup.assert_not_awaited()


async def test_request_archived_to_s3_not_inline(s3):
    session = _session()
    assert await _create(session) == 7
    row = session.added[0]
    assert row.system is None and row.messages is None and row.extra is None
    assert row.request_object_key.startswith("foreman-api-audit/3/")
    assert row.request_object_key.endswith("/request.json.gz")
    body = s3.objects[row.request_object_key]
    assert json.loads(gzip.decompress(body)) == {
        "system": SYSTEM,
        "messages": MESSAGES,
        "extra": EXTRA,
        "conversation_id": 42,
    }
    assert row.conversation_id == 42
    assert row.request_object_bytes == len(body)
    assert len(row.request_sha256) == 64
    assert s3.put_calls[0]["ServerSideEncryption"] == "AES256"
    # metadata stays queryable
    assert (row.guild_id, row.user_id, row.trigger, row.model) == (3, "u", "chat", "m")


async def test_response_archived_and_metadata_updated(s3):
    request_session = _session()
    await _create(request_session)
    row = request_session.added[0]
    session = _session(first_value=row)
    with patch.object(runner, "get_db", AsyncMock(return_value=session)):
        await runner._complete_api_request_log(
            7,
            request_id="req_1",
            response_dict={"content": [{"type": "text", "text": "hi"}]},
            input_tokens=5,
            output_tokens=6,
            cache_read_tokens=1,
            cache_write_tokens=2,
            stop_reason="end_turn",
        )
    stmt = session.exec.await_args_list[-1].args[0]
    params = stmt.compile().params
    assert params["response_object_key"] == row.request_object_key.replace(
        "/request.json.gz", "/response.json.gz"
    )
    assert row.request_object_key.split("/")[-2] == str(row.id)
    assert params["input_tokens"] == 5 and params["stop_reason"] == "end_turn"
    assert "response" not in params
    assert json.loads(gzip.decompress(s3.objects[params["response_object_key"]]))["content"]


async def test_response_reuses_request_directory_after_date_and_prefix_change(s3, monkeypatch):
    request_key = "old-prefix/3/2026/01/01/12345678123456781234567812345678/request.json.gz"
    monkeypatch.setenv("PIONEER_AUDIT_PREFIX", "new-prefix")
    cols = await store.archive_response(
        guild_pk=3, api_log_id=7, response={"ok": True}, request_object_key=request_key
    )
    assert cols["response_object_key"] == request_key.replace(
        "/request.json.gz", "/response.json.gz"
    )


async def test_response_archived_when_request_upload_failed(s3):
    s3.fail_puts = 3
    request_session = _session()
    await _create(request_session)
    row = request_session.added[0]
    assert row.request_object_key is None
    cols = await store.archive_response(
        guild_pk=row.guild_id,
        api_log_id=row.id,
        response={"ok": True},
        request_object_key=row.request_object_key,
    )
    assert store.decode_payload(s3.objects[cols["response_object_key"]]) == {"ok": True}
    assert row.messages == MESSAGES


async def test_archival_disabled_stores_inline(no_s3):
    session = _session()
    await _create(session)
    row = session.added[0]
    assert row.system == SYSTEM and row.messages == MESSAGES and row.extra == EXTRA
    assert row.request_object_key is None
    assert row.conversation_id == 42


# --- failure / retry ------------------------------------------------------------------


async def test_same_key_retries_are_idempotent_but_cannot_overwrite(s3):
    cfg = store.load_config()
    first = await store.put_payload(cfg, "audit-key", {"original": True})
    assert await store.put_payload(cfg, "audit-key", {"original": True}) == first
    with pytest.raises(store.AuditUploadError, match="refusing to overwrite"):
        await store.put_payload(cfg, "audit-key", {"different": True})
    assert store.decode_payload(s3.objects["audit-key"]) == {"original": True}


async def test_upload_retries_then_succeeds(s3):
    s3.fail_puts = 2
    session = _session()
    await _create(session)
    assert len(s3.put_calls) == 3
    assert session.added[0].request_object_key in s3.objects


async def test_upload_failure_falls_back_inline_without_raising(s3):
    s3.fail_puts = 99
    session = _session()
    await _create(session)
    assert len(s3.put_calls) == 3  # default attempts
    row = session.added[0]
    assert row.request_object_key is None
    assert row.messages == MESSAGES and row.system == SYSTEM
    assert not s3.objects


async def test_response_upload_failure_falls_back_inline(s3):
    s3.fail_puts = 99
    cols = await store.archive_response(guild_pk=1, api_log_id=7, response={"a": 1})
    assert cols == {"response": {"a": 1}}


# --- lazy reads & authorization -------------------------------------------------------


async def _archived_row(s3, guild_id=3):
    session = _session()
    await _create(session)
    row = session.added[0]
    resp = await store.archive_response(
        guild_pk=3,
        api_log_id=row.id,
        response={"ok": True},
        request_object_key=row.request_object_key,
    )
    for k, v in resp.items():
        setattr(row, k, v)
    row.guild_id = guild_id
    return row


async def test_authorized_lazy_read(s3):
    row = await _archived_row(s3)
    s3.get_calls.clear()
    out = await store.read_payloads(row, guild_pk=3)
    assert out["system"] == SYSTEM and out["messages"] == MESSAGES and out["extra"] == EXTRA
    assert out["response"] == {"ok": True} and out["expired"] == []
    assert len(s3.get_calls) == 2


async def test_request_only_read_skips_response_object(s3):
    row = await _archived_row(s3)
    s3.get_calls.clear()
    await store.read_payloads(row, guild_pk=3, include_response=False)
    assert s3.get_calls == [row.request_object_key]


@pytest.mark.parametrize("caller", [4, None])
async def test_unauthorized_read_denied_before_s3(s3, caller):
    row = await _archived_row(s3)
    s3.get_calls.clear()
    with pytest.raises(store.AuditAccessDenied):
        await store.read_payloads(row, guild_pk=caller)
    assert s3.get_calls == []


async def test_metadata_query_never_reads_payloads(s3):
    session = AsyncMock()
    rows = MagicMock()
    rows.all.return_value = [tuple(range(len(store._METADATA_FIELDS)))]
    session.exec = AsyncMock(return_value=rows)
    out = await store.list_metadata(session, guild_pk=3)
    assert out[0]["id"] == 0
    sql = str(session.exec.await_args.args[0].compile())
    selected = sql.split("FROM")[0]
    for payload_col in ("system", "messages", "response,", "extra", "request_object_key"):
        assert payload_col not in selected
    assert s3.get_calls == [] and s3.put_calls == []


# --- legacy fallback / expiry ---------------------------------------------------------


async def test_legacy_inline_row_readable_without_s3(no_s3):
    row = SimpleNamespace(
        guild_id=3,
        system=SYSTEM,
        messages=MESSAGES,
        extra=EXTRA,
        response={"legacy": 1},
        request_object_key=None,
        response_object_key=None,
    )
    out = await store.read_payloads(row, guild_pk=3)
    assert out["messages"] == MESSAGES and out["response"] == {"legacy": 1}


async def test_expired_object_reported_not_raised(s3):
    row = await _archived_row(s3)
    del s3.objects[row.response_object_key]
    out = await store.read_payloads(row, guild_pk=3)
    assert out["expired"] == ["response"]
    assert out["response"] is None
    assert out["messages"] == MESSAGES


async def test_other_read_errors_propagate(s3, monkeypatch):
    row = await _archived_row(s3)
    monkeypatch.setattr(s3, "get_object", MagicMock(side_effect=ClientError("AccessDenied")))
    with pytest.raises(store.AuditStoreError):
        await store.read_payloads(row, guild_pk=3)


# --- backfill -------------------------------------------------------------------------


class BackfillDB:
    def __init__(self, rows):
        self.rows = rows
        self.updates = []

    async def exec(self, stmt):
        if stmt.is_select:
            pending = [r for r in self.rows if r.request_object_key is None and r.system]
            return MagicMock(all=MagicMock(return_value=pending))
        values = {c.key: v.value for c, v in stmt._values.items()}
        target = next(r for r in self.rows if r.id == stmt.compile().params["id_1"])
        for k, v in values.items():
            setattr(target, k, v)
        self.updates.append(values)
        return MagicMock(rowcount=1)

    async def commit(self):
        pass


async def test_backfill_is_idempotent(s3):
    from datetime import UTC, datetime

    rows = [
        SimpleNamespace(
            id=i,
            guild_id=3,
            conversation_id=42,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            system=SYSTEM,
            messages=MESSAGES,
            extra=EXTRA,
            response={"r": i},
            request_object_key=None,
            response_object_key=None,
        )
        for i in (1, 2)
    ]
    db = BackfillDB(rows)
    assert await store.backfill_legacy_rows(db) == 2
    assert all(r.system is None and r.response is None for r in rows)
    assert all(r.request_object_key in s3.objects for r in rows)
    for row in rows:
        assert row.response_object_key == row.request_object_key.replace(
            "/request.json.gz", "/response.json.gz"
        )
        assert store.decode_payload(s3.objects[row.request_object_key])["conversation_id"] == 42
    assert rows[0].request_object_key != rows[1].request_object_key
    puts = len(s3.put_calls)
    assert await store.backfill_legacy_rows(db) == 0
    assert len(s3.put_calls) == puts
    out = await store.read_payloads(rows[0], guild_pk=3)
    assert out["system"] == SYSTEM and out["response"] == {"r": 1}


async def test_backfill_upload_failure_keeps_inline_data(s3):
    from datetime import UTC, datetime

    row = SimpleNamespace(
        id=1,
        guild_id=3,
        conversation_id=None,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        system=SYSTEM,
        messages=MESSAGES,
        extra=None,
        response=None,
        request_object_key=None,
        response_object_key=None,
    )
    s3.fail_puts = 99
    db = BackfillDB([row])
    assert await store.backfill_legacy_rows(db) == 0
    assert row.system == SYSTEM and db.updates == []


def test_model_has_reference_columns():
    for c in ("request_object_key", "response_object_key", "request_sha256", "response_sha256"):
        assert c in ApiRequestLog.model_fields


PROVIDER_PAYLOADS = {
    "raw_request": {"modelId": "kimi", "messages": [], "inferenceConfig": {"maxTokens": 10}},
    "raw_response": {"usage": {"cacheReadInputTokens": 80}, "provider_extension": True},
}


async def test_provider_payloads_round_trip_separately_from_normalized(s3):
    row = await _archived_row(s3)
    values = await store.archive_provider_payloads(
        guild_pk=3,
        api_log_id=row.id,
        payloads=PROVIDER_PAYLOADS,
        request_object_key=row.request_object_key,
    )
    for key, value in values.items():
        setattr(row, key, value)
    assert values["raw_usage"] == {"cacheReadInputTokens": 80}
    for kind in ("raw_request", "raw_response"):
        assert kind not in values
        key = values[f"{kind}_object_key"]
        assert key == row.request_object_key.replace("/request.json.gz", f"/{kind}.json.gz")
        assert store.decode_payload(s3.objects[key]) == PROVIDER_PAYLOADS[kind]
        assert len(values[f"{kind}_sha256"]) == 64
    out = await store.read_payloads(row, guild_pk=3)
    assert out["response"] == {"ok": True}
    assert out["raw_response"] == PROVIDER_PAYLOADS["raw_response"]
    assert out["raw_request"] == PROVIDER_PAYLOADS["raw_request"]
    s3.get_calls.clear()
    out = await store.read_payloads(row, guild_pk=3, include_response=False)
    assert out["raw_response"] is None
    assert row.raw_response_object_key not in s3.get_calls


async def test_provider_payloads_fall_back_inline(no_s3):
    values = await store.archive_provider_payloads(
        guild_pk=3, api_log_id=7, payloads=PROVIDER_PAYLOADS
    )
    assert values == {**PROVIDER_PAYLOADS, "raw_usage": {"cacheReadInputTokens": 80}}


async def test_provider_upload_failure_preserves_payloads_inline(s3):
    s3.fail_puts = 99
    values = await store.archive_provider_payloads(
        guild_pk=3, api_log_id=7, payloads=PROVIDER_PAYLOADS
    )
    assert values == {**PROVIDER_PAYLOADS, "raw_usage": {"cacheReadInputTokens": 80}}


async def test_runner_saves_provider_usage_and_references(s3):
    row = ApiRequestLog(id=7, model="kimi", guild_id=3)
    session = _session(first_value=row)
    with patch.object(runner, "get_db", AsyncMock(return_value=session)):
        await runner._save_provider_payloads(7, PROVIDER_PAYLOADS)
    params = session.exec.await_args_list[-1].args[0].compile().params
    assert params["raw_usage"] == {"cacheReadInputTokens": 80}
    assert params["raw_request_object_key"] in s3.objects
    assert params["raw_response_object_key"] in s3.objects


async def test_native_cache_usage_reaches_log_and_raw_archive(s3, monkeypatch):
    from foreman.providers.bedrock import BedrockNativeClient

    response = {
        "output": {"message": {"content": [{"text": "<think>reasoning</think>answer"}]}},
        "usage": {
            "inputTokens": 2,
            "outputTokens": 5,
            "cacheReadInputTokens": 80,
            "cacheWriteInputTokens": 20,
            "cacheDetails": [{"ttl": "5m", "cacheReadInputTokens": 80}],
        },
        "metrics": {"latencyMs": 37},
        "ResponseMetadata": {"RequestId": "req-cached", "HTTPStatusCode": 200},
    }
    client = MagicMock()
    client.converse.return_value = response
    monkeypatch.setattr("foreman.providers.bedrock._get_client", lambda *args: client)
    monkeypatch.setattr(runner, "has_foreman_proxy", lambda guild: False)
    row = ApiRequestLog(id=7, model="kimi", guild_id=3)
    session = _session(first_value=row)
    monkeypatch.setattr(runner, "get_db", AsyncMock(return_value=session))
    monkeypatch.setattr(runner, "_create_api_request_log", AsyncMock(return_value=7))
    llm = runner.RealLLM(
        "guild",
        None,
        None,
        "chat",
        BedrockNativeClient("us-east-1"),
        "bedrock",
        "moonshotai.kimi-k2.5",
    )
    result = await llm.call(system_blocks=[], messages=[], tools=[])
    assert result.content[0].text == "answer"
    updates = [call.args[0].compile().params for call in session.exec.await_args_list]
    raw = next(params for params in updates if "raw_usage" in params)
    normalized = next(params for params in updates if "cache_read_tokens" in params)
    assert raw["raw_usage"] == response["usage"]
    assert raw["provider_latency_ms"] == 37
    assert raw["elapsed_ms"] >= 0
    assert raw["provider"] == "bedrock"
    assert raw["api_method"] == "Converse"
    assert raw["region"] == "us-east-1"
    assert raw["outcome"] == "success"
    assert raw["request_id"] == "req-cached"
    assert raw["http_status"] == 200
    assert normalized["cache_read_tokens"] == 80
    assert normalized["cache_write_tokens"] == 20
    assert store.decode_payload(s3.objects[raw["raw_response_object_key"]]) == response
    assert (
        store.decode_payload(s3.objects[raw["raw_request_object_key"]])
        == client.converse.call_args.kwargs
    )


async def test_runner_preserves_provider_request_when_call_fails(monkeypatch):
    from foreman.provider_audit import record_provider_request

    async def fail(*args, **kwargs):
        record_provider_request(PROVIDER_PAYLOADS["raw_request"])
        raise RuntimeError("provider unavailable")

    save = AsyncMock()
    monkeypatch.setattr(runner, "_create_api_request_log", AsyncMock(return_value=7))
    monkeypatch.setattr(runner, "_call_llm", fail)
    monkeypatch.setattr(runner, "_save_provider_payloads", save)
    llm = runner.RealLLM("guild", None, None, "chat", None, "bedrock", "kimi")
    with pytest.raises(RuntimeError, match="provider unavailable"):
        await llm.call(system_blocks=[], messages=[], tools=[])
    save.assert_awaited_once_with(
        7,
        {
            "raw_request": PROVIDER_PAYLOADS["raw_request"],
            "metadata": {"outcome": "error", "error_code": "RuntimeError"},
        },
    )
