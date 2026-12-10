"""WebSocket admission and role binding use real credentials, not auth overrides."""

import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from events import connections, foreman_connections
from helpers import (
    _sync_session,
    insert_guild,
    insert_member,
    insert_task,
    insert_worker,
    make_auth_token,
)
from models import Agent, Guild, GuildMember, UserSession, Worker
from sqlalchemy import delete, select, update
from starlette.websockets import WebSocketDisconnect
from utils import verify_foreman_jwt


def proxy_token(secret, slug, *, exp=None, header=None):
    def encode(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    body = f"{encode(header or {'alg': 'HS256', 'typ': 'JWT'})}.{encode({'sub': 'pioneer-foreman', 'slug': slug, 'exp': time.time() + 60 if exp is None else exp})}"
    signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
    return body + "." + base64.urlsafe_b64encode(signature).rstrip(b"=").decode()


def worker_headers(db_url, worker_id):
    token = f"secret-{worker_id}"
    with _sync_session(db_url) as db:
        db.execute(update(Worker).where(Worker.id == worker_id).values(auth_token=token))
        db.commit()
    return {"Authorization": f"Bearer {token}"}


def assert_denied(client, slug, *, token=None, headers=None):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            f"/ws/{slug}" + (f"?token={token}" if token is not None else ""),
            headers=headers or {},
        ):
            pytest.fail("Unauthorized socket upgraded")
    assert not connections.get(slug)


@pytest.mark.parametrize("credential", [None, "", "invalid", "nonmember", "deleted"])
def test_browser_denied_before_subscription(client, credential):
    c, db_url = client
    slug = f"ws-denied-{credential}"
    insert_guild(db_url, slug)
    token = credential
    if credential in {"nonmember", "deleted"}:
        token = make_auth_token(db_url, user_id=f"ws-{credential}")
    if credential == "deleted":
        with _sync_session(db_url) as db:
            db.execute(delete(UserSession).where(UserSession.token == token))
            db.commit()
    assert_denied(c, slug, token=token)


@pytest.mark.parametrize("role", ["owner", "member", "viewer"])
def test_member_can_receive_broadcasts(client, role):
    c, db_url = client
    slug = f"ws-role-{role}"
    insert_guild(db_url, slug)
    insert_member(db_url, slug, "ws-role-user", role)
    token = make_auth_token(db_url, "ws-role-user")
    with c.websocket_connect(f"/ws/{slug}?token={token}") as ws:
        assert len(connections[slug]) == 1
        c.portal.call(__import__("events").broadcast, slug, {"type": "private-event"})
        assert ws.receive_json() == {"type": "private-event"}


@pytest.mark.parametrize("deleted", ["guild", "member"])
def test_soft_deleted_rows_deny_admission(client, deleted):
    c, db_url = client
    slug = f"ws-soft-{deleted}"
    insert_guild(db_url, slug)
    token = make_auth_token(db_url)
    with _sync_session(db_url) as db:
        pk = db.scalar(select(Guild.id).where(Guild.slug == slug))
        model = Guild if deleted == "guild" else GuildMember
        condition = Guild.id == pk if deleted == "guild" else GuildMember.guild_id == pk
        db.execute(update(model).where(condition).values(deleted_at=datetime.now(UTC)))
        db.commit()
    assert_denied(c, slug, token=token)


def test_authentication_race_never_subscribes(client, monkeypatch):
    c, db_url = client
    slug = "ws-race"
    insert_guild(db_url, slug)

    async def reject(*args):
        from events import broadcast

        assert not connections.get(slug)
        await broadcast(slug, {"type": "secret"})
        raise ValueError("denied")

    monkeypatch.setattr("routes.websocket.resolve_websocket_principal", reject)
    assert_denied(c, slug, token="bad")


def test_worker_registration_to_socket(client):
    c, db_url = client
    slug = "ws-register"
    insert_guild(db_url, slug)
    assert c.post(f"/guilds/{slug}/workers", json={}).status_code == 401
    user_token = make_auth_token(db_url)
    response = c.post(
        f"/guilds/{slug}/workers",
        json={"user": "forged-user"},
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert response.status_code == 200
    worker = response.json()
    headers = {"Authorization": f"Bearer {worker['auth_token']}"}
    with c.websocket_connect(f"/ws/{slug}", headers=headers) as ws:
        for agent in ["ws-slot-1", "ws-slot-2"]:
            ws.send_json(
                {"type": "join", "agentId": agent, "workerId": worker["id"], "agentType": "worker"}
            )
            assert ws.receive_json()["type"] == "agent-joined"
    with _sync_session(db_url) as db:
        assert db.get(Worker, worker["id"]).user_id == "gh-user-test"
    insert_guild(db_url, "ws-other")
    assert_denied(c, "ws-other", headers=headers)
    assert_denied(c, slug, token=worker["auth_token"])


@pytest.mark.parametrize(
    "message",
    [
        {"type": "join", "agentId": "ws-forged", "agentType": "worker", "workerId": "w-other"},
        {"type": "join", "agentId": "ws-forged", "agentType": "foreman", "external": True},
        {"type": "task-update", "taskId": "missing", "state": "done"},
        {"type": "agent-state", "agentId": "foreign", "state": "working"},
        {"type": "task-assigned", "taskId": "forged"},
        {"type": "unknown", "secret": "injected"},
        {"type": "ping", "workerId": "w-other", "agentId": "foreign"},
    ],
)
def test_worker_cannot_spoof_roles_or_ownership(client, message):
    c, db_url = client
    slug = "ws-forgery-" + message["type"] + str(message.get("external", ""))
    insert_guild(db_url, slug)
    wid = "w-" + slug
    insert_worker(db_url, slug, wid)
    headers = worker_headers(db_url, wid)
    with c.websocket_connect(f"/ws/{slug}", headers=headers) as ws:
        ws.send_json(message)
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert slug not in foreman_connections
    with _sync_session(db_url) as db:
        assert db.get(Agent, "ws-forged") is None


def test_browser_cannot_claim_proxy(client):
    c, db_url = client
    slug = "ws-browser-proxy"
    insert_guild(db_url, slug)
    token = make_auth_token(db_url)
    with c.websocket_connect(f"/ws/{slug}?token={token}") as ws:
        ws.send_json({"type": "join", "agentType": "foreman", "external": True})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert slug not in foreman_connections


@pytest.mark.parametrize(
    "case", ["valid", "expired", "wrong-guild", "wrong-key", "no-key", "bad-header", "nan"]
)
def test_proxy_credentials(client, monkeypatch, case):
    c, db_url = client
    slug = f"ws-proxy-{case}"
    insert_guild(db_url, slug)
    monkeypatch.setenv("PIONEER_FOREMAN_KEY", "secret" if case != "no-key" else "")
    token = proxy_token(
        "wrong" if case == "wrong-key" else "secret",
        "other" if case == "wrong-guild" else slug,
        exp=0 if case == "expired" else float("nan") if case == "nan" else None,
        header={"alg": "none"} if case == "bad-header" else None,
    )
    headers = {"Authorization": f"Bearer {token}"}
    if case != "valid":
        assert_denied(c, slug, headers=headers)
        return
    with c.websocket_connect(f"/ws/{slug}", headers=headers) as ws:
        ws.send_json({"type": "join", "agentType": "foreman", "external": True})
        assert ws.receive_json()["type"] == "foreman-registered"
        assert ws.receive_json()["type"] == "agent-joined"
        assert foreman_connections.get(slug) is not None


def test_idle_revoked_session_is_unsubscribed(client):
    c, db_url = client
    slug = "ws-revoke"
    insert_guild(db_url, slug)
    token = make_auth_token(db_url)
    with c.websocket_connect(f"/ws/{slug}?token={token}") as ws:
        with _sync_session(db_url) as db:
            db.execute(delete(UserSession).where(UserSession.token == token))
            db.commit()
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
        assert not connections.get(slug)


@pytest.mark.parametrize("foreign_guild", [False, True])
def test_worker_cannot_modify_another_workers_task(client, foreign_guild):
    c, db_url = client
    slug = f"ws-task-owner-{foreign_guild}"
    other = slug + "-other" if foreign_guild else slug
    insert_guild(db_url, slug)
    if foreign_guild:
        insert_guild(db_url, other)
    wid = "w-" + slug
    other_wid = wid + "-other"
    insert_worker(db_url, slug, wid)
    insert_worker(db_url, other, other_wid)
    task_id = "t-" + slug
    insert_task(db_url, other, task_id, worker_id=other_wid, state="working")
    with c.websocket_connect(f"/ws/{slug}", headers=worker_headers(db_url, wid)) as ws:
        with _sync_session(db_url) as db:
            before = db.get(Worker, wid).last_seen
        ws.send_json({"type": "task-update", "workerId": wid, "taskId": task_id, "state": "done"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
        with _sync_session(db_url) as db:
            from models import Task

            assert db.get(Task, task_id).state == "working"
            assert db.get(Worker, wid).last_seen == before


@pytest.mark.parametrize("case", ["viewer", "outsider", "invalid"])
def test_worker_issuance_requires_a_writing_member(client, case):
    c, db_url = client
    slug = f"ws-issuance-{case}"
    insert_guild(db_url, slug)
    token = make_auth_token(db_url, user_id=f"ws-issuance-{case}")
    if case == "viewer":
        insert_member(db_url, slug, f"ws-issuance-{case}", "viewer")
    response = c.post(
        f"/guilds/{slug}/workers",
        json={},
        headers={"Authorization": f"Bearer {token if case != 'invalid' else 'invalid'}"},
    )
    assert response.status_code == (401 if case == "invalid" else 403)


@pytest.mark.parametrize("revoke", ["member", "guild", "role", "proxy-expiry", "worker-token"])
def test_idle_authority_changes_close_socket(client, monkeypatch, revoke):
    c, db_url = client
    slug = f"ws-idle-{revoke}"
    insert_guild(db_url, slug)
    headers = {}
    query = ""
    if revoke == "proxy-expiry":
        monkeypatch.setenv("PIONEER_FOREMAN_KEY", "key")
        headers = {"Authorization": f"Bearer {proxy_token('key', slug, exp=time.time() + 1)}"}
    elif revoke == "worker-token":
        insert_worker(db_url, slug, "w-idle")
        headers = worker_headers(db_url, "w-idle")
    else:
        query = f"?token={make_auth_token(db_url)}"
    with c.websocket_connect(f"/ws/{slug}{query}", headers=headers) as ws:
        with _sync_session(db_url) as db:
            pk = db.scalar(select(Guild.id).where(Guild.slug == slug))
            if revoke == "member":
                db.execute(
                    update(GuildMember)
                    .where(GuildMember.guild_id == pk)
                    .values(deleted_at=datetime.now(UTC))
                )
            elif revoke == "role":
                db.execute(
                    update(GuildMember).where(GuildMember.guild_id == pk).values(role="viewer")
                )
            elif revoke == "guild":
                db.execute(update(Guild).where(Guild.id == pk).values(deleted_at=datetime.now(UTC)))
            elif revoke == "worker-token":
                db.execute(update(Worker).where(Worker.id == "w-idle").values(auth_token=None))
            db.commit()
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
        assert not connections.get(slug)


def test_conflicting_credentials_and_unknown_guild(client):
    c, db_url = client
    insert_guild(db_url, "ws-conflict")
    token = make_auth_token(db_url)
    assert_denied(c, "ws-conflict", token=token, headers={"Authorization": "Bearer other"})
    assert_denied(c, "ws-does-not-exist", token=token)


@pytest.mark.parametrize("exp", [float("nan"), float("inf"), True, "tomorrow", 0])
def test_jwt_requires_finite_numeric_future_expiry(exp):
    assert not verify_foreman_jwt(proxy_token("key", "slug", exp=exp), "key", "slug")
