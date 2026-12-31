"""Normalized installation grants and atomic, transaction-owned repository caching."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import github_installations as cache
import httpx
import pytest
from _test_config import TEST_DATABASE_URL
from db.github_installations import list_installation_ids, replace_installation_bindings
from models import GithubAppInstallation, GithubInstallationRepository, Guild
from sqlalchemy import func
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession


@pytest.fixture
async def db(_setup_schema):
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as session:
        yield session
        await session.rollback()
    await engine.dispose()


@pytest.fixture
def install_http(monkeypatch):
    original_client = httpx.AsyncClient
    token = Mock(return_value="ephemeral-installation-token")
    monkeypatch.setattr(cache, "get_app_installation_token", token)

    def install(handler):
        requests = []

        def respond(request):
            requests.append(request)
            return handler(request)

        transport = httpx.MockTransport(respond)
        monkeypatch.setattr(
            cache.httpx,
            "AsyncClient",
            lambda **kwargs: original_client(transport=transport, **kwargs),
        )
        return requests, token

    return install


async def installation(db, *, repositories=None, age=None, active=True):
    installation_id = uuid4().hex
    row = GithubAppInstallation(
        installation_id=installation_id,
        active=active,
        repositories_synced_at=datetime.now(UTC) - age if age is not None else None,
    )
    db.add(row)
    await db.flush()
    for payload in repositories or []:
        db.add(
            GithubInstallationRepository(
                installation_id=installation_id,
                full_name=payload["full_name"].casefold(),
                payload=payload,
            )
        )
    await db.flush()
    return row


async def payloads(db, installation_id):
    return list(
        (
            await db.exec(
                select(GithubInstallationRepository.payload).where(
                    GithubInstallationRepository.installation_id == installation_id
                )
            )
        ).all()
    )


async def test_binding_replacement_is_ordered_unique_and_preserves_inventory(db):
    guild = Guild(slug=uuid4().hex, created_at=datetime.now(UTC))
    db.add(guild)
    inventory = await installation(db, active=False)
    inventory.account = "existing-account"
    inventory.permissions = {"contents": "read"}
    placeholder = uuid4().hex
    await replace_installation_bindings(
        db, guild.id, [placeholder, inventory.installation_id, placeholder]
    )
    assert await list_installation_ids(db, guild.id) == [placeholder, inventory.installation_id]
    await db.refresh(inventory)
    assert inventory.account == "existing-account"
    assert inventory.permissions == {"contents": "read"}
    assert not inventory.active
    created = await db.get(GithubAppInstallation, placeholder)
    assert created.account == ""
    assert created.repository_selection == "all"
    assert created.permissions == {}
    assert created.repositories_synced_at is None
    guild_pk = guild.id
    await replace_installation_bindings(db, guild_pk, [])
    assert await list_installation_ids(db, guild_pk) == []
    await db.rollback()
    assert await db.get(Guild, guild_pk) is None
    assert await db.get(GithubAppInstallation, placeholder) is None


async def test_repeat_cache_hit_preserves_full_payload_and_mints_off_event_loop(db, install_http):
    row = await installation(db)
    repository = {"full_name": "Org/Repo", "id": 7, "private": True, "permissions": {"pull": True}}
    requests, token = install_http(
        lambda _: httpx.Response(200, json={"total_count": 1, "repositories": [repository]})
    )
    event_loop_thread = threading.get_ident()
    mint_threads = []

    def mint(_):
        mint_threads.append(threading.get_ident())
        return "ephemeral-installation-token"

    token.side_effect = mint
    assert await cache.list_installation_repositories(db, row.installation_id) == [repository]
    assert await cache.list_installation_repositories(db, row.installation_id) == [repository]
    assert len(requests) == 1
    assert token.call_count == 1
    assert mint_threads[0] != event_loop_thread
    stored = await db.get(GithubInstallationRepository, (row.installation_id, "org/repo"))
    assert stored.payload == repository
    assert row.repositories_synced_at is not None
    installation_id = row.installation_id
    await db.rollback()
    assert await db.get(GithubAppInstallation, installation_id) is None


@pytest.mark.parametrize("force,age", [(False, timedelta(minutes=6)), (True, timedelta(seconds=1))])
async def test_expired_or_forced_cache_replaces_removed_repositories(db, install_http, force, age):
    row = await installation(db, repositories=[{"full_name": "org/old"}], age=age)
    requests, _ = install_http(
        lambda _: httpx.Response(200, json={"total_count": 0, "repositories": []})
    )
    assert await cache.list_installation_repositories(db, row.installation_id, force=force) == []
    assert await cache.list_installation_repositories(db, row.installation_id) == []
    assert await payloads(db, row.installation_id) == []
    assert len(requests) == 1


async def test_partial_webhook_rows_are_stale_and_pagination_collects_full_payloads(
    db, install_http
):
    row = await installation(db, repositories=[{"full_name": "org/partial"}])
    repositories = [{"full_name": f"org/repo-{number}", "id": number} for number in range(3)]

    def respond(request):
        page = int(request.url.params["page"])
        assert request.url.params["per_page"] == "100"
        assert request.headers["Authorization"] == "Bearer ephemeral-installation-token"
        return httpx.Response(
            200,
            json={
                "total_count": 3,
                "repositories": repositories[:2] if page == 1 else repositories[2:],
            },
            headers={
                "Link": '<https://api.github.com/installation/repositories?page=2>; rel="next"'
            }
            if page == 1
            else {},
        )

    requests, _ = install_http(respond)
    assert await cache.list_installation_repositories(db, row.installation_id) == repositories
    assert len(requests) == 2
    assert len(await payloads(db, row.installation_id)) == 3


@pytest.mark.parametrize("failure", ["http", "malformed", "incomplete", "response"])
async def test_failed_pagination_never_replaces_cache_or_timestamp(db, install_http, failure):
    old = {"full_name": "org/old", "id": 1}
    row = await installation(db, repositories=[old], age=timedelta(minutes=6))
    timestamp = row.repositories_synced_at

    def respond(request):
        if request.url.params["page"] == "1":
            return httpx.Response(
                200, json={"total_count": 2, "repositories": [{"full_name": "org/new"}]}
            )
        if failure == "http":
            return httpx.Response(403, json={"message": "Forbidden"})
        if failure == "response":
            return httpx.Response(200, json=[])
        if failure == "malformed":
            return httpx.Response(200, json={"total_count": 2, "repositories": [{}]})
        return httpx.Response(200, json={"total_count": 2, "repositories": []})

    install_http(respond)
    with pytest.raises(httpx.HTTPStatusError if failure == "http" else ValueError):
        await cache.list_installation_repositories(db, row.installation_id)
    assert await payloads(db, row.installation_id) == [old]
    await db.refresh(row)
    assert row.repositories_synced_at == timestamp


@pytest.mark.parametrize("active", [True, False])
async def test_unknown_or_suspended_installations_reject_without_http(db, install_http, active):
    installation_id = uuid4().hex
    if not active:
        row = await installation(
            db, active=False, repositories=[{"full_name": "org/repo"}], age=timedelta(seconds=1)
        )
        installation_id = row.installation_id
    requests, token = install_http(lambda _: pytest.fail("HTTP must not be called"))
    with pytest.raises(ValueError):
        await cache.list_installation_repositories(db, installation_id)
    assert requests == []
    token.assert_not_called()


async def test_webhook_removal_waits_for_refresh_and_cannot_be_overwritten(db, monkeypatch):
    from routes.github_app import installation_inventory

    row = await installation(db)
    await db.commit()
    started = asyncio.Event()
    release = asyncio.Event()
    original_client = httpx.AsyncClient

    async def respond(request):
        started.set()
        await release.wait()
        return httpx.Response(
            200, json={"total_count": 1, "repositories": [{"full_name": "org/repo"}]}
        )

    monkeypatch.setattr(cache, "get_app_installation_token", lambda _: "installation-token")
    monkeypatch.setattr(
        cache.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    async def refresh():
        await cache.list_installation_repositories(db, row.installation_id)
        await db.commit()

    refresh_task = asyncio.create_task(refresh())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        async with AsyncSession(db.bind, expire_on_commit=False) as webhook_db:
            acquired = (
                await webhook_db.exec(
                    select(
                        func.pg_try_advisory_xact_lock(
                            func.hashtextextended(f"app-installation:{row.installation_id}", 0)
                        )
                    )
                )
            ).one()
            assert not acquired
            webhook_task = asyncio.create_task(
                installation_inventory(
                    webhook_db,
                    "installation_repositories",
                    {
                        "action": "removed",
                        "installation": {"id": row.installation_id},
                        "repositories_removed": [{"full_name": "org/repo"}],
                    },
                    f"remove-{row.installation_id}",
                )
            )
            release.set()
            await asyncio.wait_for(asyncio.gather(refresh_task, webhook_task), timeout=5)
        await db.refresh(row)
        assert row.repositories_synced_at is None
        assert await payloads(db, row.installation_id) == []
    finally:
        release.set()
        if not refresh_task.done():
            refresh_task.cancel()
            await asyncio.gather(refresh_task, return_exceptions=True)


async def test_missing_app_token_rejects_without_http(db, install_http):
    row = await installation(db)
    requests, token = install_http(lambda _: pytest.fail("HTTP must not be called"))
    token.return_value = None
    with pytest.raises(ValueError, match="not configured"):
        await cache.list_installation_repositories(db, row.installation_id)
    assert requests == []
    assert row.repositories_synced_at is None


@pytest.mark.parametrize("reverse", [False, True])
async def test_resolution_checks_single_and_multiple_grants_case_insensitively(
    db, install_http, reverse
):
    first = await installation(
        db, repositories=[{"full_name": "org/first"}], age=timedelta(seconds=1)
    )
    second = await installation(
        db, repositories=[{"full_name": "Org/Second"}], age=timedelta(seconds=1)
    )
    requests, token = install_http(lambda _: pytest.fail("Fresh cache must not make HTTP calls"))
    assert (
        await cache.resolve_repo_installation(db, "ORG/FIRST", [first.installation_id])
        == first.installation_id
    )
    bindings = [first.installation_id, second.installation_id]
    if reverse:
        bindings.reverse()
    assert (
        await cache.resolve_repo_installation(db, "org/SECOND", bindings) == second.installation_id
    )
    with pytest.raises(ValueError, match="not bound"):
        await cache.resolve_repo_installation(db, "org/second", [first.installation_id])
    assert requests == []
    token.assert_not_called()


async def test_resolution_refreshes_each_permitted_installation_only_once(db, install_http):
    first = await installation(db)
    second = await installation(db)
    unauthorized = await installation(
        db, repositories=[{"full_name": "org/outside"}], age=timedelta(seconds=1)
    )
    requests, token = install_http(
        lambda _: httpx.Response(
            200, json={"total_count": 1, "repositories": [{"full_name": "org/other"}]}
        )
    )
    with pytest.raises(ValueError, match="not bound"):
        await cache.resolve_repo_installation(
            db,
            "org/outside",
            [first.installation_id, second.installation_id, first.installation_id],
        )
    assert len(requests) == 2
    assert [call.args[0] for call in token.call_args_list] == sorted(
        [first.installation_id, second.installation_id]
    )
    assert unauthorized.installation_id not in [call.args[0] for call in token.call_args_list]


async def test_multiple_matching_grants_resolve_deterministically(db, install_http):
    first = await installation(
        db, repositories=[{"full_name": "org/repo"}], age=timedelta(seconds=1)
    )
    second = await installation(
        db, repositories=[{"full_name": "org/repo"}], age=timedelta(seconds=1)
    )
    requests, token = install_http(lambda _: pytest.fail("Fresh cache must not make HTTP calls"))
    expected = min(first.installation_id, second.installation_id)
    for ids in (
        [first.installation_id, second.installation_id],
        [second.installation_id, first.installation_id],
    ):
        assert await cache.resolve_repo_installation(db, "org/repo", ids) == expected
    assert requests == []
    token.assert_not_called()


async def test_resolution_no_bindings_invalid_names_and_suspension_reject(db, install_http):
    row = await installation(
        db, active=False, repositories=[{"full_name": "org/repo"}], age=timedelta(seconds=1)
    )
    requests, token = install_http(lambda _: pytest.fail("HTTP must not be called"))
    with pytest.raises(ValueError, match="No GitHub App installation"):
        await cache.resolve_repo_installation(db, "org/repo", [])
    for repo in (
        "",
        "repo",
        "org/",
        "/repo",
        "org/repo/path",
        "org/..",
        "org/.",
        "org/repo?x",
        "org/repo#x",
        "org/re po",
    ):
        with pytest.raises(ValueError, match="owner/repo"):
            await cache.resolve_repo_installation(db, repo, [row.installation_id])
    with pytest.raises(ValueError, match="not bound"):
        await cache.resolve_repo_installation(db, "org/repo", [row.installation_id])
    assert requests == []
    token.assert_not_called()
