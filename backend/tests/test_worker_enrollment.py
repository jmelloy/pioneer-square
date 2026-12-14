"""DNSid enrollment grants identity a review queue entry, not guild access."""

import secrets
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from helpers import _sync_session, insert_guild, insert_member, make_auth_token
from models import Guild, Worker, WorkerEnrollment
from sqlmodel import select


@pytest.fixture
def enrollment(client, monkeypatch):
    http, db_url = client
    slug = "dnsid-" + secrets.token_hex(4)
    insert_guild(db_url, slug)
    monkeypatch.setenv("PIONEER_DNSID_ENROLLMENT_ENABLED", "true")
    monkeypatch.delenv("PIONEER_DNSID_ISSUER", raising=False)
    monkeypatch.delenv("PIONEER_DNSID_AUDIENCE", raising=False)
    verify = Mock(return_value=("https://oidc-sandbox.dnsid.ai", "agent.example"))
    monkeypatch.setattr("worker_enrollment._verify_token", verify)
    owner = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    return http, db_url, slug, owner, verify


def _guild_rows(db, model, slug):
    return list(
        db.scalars(select(model).join(Guild, model.guild_id == Guild.id).where(Guild.slug == slug))
    )


def _request(http, slug, **data):
    return http.post(
        f"/guilds/{slug}/worker-enrollments",
        headers={"Authorization": "Bearer dnsid-token"},
        json={"repos": ["owner/repo"], **data},
    )


def test_config_pins_sandbox_issuer_and_guild_audience(enrollment):
    http, _, slug, _, _ = enrollment
    response = http.get(f"/guilds/{slug}/worker-enrollment-config")
    assert response.status_code == 200
    assert response.json() == {
        "issuer": "https://oidc-sandbox.dnsid.ai",
        "audience": "pioneer-square:worker-enrollment:" + slug,
    }


def test_pending_identity_gets_no_worker_or_credentials(enrollment):
    http, db_url, slug, owner, verify = enrollment
    response = _request(http, slug, user="gh-user-test")
    assert response.status_code == 200, response.text
    pending = response.json()
    assert pending["status"] == "pending"
    assert "auth_token" not in pending
    assert _request(http, slug).json() == pending
    with _sync_session(db_url) as db:
        assert _guild_rows(db, Worker, slug) == []
        assert len(_guild_rows(db, WorkerEnrollment, slug)) == 1
    assert (
        http.get(
            "/auth/github/token",
            params={"guild_id": slug},
            headers={"Authorization": "Bearer dnsid-token"},
        ).status_code
        == 401
    )
    assert (
        http.post(
            f"/guilds/{slug}/workers", json={}, headers={"Authorization": "Bearer dnsid-token"}
        ).status_code
        == 401
    )
    listed = http.get(f"/guilds/{slug}/worker-enrollments", headers=owner)
    assert listed.status_code == 200
    assert listed.json()[0]["subject"] == "agent.example"
    verify.assert_called()


def test_only_owner_can_approve_then_identity_claims_once(enrollment):
    http, db_url, slug, owner, _ = enrollment
    pending = _request(http, slug).json()
    path = f"/guilds/{slug}/worker-enrollments/{pending['id']}/decision"
    insert_member(db_url, slug, "enrollment-member", role="member")
    member = {"Authorization": f"Bearer {make_auth_token(db_url, 'enrollment-member')}"}
    assert http.post(path, json={"approve": True}).status_code == 401
    assert http.post(path, headers=member, json={"approve": True}).status_code == 403
    assert http.get(f"/guilds/{slug}/worker-enrollments", headers=member).status_code == 403
    assert http.post(path, headers=owner, json={"approve": True}).status_code == 200
    assert http.post(path, headers=owner, json={"approve": True}).status_code == 409
    with _sync_session(db_url) as db:
        assert _guild_rows(db, Worker, slug) == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: _request(http, slug, repos=["evil/changed"]), range(2)))
    assert all(response.status_code == 200 for response in responses)
    first, second = [response.json() for response in responses]
    assert first == second
    assert first["status"] == "approved"
    assert first["repos"] == ["owner/repo"]
    with _sync_session(db_url) as db:
        workers = _guild_rows(db, Worker, slug)
        assert len(workers) == 1
        assert workers[0].user_id == "gh-user-test"
    assert (
        http.get(
            "/auth/github/token",
            params={"guild_id": slug},
            headers={"Authorization": f"Bearer {first['auth_token']}"},
        ).status_code
        == 200
    )


def test_rejected_identity_cannot_claim(enrollment):
    http, db_url, slug, owner, _ = enrollment
    pending = _request(http, slug).json()
    response = http.post(
        f"/guilds/{slug}/worker-enrollments/{pending['id']}/decision",
        headers=owner,
        json={"approve": False},
    )
    assert response.json()["status"] == "rejected"
    assert _request(http, slug).status_code == 403
    with _sync_session(db_url) as db:
        assert _guild_rows(db, Worker, slug) == []


def test_disabled_or_invalid_enrollment_creates_nothing(enrollment, monkeypatch):
    http, db_url, slug, _, verify = enrollment
    monkeypatch.delenv("PIONEER_DNSID_ENROLLMENT_ENABLED")
    assert _request(http, slug).status_code == 404
    verify.assert_not_called()
    monkeypatch.setenv("PIONEER_DNSID_ENROLLMENT_ENABLED", "true")
    assert http.post(f"/guilds/{slug}/worker-enrollments", json={}).status_code == 401
    verify.side_effect = ValueError("bad token: secret response")
    response = _request(http, slug)
    assert response.status_code == 401
    assert "secret" not in response.text
    with _sync_session(db_url) as db:
        assert _guild_rows(db, WorkerEnrollment, slug) == []


def test_approval_cannot_cross_guild_or_subject(enrollment):
    http, db_url, slug, owner, verify = enrollment
    pending = _request(http, slug).json()
    insert_guild(db_url, "dnsid-other")
    assert (
        http.post(
            f"/guilds/dnsid-other/worker-enrollments/{pending['id']}/decision",
            headers=owner,
            json={"approve": True},
        ).status_code
        == 404
    )
    path = f"/guilds/{slug}/worker-enrollments/{pending['id']}/decision"
    assert http.post(path, headers=owner, json={"approve": True}).status_code == 200
    verify.return_value = ("https://oidc-sandbox.dnsid.ai", "different.example")
    assert _request(http, slug).json()["status"] == "pending"
