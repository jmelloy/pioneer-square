"""Periodic re-minting of every App installation token and its permissions."""

import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import database
import github_app_auth
import github_app_refresh as refresh
import httpx
import pytest
from _test_config import TEST_DATABASE_URL
from models import GithubAppInstallation
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel.ext.asyncio.session import AsyncSession


@pytest.fixture
async def factory(_setup_schema, monkeypatch):
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(database, "AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


class FakeGitHub:
    """The two App endpoints the refresher uses. Unknown ids get a 500."""

    def __init__(self, monkeypatch, ids):
        self.permissions = {i: {"contents": "read"} for i in ids}
        self.statuses: dict[str, int] = {}
        self.suspended: set[str] = set()
        self.minted: list[str] = []
        self.tokens: list[str] = []
        monkeypatch.setattr(github_app_auth.httpx, "get", self.get)
        monkeypatch.setattr(github_app_auth.httpx, "post", self.post)
        monkeypatch.setattr(github_app_auth, "generate_jwt", lambda *_: "eyJhbGciOi.jwt.sig")
        monkeypatch.setenv("GITHUB_APP_ID", "123")
        monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "private-key")
        monkeypatch.delenv("GITHUB_APP_INSTALLATION_ID", raising=False)

    def _response(self, method, url, installation_id, payload):
        status = self.statuses.get(
            installation_id, 200 if installation_id in self.permissions else 500
        )
        return httpx.Response(
            status,
            json=payload if status == 200 else {"message": "Bad credentials"},
            request=httpx.Request(method, url, headers={"Authorization": "Bearer eyJ.a.b"}),
        )

    def get(self, url, **_):
        installation_id = url.rsplit("/", 1)[1]
        return self._response(
            "GET",
            url,
            installation_id,
            {
                "account": {"login": "octo"},
                "repository_selection": "all",
                "permissions": self.permissions.get(installation_id),
                "suspended_at": "2026-01-01T00:00:00Z"
                if installation_id in self.suspended
                else None,
            },
        )

    def post(self, url, **_):
        installation_id = url.split("/")[-2]
        token = f"ghs_{uuid4().hex}"
        response = self._response(
            "POST",
            url,
            installation_id,
            {
                "token": token,
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                "permissions": self.permissions.get(installation_id),
            },
        )
        if response.status_code == 200:
            self.minted.append(installation_id)
            self.tokens.append(token)
        return response


async def add_installations(factory, count=3):
    ids = [uuid4().hex for _ in range(count)]
    async with factory() as db:
        db.add_all(
            GithubAppInstallation(installation_id=i, repositories_synced_at=datetime.now(UTC))
            for i in ids
        )
        await db.commit()
    return ids


async def rows(factory, ids):
    async with factory() as db:
        return [await db.get(GithubAppInstallation, i) for i in ids]


async def test_all_three_installations_refresh_on_every_pass(factory, monkeypatch, caplog):
    ids = await add_installations(factory)
    github = FakeGitHub(monkeypatch, ids)
    caplog.set_level(logging.INFO)

    await refresh.refresh_all_installations_once()
    first = {i: github_app_auth.get_app_installation_token(i) for i in ids}
    assert sorted(github.minted) == sorted(ids)
    assert [r.permissions for r in await rows(factory, ids)] == [{"contents": "read"}] * 3

    github.permissions = {i: {"contents": "write", "checks": "read"} for i in ids}
    async with factory() as db:
        for i in ids:
            (await db.get(GithubAppInstallation, i)).repositories_synced_at = datetime.now(UTC)
        await db.commit()
    await refresh.refresh_all_installations_once()

    assert sorted(github.minted) == sorted(ids * 2)
    for row in await rows(factory, ids):
        assert row.permissions == {"contents": "write", "checks": "read"}
        assert row.repositories_synced_at is None  # grants are reloaded on next use
        # Replaced although the previous token was nowhere near expiry.
        assert (
            github_app_auth.get_app_installation_token(row.installation_id)
            != first[row.installation_id]
        )
    assert not any(token in caplog.text for token in github.tokens)
    for i in ids:
        assert f"app-installation:{i}/installation#" in caplog.text


async def test_one_failing_installation_does_not_stop_the_others(factory, monkeypatch, caplog):
    ids = sorted(await add_installations(factory))
    github = FakeGitHub(monkeypatch, ids)
    github.statuses[ids[0]] = 401

    await refresh.refresh_all_installations_once()

    assert sorted(github.minted) == ids[1:]
    assert f"refresh failed installation={ids[0]} error=HTTPStatusError" in caplog.text


async def test_env_suspended_and_deleted_installations(factory, monkeypatch):
    suspended, deleted = await add_installations(factory, 2)
    env_only = uuid4().hex
    github = FakeGitHub(monkeypatch, [suspended, deleted, env_only])
    monkeypatch.setenv("GITHUB_APP_INSTALLATION_ID", env_only)
    github.suspended.add(suspended)
    github.statuses[deleted] = 404

    await refresh.refresh_all_installations_once()

    assert github.minted == [env_only]
    assert [r.active for r in await rows(factory, [suspended, deleted, env_only])] == [
        False,
        False,
        True,
    ]

    github.suspended.clear()
    await refresh.refresh_all_installations_once()
    assert (await rows(factory, [suspended]))[0].active


async def test_no_app_configured_is_a_no_op(monkeypatch):
    monkeypatch.delenv("GITHUB_APP_ID", raising=False)
    monkeypatch.setattr(database, "AsyncSessionLocal", lambda: pytest.fail("touched database"))
    await refresh.refresh_all_installations_once()
