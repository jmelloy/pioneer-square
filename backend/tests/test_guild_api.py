"""Tests for guild REST endpoints."""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from helpers import _sync_session, insert_guild, make_auth_token
from models import Guild, Worker
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import col  # noqa: E402


def _insert_guild_legacy_only(db_url: str, guild_id: str, user_id: str) -> None:
    """Insert a guild with github_user_id set but NO guild_members row.

    Simulates a pre-migration guild to verify the legacy fallback is gone.
    """

    now = datetime.now(UTC)
    with _sync_session(db_url) as session:
        session.execute(
            pg_insert(Guild)
            .values(slug=guild_id, created_at=now, name="Legacy Guild", github_user_id=user_id)
            .on_conflict_do_nothing()
        )
        session.commit()


def test_get_guild_requires_auth(client):
    test_client, _ = client
    resp = test_client.get("/guilds/anything")
    assert resp.status_code == 401


def test_get_guild_not_found(client):
    test_client, db_url = client
    token = make_auth_token(db_url)
    resp = test_client.get(
        "/guilds/doesnotexist",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code in (403, 404)


def test_get_guild_found(client):
    test_client, db_url = client
    insert_guild(db_url, "abc123", name="My Guild")
    token = make_auth_token(db_url)
    resp = test_client.get(
        "/guilds/abc123",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == "abc123"
    assert data["name"] == "My Guild"
    assert "agents" in data
    assert "messages" in data


def test_guild_roster_can_skip_unused_message_history(client, monkeypatch):
    from unittest.mock import AsyncMock

    import database
    import routes.guilds as guild_routes
    from models import Message
    from sqlalchemy import event

    test_client, db_url = client
    insert_guild(db_url, "lean-roster")
    with _sync_session(db_url) as db:
        pk = db.scalar(select(Guild.id).where(Guild.slug == "lean-roster"))
        db.add(
            Message(
                guild_id=pk,
                content="Large history " * 10_000,
                from_agent="foreman",
                message_type="chat",
                created_at=datetime.now(UTC),
            )
        )
        db.commit()
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    url = "/guilds/lean-roster"
    full = test_client.get(url, headers=headers)
    assert full.status_code == 200
    assert len(full.json()["messages"]) == 1
    assert "ulid" not in full.json()["messages"][0]
    assert "legacy_id" not in full.json()["messages"][0]
    assert isinstance(full.json()["messages"][0]["id"], str)
    assert len(full.json()["messages"][0]["id"]) == 26
    explicit = test_client.get(url + "?include_messages=true", headers=headers)
    assert explicit.json() == full.json()

    payloads = AsyncMock(wraps=guild_routes.message_payloads)
    monkeypatch.setattr(guild_routes, "message_payloads", payloads)
    statements = []

    def record_sql(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = database.AsyncSessionLocal.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", record_sql)
    try:
        lean = test_client.get(url + "?include_messages=false", headers=headers)
    finally:
        event.remove(engine, "before_cursor_execute", record_sql)
    assert lean.status_code == 200
    assert lean.json() == {**full.json(), "messages": []}
    assert len(lean.content) < len(full.content) / 10
    payloads.assert_not_awaited()
    assert not any("FROM messages" in statement for statement in statements)
    assert test_client.get(url + "?include_messages=false").status_code == 401
    outsider = make_auth_token(db_url, "roster-outsider", "roster-outsider")
    assert (
        test_client.get(
            url + "?include_messages=false", headers={"Authorization": f"Bearer {outsider}"}
        ).status_code
        == 403
    )


def test_guild_roster_includes_offline_workers_but_only_live_slots(client):
    from helpers import insert_agent, insert_worker

    test_client, db_url = client
    insert_guild(db_url, "roster")
    insert_guild(db_url, "other")
    insert_worker(db_url, "roster", "w-busy")
    insert_worker(db_url, "roster", "w-idle")
    insert_worker(db_url, "roster", "w-offline", state="offline")
    insert_worker(db_url, "other", "w-other")
    insert_agent(
        db_url, "roster", "a-1", worker_id="w-busy", state="working", current_task_id="t-1"
    )
    insert_agent(
        db_url, "roster", "a-2", worker_id="w-busy", state="working", current_task_id="t-2"
    )
    insert_agent(db_url, "roster", "a-idle", worker_id="w-idle")
    insert_agent(db_url, "roster", "a-stale", worker_id="w-busy", state="offline")
    insert_agent(db_url, "other", "a-other", worker_id="w-other")
    with _sync_session(db_url) as db:
        worker = db.get(Worker, "w-busy")
        worker.name = "Rivet"
        worker.avatar_id = "airship-pilot"
        db.commit()
    token = make_auth_token(db_url)
    response = test_client.get("/guilds/roster", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    data = response.json()
    assert {worker["id"] for worker in data["workers"]} == {"w-busy", "w-idle", "w-offline"}
    assert all(set(worker) == {"id", "name", "state", "avatar_id"} for worker in data["workers"])
    assert next(w for w in data["workers"] if w["id"] == "w-busy")["avatar_id"] == "airship-pilot"
    busy_agents = [a for a in data["agents"] if a["worker_id"] == "w-busy"]
    assert all(a["worker_avatar_id"] == "airship-pilot" for a in busy_agents)
    assert all(a["worker_name"] == "Rivet" for a in busy_agents)
    assert next(a for a in data["agents"] if a["id"] == "a-idle")["worker_avatar_id"] is None
    assert (
        next(worker for worker in data["workers"] if worker["id"] == "w-offline")["state"]
        == "offline"
    )
    assert {agent["id"] for agent in data["agents"]} == {"a-1", "a-2", "a-idle"}
    assert {agent["current_task_id"] for agent in data["agents"]} == {"t-1", "t-2", None}
    outsider = make_auth_token(db_url, user_id="outsider", username="outsider")
    assert (
        test_client.get(
            "/guilds/roster", headers={"Authorization": f"Bearer {outsider}"}
        ).status_code
        == 403
    )


def test_message_dict_exposes_task_id_as_camelcase():
    """History reload must carry the child-context id under `taskId` (the key
    the live WS broadcast and the frontend badge use), not the raw `task_id`
    column name row_to_dict would otherwise emit."""
    from models import Message
    from routes.guilds import _message_dict

    m = Message(
        guild_id=1,
        from_agent="foreman",
        to_agent="user",
        content="working on it",
        message_type="chat",
        task_id="t-abc",
    )
    d = _message_dict(m)
    assert d["taskId"] == "t-abc"
    assert "task_id" not in d


def test_message_dict_parent_message_has_null_task_id():
    from models import Message
    from routes.guilds import _message_dict

    m = Message(
        guild_id=1,
        from_agent="foreman",
        to_agent="user",
        content="guild status",
        message_type="chat",
    )
    d = _message_dict(m)
    assert d["taskId"] is None
    assert "task_id" not in d


def test_message_dict_merges_meta_and_keeps_task_badge():
    """A child-context tool_use row keeps both its merged meta (toolName/toolId)
    and its camelCase taskId badge after serialization."""
    import json

    from models import Message
    from routes.guilds import _message_dict

    m = Message(
        guild_id=1,
        from_agent="foreman",
        to_agent="user",
        content="▶ send_followup",
        message_type="chat",
        role="tool_use",
        task_id="t-abc",
        meta=json.dumps({"toolId": "tu-1", "toolName": "send_followup"}),
    )
    d = _message_dict(m)
    assert d["taskId"] == "t-abc"
    assert d["toolName"] == "send_followup"
    assert d["toolId"] == "tu-1"


def test_get_guild_forbidden_for_non_member(client):
    test_client, db_url = client
    insert_guild(db_url, "private01", name="Private")
    other_token = make_auth_token(db_url, user_id="other-user", username="outsider")
    resp = test_client.get(
        "/guilds/private01",
        headers={"Authorization": f"Bearer {other_token}"},
    )
    assert resp.status_code == 403


def test_create_guild_requires_auth(client):
    test_client, _ = client
    resp = test_client.post("/guilds", json={})
    assert resp.status_code == 401


def test_create_guild_returns_id(client):
    test_client, db_url = client
    token = make_auth_token(db_url)
    resp = test_client.post(
        "/guilds",
        json={"name": "Test Guild"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "id" in data
    assert data["name"] == "Test Guild"
    assert len(data["id"]) >= 2


def test_create_guild_default_name(client):
    test_client, db_url = client
    token = make_auth_token(db_url)
    resp = test_client.post(
        "/guilds",
        json={},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"].startswith("Guild ")


def test_list_guilds_requires_auth(client):
    test_client, _ = client
    resp = test_client.get("/guilds")
    assert resp.status_code == 401


def test_list_guilds_returns_created_guild(client):
    test_client, db_url = client
    token = make_auth_token(db_url)
    headers = {"Authorization": f"Bearer {token}"}

    test_client.post("/guilds", json={"name": "Guild A"}, headers=headers)
    test_client.post("/guilds", json={"name": "Guild B"}, headers=headers)

    resp = test_client.get("/guilds", headers=headers)
    assert resp.status_code == 200
    names = [g["name"] for g in resp.json()]
    assert "Guild A" in names
    assert "Guild B" in names


def test_update_guild_name(client):
    test_client, db_url = client
    token = make_auth_token(db_url)
    headers = {"Authorization": f"Bearer {token}"}

    create_resp = test_client.post("/guilds", json={"name": "Old Name"}, headers=headers)
    guild_id = create_resp.json()["id"]

    patch_resp = test_client.patch(
        f"/guilds/{guild_id}",
        json={"name": "New Name"},
        headers=headers,
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["name"] == "New Name"

    get_resp = test_client.get(f"/guilds/{guild_id}", headers=headers)
    assert get_resp.json()["name"] == "New Name"


def test_update_guild_not_found(client):
    test_client, db_url = client
    token = make_auth_token(db_url)
    resp = test_client.patch(
        "/guilds/nosuchguild",
        json={"name": "X"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code in (403, 404)


def test_update_guild_primary_repo(client):
    test_client, db_url = client
    token = make_auth_token(db_url)
    headers = {"Authorization": f"Bearer {token}"}

    create_resp = test_client.post("/guilds", json={"name": "Repo Guild"}, headers=headers)
    guild_id = create_resp.json()["id"]

    patch_resp = test_client.patch(
        f"/guilds/{guild_id}",
        json={"primary_repo": "owner/myrepo"},
        headers=headers,
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["primary_repo"] == "owner/myrepo"

    get_resp = test_client.get(f"/guilds/{guild_id}", headers=headers)
    assert get_resp.json()["primary_repo"] == "owner/myrepo"


def test_update_guild_clear_primary_repo(client):
    test_client, db_url = client
    token = make_auth_token(db_url)
    headers = {"Authorization": f"Bearer {token}"}

    create_resp = test_client.post("/guilds", json={"name": "Clear Repo Guild"}, headers=headers)
    guild_id = create_resp.json()["id"]

    test_client.patch(f"/guilds/{guild_id}", json={"primary_repo": "owner/repo"}, headers=headers)

    # Clear by sending null
    patch_resp = test_client.patch(
        f"/guilds/{guild_id}",
        json={"primary_repo": None},
        headers=headers,
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["primary_repo"] is None


def test_guild_partial_unique_index(client):
    """slug must be unique among active guilds but reusable after soft-delete."""
    from sqlalchemy.exc import IntegrityError

    test_client, db_url = client  # noqa: F841 — db_url used directly

    shared_id = "reuse-me-001"
    now = datetime.now(UTC)

    with _sync_session(db_url) as session:
        # Insert the first active guild.
        session.add(Guild(slug=shared_id, created_at=now, name="First"))
        session.commit()

    # A second guild with the same slug (both active) must violate the
    # partial unique index.
    with pytest.raises(Exception) as exc_info:
        with _sync_session(db_url) as session:
            session.add(Guild(slug=shared_id, created_at=now, name="Duplicate"))
            session.commit()
    # Verify it is an integrity/uniqueness violation
    assert exc_info.type.__name__ in ("UniqueViolation", "IntegrityError") or (
        "unique" in str(exc_info.value).lower() or "duplicate" in str(exc_info.value).lower()
    )

    # Soft-delete the first guild.
    with _sync_session(db_url) as session:
        session.execute(
            update(Guild)
            .where(col(Guild.slug) == shared_id, col(Guild.deleted_at).is_(None))
            .values(deleted_at=now)
        )
        session.commit()

    # After soft-delete the same guild_id can be inserted again.
    with _sync_session(db_url) as session:
        session.add(Guild(slug=shared_id, created_at=now, name="Third"))
        session.commit()
        count = session.scalar(
            select(func.count())
            .select_from(Guild)
            .where(col(Guild.slug) == shared_id)
            .execution_options(include_deleted=True)
        )
    assert count == 2, "should have one deleted and one active row for the same slug"


def test_primary_repo_in_foreman_prompt():

    from foreman.prompt import build_system_prompt

    # Primary repo is included when set
    prompt = build_system_prompt("[]", "[]", primary_repo="jmelloy/pioneer-square")
    assert "jmelloy/pioneer-square" in prompt
    assert "primary repository" in prompt.lower()

    # Primary repo line is absent when not set
    prompt_no_repo = build_system_prompt("[]", "[]")
    assert "primary repository" not in prompt_no_repo.lower()

    # Primary repo line is absent when explicitly None
    prompt_none = build_system_prompt("[]", "[]", primary_repo=None)
    assert "primary repository" not in prompt_none.lower()

    # extra_context still works alongside primary_repo
    prompt_both = build_system_prompt("[]", "[]", extra_context="some context", primary_repo="o/r")
    assert "o/r" in prompt_both
    assert "some context" in prompt_both


# ---------------------------------------------------------------------------
# guild_members migration — legacy github_user_id paths must be gone
# ---------------------------------------------------------------------------


def test_list_guilds_excludes_legacy_owner(client):
    """Guilds where guilds.github_user_id matches but no guild_members row exists
    must NOT appear in the list; the legacy OR-clause has been removed."""
    test_client, db_url = client
    token = make_auth_token(db_url)  # user_id="gh-user-test"
    _insert_guild_legacy_only(db_url, "g-legacy", "gh-user-test")
    resp = test_client.get("/guilds", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    guild_ids = [g["id"] for g in resp.json()]
    assert "g-legacy" not in guild_ids


def test_get_guild_rejects_legacy_owner(client):
    """A user whose id is only in guilds.github_user_id (no guild_members row)
    must get 403, not 200 — the ensure_membership legacy fallback is gone."""
    test_client, db_url = client
    token = make_auth_token(db_url)  # user_id="gh-user-test"
    _insert_guild_legacy_only(db_url, "g-leg2", "gh-user-test")
    resp = test_client.get("/guilds/g-leg2", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# foreman-config env vars — stored and returned in clear text (no masking)
# ---------------------------------------------------------------------------


def test_foreman_config_env_vars_round_trip_in_clear(client):
    """PATCHed env var values (including secrets) come back verbatim on GET.

    Masking was intentionally removed so owners can verify and copy/paste values.
    """
    test_client, db_url = client
    token = make_auth_token(db_url)  # owner of g-fconf
    insert_guild(db_url, "g-fconf")
    headers = {"Authorization": f"Bearer {token}"}

    patch = test_client.patch(
        "/api/guilds/g-fconf/foreman-config",
        headers=headers,
        json={
            "provider": "bedrock",
            "model": "arn:aws:bedrock:eu-west-1:111111111111:inference-profile/us.anthropic.claude-sonnet-4-6",
            "env_vars": [
                {"key": "AWS_DEFAULT_REGION", "value": "eu-west-1"},
                {"key": "AWS_ACCESS_KEY_ID", "value": "AKIASECRET"},
                {"key": "AWS_SECRET_ACCESS_KEY", "value": "topsecret"},
            ],
        },
    )
    assert patch.status_code == 200

    got = test_client.get("/api/guilds/g-fconf/foreman-config", headers=headers)
    assert got.status_code == 200
    env = {e["key"]: e["value"] for e in got.json()["env_vars"]}
    assert env == {
        "AWS_DEFAULT_REGION": "eu-west-1",
        "AWS_ACCESS_KEY_ID": "AKIASECRET",
        "AWS_SECRET_ACCESS_KEY": "topsecret",  # secret returned in clear, not masked
    }


def test_foreman_config_ignores_legacy_worker_fields(client):
    """foreman-config is orchestrator-LLM only. Worker-facing fields from older
    clients parse (no 4xx) but are neither persisted nor mirrored into
    spawn_settings — PUT /spawn-settings is the only writer for those."""
    test_client, db_url = client
    token = make_auth_token(db_url)  # owner of g-ftool
    insert_guild(db_url, "g-ftool")
    headers = {"Authorization": f"Bearer {token}"}

    patch = test_client.patch(
        "/api/guilds/g-ftool/foreman-config",
        headers=headers,
        json={
            "env_vars": [{"key": "GITHUB_TOKEN", "value": "shared"}],
            "tool_env_vars": {
                "claude": [{"key": "CLAUDE_CODE_OAUTH_TOKEN", "value": "claude-tok"}],
            },
            "pi_default_provider": "bedrock",
            "codex_default_model": "gpt-5",
        },
    )
    assert patch.status_code == 200
    body = patch.json()
    assert body["env_vars"] == [{"key": "GITHUB_TOKEN", "value": "shared"}]
    for dropped in ("tool_env_vars", "pi_default_provider", "codex_default_model"):
        assert dropped not in body

    creds = test_client.get("/guilds/g-ftool/spawn-credentials", headers=headers).json()
    assert creds["guild_tool_env_vars"] == {}
    # ...and the foreman's own env var never leaks to workers.
    assert creds["guild_env_vars"] == []


def test_foreman_config_get_does_not_write(client):
    """Acceptance for #1240: no GET handler mutates the database. The stored
    config is unchanged after a read, and no spawn_settings row appears."""
    from models import SpawnSettings

    test_client, db_url = client
    token = make_auth_token(db_url)  # owner of g-fget
    insert_guild(db_url, "g-fget")
    headers = {"Authorization": f"Bearer {token}"}
    # Seed a row in the legacy shape the lazy migration used to rewrite on read.
    legacy = {
        "provider": "anthropic",
        "env_vars": [{"key": "FORWARDED", "value": "v", "forward": True}],
        "tool_env_vars": {"claude": [{"key": "CLAUDE_CODE_OAUTH_TOKEN", "value": "t"}]},
        "pi_default_provider": "bedrock",
    }
    with _sync_session(db_url) as session:
        session.execute(
            update(Guild).where(col(Guild.slug) == "g-fget").values(foreman_config=legacy)
        )
        session.commit()

    assert test_client.get("/api/guilds/g-fget/foreman-config", headers=headers).status_code == 200

    with _sync_session(db_url) as session:
        stored = session.execute(
            select(col(Guild.foreman_config)).where(col(Guild.slug) == "g-fget")
        ).scalar_one()
        spawn_rows = session.execute(
            select(func.count())
            .select_from(SpawnSettings)
            .join(Guild, col(SpawnSettings.guild_id) == col(Guild.id))
            .where(col(Guild.slug) == "g-fget")
        ).scalar_one()
    assert stored == legacy
    assert spawn_rows == 0


def test_foreman_config_tool_env_vars_rejects_unknown_tool(client):
    test_client, db_url = client
    token = make_auth_token(db_url)
    insert_guild(db_url, "g-fbad")
    headers = {"Authorization": f"Bearer {token}"}
    resp = test_client.patch(
        "/api/guilds/g-fbad/foreman-config",
        headers=headers,
        json={"tool_env_vars": {"gemini": [{"key": "GEMINI_API_KEY", "value": "x"}]}},
    )
    assert resp.status_code == 422


def test_foreman_config_dedups_duplicate_keys_preferring_nonempty(client):
    """The guild edit screen can submit the same key twice (a well-known field
    plus a free-form row). The stored config keeps one entry, and a blank value
    never wins over a real one."""
    test_client, db_url = client
    token = make_auth_token(db_url)  # owner of g-fdup
    insert_guild(db_url, "g-fdup")
    headers = {"Authorization": f"Bearer {token}"}

    patch = test_client.patch(
        "/api/guilds/g-fdup/foreman-config",
        headers=headers,
        json={
            "env_vars": [
                {"key": "AWS_BEARER_TOKEN_BEDROCK", "value": "real-token"},
                {"key": "AWS_BEARER_TOKEN_BEDROCK", "value": ""},
            ],
        },
    )
    assert patch.status_code == 200
    env = patch.json()["env_vars"]
    assert env == [{"key": "AWS_BEARER_TOKEN_BEDROCK", "value": "real-token"}]


def test_foreman_config_bedrock_without_model_rejected(client, monkeypatch):
    """Regression for #817: saving provider=bedrock with no model configured must be
    rejected up front — Bedrock inference profiles are AWS-account-scoped, so silently
    accepting this would only fail later, opaquely, against a placeholder ARN."""
    monkeypatch.delenv("FOREMAN_BEDROCK_MODEL", raising=False)
    test_client, db_url = client
    token = make_auth_token(db_url)
    insert_guild(db_url, "g-fconf2")
    headers = {"Authorization": f"Bearer {token}"}

    patch = test_client.patch(
        "/api/guilds/g-fconf2/foreman-config",
        headers=headers,
        json={"provider": "bedrock"},
    )
    assert patch.status_code == 400

    got = test_client.get("/api/guilds/g-fconf2/foreman-config", headers=headers)
    # env_defaults is a read-only view of the process environment, not stored
    # config — the rejected save must have persisted nothing else.
    assert {k: v for k, v in got.json().items() if k != "env_defaults"} == {}


def test_foreman_config_bedrock_with_model_accepted(client, monkeypatch):
    """A model supplied alongside provider=bedrock passes validation."""
    monkeypatch.delenv("FOREMAN_BEDROCK_MODEL", raising=False)
    test_client, db_url = client
    token = make_auth_token(db_url)
    insert_guild(db_url, "g-fconf3")
    headers = {"Authorization": f"Bearer {token}"}

    patch = test_client.patch(
        "/api/guilds/g-fconf3/foreman-config",
        headers=headers,
        json={
            "provider": "bedrock",
            "model": "arn:aws:bedrock:us-east-1:111111111111:inference-profile/us.anthropic.claude-sonnet-4-6",
        },
    )
    assert patch.status_code == 200


# ---------------------------------------------------------------------------
# guild settings — pre_agents_prompt
# ---------------------------------------------------------------------------


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_guild_settings_default_empty(client):
    test_client, db_url = client
    token = make_auth_token(db_url)  # owner
    insert_guild(db_url, "g-set1")
    resp = test_client.get("/api/guilds/g-set1/settings", headers=_auth(token))
    assert resp.status_code == 200
    assert resp.json() == {"pre_agents_prompt": None, "pre_agents_prompt_updated_at": None}


def test_guild_settings_patch_round_trip_and_clear(client):
    test_client, db_url = client
    token = make_auth_token(db_url)
    insert_guild(db_url, "g-set2")
    h = _auth(token)

    patch = test_client.patch(
        "/api/guilds/g-set2/settings", headers=h, json={"pre_agents_prompt": "Be careful."}
    )
    assert patch.status_code == 200
    assert patch.json()["pre_agents_prompt"] == "Be careful."
    assert patch.json()["pre_agents_prompt_updated_at"]

    got = test_client.get("/api/guilds/g-set2/settings", headers=h).json()
    assert got["pre_agents_prompt"] == "Be careful."

    # null and whitespace-only both clear it
    for cleared in (None, "   \n"):
        test_client.patch("/api/guilds/g-set2/settings", headers=h, json={"pre_agents_prompt": "x"})
        resp = test_client.patch(
            "/api/guilds/g-set2/settings", headers=h, json={"pre_agents_prompt": cleared}
        )
        assert resp.status_code == 200
        assert resp.json()["pre_agents_prompt"] is None


def test_guild_settings_patch_without_field_is_noop(client):
    test_client, db_url = client
    token = make_auth_token(db_url)
    insert_guild(db_url, "g-set3")
    h = _auth(token)
    test_client.patch("/api/guilds/g-set3/settings", headers=h, json={"pre_agents_prompt": "keep"})
    resp = test_client.patch("/api/guilds/g-set3/settings", headers=h, json={})
    assert resp.status_code == 200
    assert resp.json()["pre_agents_prompt"] == "keep"


def test_guild_settings_patch_rejects_oversized(client):
    test_client, db_url = client
    token = make_auth_token(db_url)
    insert_guild(db_url, "g-set4")
    resp = test_client.patch(
        "/api/guilds/g-set4/settings",
        headers=_auth(token),
        json={"pre_agents_prompt": "x" * 20_001},
    )
    assert resp.status_code == 422


def test_guild_settings_patch_owner_only(client):
    from helpers import insert_member

    test_client, db_url = client
    insert_guild(db_url, "g-set5")
    insert_member(db_url, "g-set5", "plain-member", role="member")
    member_token = make_auth_token(db_url, user_id="plain-member", username="pm")
    h = _auth(member_token)
    assert (
        test_client.patch(
            "/api/guilds/g-set5/settings", headers=h, json={"pre_agents_prompt": "nope"}
        ).status_code
        == 403
    )
    # members may read
    assert test_client.get("/api/guilds/g-set5/settings", headers=h).status_code == 200


def test_guild_settings_requires_membership(client):
    test_client, db_url = client
    insert_guild(db_url, "g-set6")
    outsider = make_auth_token(db_url, user_id="outsider", username="out")
    assert (
        test_client.get("/api/guilds/g-set6/settings", headers=_auth(outsider)).status_code == 403
    )
    assert test_client.get("/api/guilds/g-set6/settings").status_code == 401


def test_get_guild_pre_agents_prompt_helper(client):
    import asyncio

    from guild_settings import get_guild_pre_agents_prompt

    test_client, db_url = client
    token = make_auth_token(db_url)
    insert_guild(db_url, "g-set7")
    test_client.patch(
        "/api/guilds/g-set7/settings", headers=_auth(token), json={"pre_agents_prompt": "hello"}
    )
    assert asyncio.run(get_guild_pre_agents_prompt("g-set7")) == "hello"
    assert asyncio.run(get_guild_pre_agents_prompt("missing")) is None


# ---------------------------------------------------------------------------
# browse_repos — shared Projects browsing list (#1453)
# ---------------------------------------------------------------------------


def test_browse_repos_round_trip_isolated_per_guild(client):
    test_client, db_url = client
    h = _auth(make_auth_token(db_url))
    insert_guild(db_url, "g-br1")
    insert_guild(db_url, "g-br2")
    assert test_client.get("/guilds/g-br1", headers=h).json()["browse_repos"] is None

    resp = test_client.put(
        "/api/guilds/g-br1/browse-repos", headers=h, json={"repos": ["a/b", "c/.github", "a/b"]}
    )
    assert resp.status_code == 200
    assert resp.json() == {"browse_repos": ["a/b", "c/.github"]}
    assert test_client.get("/guilds/g-br1", headers=h).json()["browse_repos"] == [
        "a/b",
        "c/.github",
    ]
    assert test_client.get("/guilds/g-br2", headers=h).json()["browse_repos"] is None

    # empty is a saved selection, distinct from never-saved (None)
    test_client.put("/api/guilds/g-br1/browse-repos", headers=h, json={"repos": []})
    assert test_client.get("/guilds/g-br1", headers=h).json()["browse_repos"] == []


def test_browse_repos_rejects_invalid_names(client):
    test_client, db_url = client
    h = _auth(make_auth_token(db_url))
    insert_guild(db_url, "g-br3")
    for bad in (["no-slash"], ["a/b/c"], ["../x"], ["a/.."], ["a/b"] * 101):
        resp = test_client.put("/api/guilds/g-br3/browse-repos", headers=h, json={"repos": bad})
        assert resp.status_code == 422, bad


def test_browse_repos_authorization(client):
    from helpers import insert_member

    test_client, db_url = client
    insert_guild(db_url, "g-br4")
    insert_member(db_url, "g-br4", "br-member", role="member")
    insert_member(db_url, "g-br4", "br-viewer", role="viewer")
    body = {"repos": ["a/b"]}
    url = "/api/guilds/g-br4/browse-repos"
    member = _auth(make_auth_token(db_url, user_id="br-member", username="brm"))
    viewer = _auth(make_auth_token(db_url, user_id="br-viewer", username="brv"))
    outsider = _auth(make_auth_token(db_url, user_id="br-out", username="bro"))
    assert test_client.put(url, headers=member, json=body).status_code == 200
    assert test_client.put(url, headers=viewer, json=body).status_code == 403
    assert test_client.put(url, headers=outsider, json=body).status_code == 403
    assert test_client.put(url, json=body).status_code == 401


def test_browse_projects_round_trip(client):
    test_client, db_url = client
    h = _auth(make_auth_token(db_url))
    insert_guild(db_url, "g-bp1")
    proj = {
        "id": "1",
        "name": "Roadmap",
        "url": "https://github.com/orgs/a/projects/1",
        "owner": "a",
        "kind": "org",
    }
    resp = test_client.put(
        "/api/guilds/g-bp1/browse-projects", headers=h, json={"projects": [proj, proj]}
    )
    assert resp.status_code == 200
    assert resp.json() == {"browse_projects": [proj]}
    assert test_client.get("/guilds/g-bp1", headers=h).json()["browse_projects"] == [proj]
