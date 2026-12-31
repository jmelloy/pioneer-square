"""Repository-scoped background credentials and lifecycle recovery (#1882)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from urllib.error import HTTPError

import database
import github_credentials
import pytest
import task_lifecycle
from _test_config import TEST_DATABASE_URL
from db import github_cache
from foreman import runner, tools
from github_credentials import GithubOperation
from github_labels import READY_LABELS
from helpers import (
    _sync_session,
    create_db,
    insert_guild,
    insert_task,
    make_auth_token,
    truncate_all,
)
from installation_helpers import set_bindings, set_repository_grants
from models import Guild, Task
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession


@pytest.fixture
def installed_guild(monkeypatch):
    create_db(TEST_DATABASE_URL)
    truncate_all(TEST_DATABASE_URL)
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(database, "AsyncSessionLocal", sessions)
    make_auth_token(TEST_DATABASE_URL, user_id="owner", username="owner-login")
    insert_guild(TEST_DATABASE_URL, "maintenance", owner_user_id="owner")
    with _sync_session(TEST_DATABASE_URL) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "maintenance"))
        guild.primary_repo = "org/b"
        set_bindings(db, guild, ["123", "456"])
        set_repository_grants(db, "123", ["org/a"])
        set_repository_grants(db, "456", ["org/b"])
        db.commit()
    monkeypatch.setattr(
        github_credentials, "get_app_installation_token", lambda installation: f"app-{installation}"
    )
    monkeypatch.setattr(github_credentials, "get_app_slug", lambda: "pioneer[bot]")
    for name in ("sync_task_links", "finalize_issue_phase", "broadcast_msg"):
        monkeypatch.setattr(task_lifecycle, name, AsyncMock())
    lookup = AsyncMock(wraps=tools._guild_github_token)
    monkeypatch.setattr(tools, "_guild_github_token", lookup)
    return TEST_DATABASE_URL


def _insert_task(db_url, task_id, repo, number=1, **kwargs):
    insert_task(db_url, "maintenance", task_id, issue_repo=repo, issue_number=number, **kwargs)


def _github_api(url, token):
    repo = "org/a" if "/org/a/" in url else "org/b"
    assert token == {"org/a": "app-123", "org/b": "app-456"}[repo]
    if "/reviews?" in url:
        return []
    return {"number": int(url.rsplit("/", 1)[1]), "state": "closed", "merged": repo == "org/a"}


@pytest.mark.parametrize("include_lines", [True, False])
async def test_pr_poll_uses_each_installation_and_finalizes_idempotently(
    installed_guild, monkeypatch, include_lines
):
    api = Mock(side_effect=_github_api)
    monkeypatch.setattr(tools, "_gh_api", api)
    tasks = []
    for repo in ("org/a", "org/b"):
        task_id = f"t-{repo[-1]}"
        url = f"https://github.com/{repo}/pull/1"
        _insert_task(installed_guild, task_id, repo, state="awaiting-review", pr_url=url)
        task = {"id": task_id, "pr_url": url}
        if repo == "org/a":
            task.update(pr_repo=repo, pr_number=1)
        tasks.append(task)
    for _ in range(2):
        lines = await runner._fetch_pr_status_lines(
            "maintenance", tasks, include_lines=include_lines
        )
        assert len(lines) == (2 if include_lines else 0)
    async with database.AsyncSessionLocal() as db:
        for task_id, reason in (("t-a", "pr_merged"), ("t-b", "pr_closed_unmerged")):
            task = await db.get(Task, task_id)
            assert task.state == "done"
            assert task.finished_at is not None
            assert task.completion_reason == reason
    assert task_lifecycle.broadcast_msg.await_count == 4
    assert [call.kwargs for call in tools._guild_github_token.await_args_list] == [
        {"repo": repo, "operation": GithubOperation.READ}
        for repo in ("org/a", "org/b", "org/a", "org/b")
    ]


@pytest.mark.parametrize("failure", ["credentials", "denied", "database"])
async def test_pr_poll_failure_does_not_switch_identity_or_block_other_installation(
    installed_guild, monkeypatch, failure
):
    if failure == "credentials":

        def app_token(installation):
            if installation == "123":
                raise RuntimeError("installation unavailable")
            return "app-456"

        monkeypatch.setattr(github_credentials, "get_app_installation_token", app_token)

    async def fetch(repo, number, token, *, db):
        if repo == "org/a":
            assert token == "app-123"
            if failure == "database":
                await db.exec(text("SELECT 1 / 0"))
            raise HTTPError("https://api.github.com", 403, "denied", {}, None)
        assert token == "app-456"
        await db.exec(text("SELECT 1"))
        return {"state": "closed", "merged": True}

    fetch_mock = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(tools, "fetch_pr_status", fetch_mock)
    tasks = []
    for repo in ("org/a", "org/b"):
        task_id = f"t-{repo[-1]}"
        url = f"https://github.com/{repo}/pull/1"
        _insert_task(installed_guild, task_id, repo, state="working", pr_url=url)
        tasks.append({"id": task_id, "pr_url": url})
    lines = await runner._fetch_pr_status_lines("maintenance", tasks)
    assert len(lines) == 1 and "t-b" in lines[0]
    assert fetch_mock.await_count == (1 if failure == "credentials" else 2)
    async with database.AsyncSessionLocal() as db:
        assert (await db.get(Task, "t-a")).state == "working"
        assert (await db.get(Task, "t-b")).completion_reason == "pr_merged"


async def test_closed_issue_sweep_keeps_inflight_work_and_recovers_both_installations(
    installed_guild, monkeypatch
):
    monkeypatch.setattr(tools, "_gh_api", Mock(side_effect=_github_api))
    for repo in ("org/a", "org/b"):
        for phase, state in (("issue", "pending"), ("execute", "working"), ("review", "failed")):
            _insert_task(installed_guild, f"t-{repo[-1]}-{phase}", repo, phase=phase, state=state)
    for _ in range(2):
        await runner._sweep_closed_issues("maintenance", {("org/a", 1), ("org/b", 1)})
    async with database.AsyncSessionLocal() as db:
        for repo in ("org/a", "org/b"):
            root = await db.get(Task, f"t-{repo[-1]}-issue")
            active = await db.get(Task, f"t-{repo[-1]}-execute")
            terminal = await db.get(Task, f"t-{repo[-1]}-review")
            assert root.state == "done" and root.finished_at is not None
            assert active.state == "working" and active.finished_at is None
            assert terminal.state == "failed" and terminal.finished_at is not None
            assert (await github_cache.get_issue(db, repo, 1)).state == "closed"
    assert task_lifecycle.broadcast_msg.await_count == 4
    assert all(
        call.kwargs["operation"] == GithubOperation.READ
        for call in tools._guild_github_token.await_args_list
    )


@pytest.mark.parametrize("failure_stage", ["fetch", "finalize"])
async def test_closed_issue_sweep_rolls_back_failed_item_and_continues(
    installed_guild, monkeypatch, failure_stage
):
    monkeypatch.setattr(tools, "_gh_api", Mock(side_effect=_github_api))
    name = "fetch_issue_state" if failure_stage == "fetch" else "finalize_closed_issue"
    module = tools if failure_stage == "fetch" else task_lifecycle
    original = getattr(module, name)

    async def fail_first(*args, **kwargs):
        repo = args[0] if failure_stage == "fetch" else args[3]
        db = kwargs["db"] if failure_stage == "fetch" else args[0]
        if repo == "org/a":
            await db.exec(text("SELECT 1 / 0"))
        return await original(*args, **kwargs)

    monkeypatch.setattr(module, name, AsyncMock(side_effect=fail_first))
    for repo in ("org/a", "org/b"):
        _insert_task(installed_guild, f"t-{repo[-1]}", repo, phase="issue")
    await runner._sweep_closed_issues("maintenance", {("org/a", 1), ("org/b", 1)})
    async with database.AsyncSessionLocal() as db:
        assert (await db.get(Task, "t-a")).state == "pending"
        assert (await db.get(Task, "t-b")).state == "done"


@pytest.mark.parametrize("failure_kind", [None, "issue", "pr"])
async def test_stale_refresh_scopes_credentials_dedupes_and_isolates_cache_failures(
    installed_guild, monkeypatch, failure_kind
):
    api = Mock(side_effect=_github_api)
    monkeypatch.setattr(tools, "_gh_api", api)
    for repo in ("org/a", "org/b"):
        for suffix in ("first", "duplicate"):
            _insert_task(
                installed_guild,
                f"t-{repo[-1]}-{suffix}",
                repo,
                state="done",
                pr_url=f"https://github.com/{repo}/pull/1/",
            )
    _insert_task(installed_guild, "t-fresh", "org/a", number=2, state="failed")
    _insert_task(installed_guild, "t-finished", "org/a", number=3, state="done")
    async with database.AsyncSessionLocal() as db:
        await github_cache.upsert_issue(db, "org/a", {"number": 2, "state": "open"})
        old = await github_cache.upsert_pr(db, "org/b", {"number": 1, "state": "open"})
        old.last_refreshed_at = datetime.now(UTC) - timedelta(hours=1)
        task = await db.get(Task, "t-finished")
        task.finished_at = datetime.now(UTC)
        await db.commit()

    if failure_kind:
        name = "fetch_issue_state" if failure_kind == "issue" else "fetch_pr_status"
        original = getattr(tools, name)

        async def fail_first(repo, number, token, *, db):
            if repo == "org/a":
                await db.exec(text("SELECT 1 / 0"))
            return await original(repo, number, token, db=db)

        monkeypatch.setattr(tools, name, AsyncMock(side_effect=fail_first))

    await runner._refresh_stale_github_links("maintenance")
    async with database.AsyncSessionLocal() as db:
        assert (await github_cache.get_issue(db, "org/b", 1)).state == "closed"
        assert (await github_cache.get_pr(db, "org/b", 1)).state == "closed"
        issue_a = await github_cache.get_issue(db, "org/a", 1)
        pr_a = await github_cache.get_pr(db, "org/a", 1)
        if failure_kind == "issue":
            assert issue_a is None
        else:
            assert issue_a.state == "closed"
        if failure_kind == "pr":
            assert pr_a is None
        else:
            assert pr_a.state == "merged"
        assert (await github_cache.get_issue(db, "org/a", 2)).state == "open"
        assert await github_cache.get_issue(db, "org/a", 3) is None
        for task_id in ("t-a-first", "t-b-first"):
            task = await db.get(Task, task_id)
            assert task.state == "done" and task.finished_at is None
    assert [call.kwargs for call in tools._guild_github_token.await_args_list] == [
        {"repo": repo, "operation": GithubOperation.READ}
        for repo in ("org/a", "org/b", "org/a", "org/b")
    ]
    assert task_lifecycle.broadcast_msg.await_count == 0


@pytest.mark.parametrize("label_setup", ["success", "missing", "denied", "failed"])
async def test_ready_discovery_uses_primary_repo_read_separately_from_label_writes(
    installed_guild, monkeypatch, label_setup
):
    original = tools._guild_github_token

    async def credentials(*args, **kwargs):
        if kwargs["operation"] == GithubOperation.AUTOMATION_WRITE:
            if label_setup == "missing":
                return None
            if label_setup == "denied":
                raise RuntimeError("write credentials unavailable")
            return "label-token", "pioneer[bot]"
        return await original(*args, **kwargs)

    lookup = AsyncMock(side_effect=credentials)
    monkeypatch.setattr(tools, "_guild_github_token", lookup)
    ensure = Mock(
        side_effect=RuntimeError("label setup denied") if label_setup == "failed" else None
    )
    monkeypatch.setattr(runner, "ensure_ps_labels", ensure)

    def search(url, token):
        assert "repo:org/b" in url and token == "app-456"
        return {
            "items": [
                {"number": number, "title": f"Issue {number}", "labels": [], "html_url": "url"}
                for number in (1, 2)
            ]
        }

    api = Mock(side_effect=search)
    monkeypatch.setattr(tools, "_gh_api", api)
    lines = await runner._fetch_devready_issues("maintenance", {("org/b", 1), ("org/a", 2)})
    assert len(lines) == 1 and "org/b#2" in lines[0]
    assert api.call_count == len(READY_LABELS)
    assert [call.kwargs for call in lookup.await_args_list] == [
        {"repo": "org/b", "operation": operation}
        for operation in (GithubOperation.READ, GithubOperation.AUTOMATION_WRITE)
    ]
    if label_setup in {"success", "failed"}:
        ensure.assert_called_once_with("org/b", "label-token", tools._gh_api_post)
    else:
        ensure.assert_not_called()


@pytest.mark.parametrize("read_result", [None, RuntimeError("denied")])
async def test_ready_read_credentials_failure_is_best_effort(
    installed_guild, monkeypatch, read_result
):
    lookup = AsyncMock(return_value=None)
    if isinstance(read_result, Exception):
        lookup.side_effect = read_result
    monkeypatch.setattr(tools, "_guild_github_token", lookup)
    api = Mock()
    monkeypatch.setattr(tools, "_gh_api", api)
    assert await runner._fetch_devready_issues("maintenance", set()) == []
    tools._guild_github_token.assert_awaited_once_with(
        "maintenance", repo="org/b", operation=GithubOperation.READ
    )
    api.assert_not_called()
