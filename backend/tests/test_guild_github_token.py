"""Unit tests for _guild_github_token's user_id-aware lookup and owner fallback."""

from __future__ import annotations

import os
import sys
import threading
from unittest.mock import ANY, AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel.ext.asyncio.session import AsyncSession

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import database as database_module
import github_credentials as credentials
from _test_config import TEST_DATABASE_URL  # noqa: E402
from foreman import tools
from foreman.tools import _guild_github_token
from github_credentials import GithubOperation
from helpers import (
    _sync_session,
    create_db,
    insert_guild,
    insert_member,
    make_auth_token,
    truncate_all,
)
from installation_helpers import set_bindings, set_repository_grants
from models import Guild
from sqlmodel import select


@pytest.fixture()
def db_session(monkeypatch):
    create_db(TEST_DATABASE_URL)
    truncate_all(TEST_DATABASE_URL)
    db_url = TEST_DATABASE_URL
    monkeypatch.setenv("DATABASE_URL", db_url)
    engine = create_async_engine(db_url, echo=False, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(database_module, "AsyncSessionLocal", session_factory)
    yield db_url


def test_every_github_tool_has_a_typed_repository_operation():
    assert set(tools._GITHUB_TOOL_OPERATIONS) == {
        name for name, tool in tools._TOOL_REGISTRY.items() if tool.context == tools._CTX_GITHUB
    }
    assert all(
        isinstance(operation, GithubOperation)
        for operation in tools._GITHUB_TOOL_OPERATIONS.values()
    )


@pytest.mark.asyncio
async def test_no_user_id_uses_owner_token(db_session):
    db_url = db_session
    make_auth_token(db_url, user_id="owner-1", username="owner-login")
    insert_guild(db_url, "g1", owner_user_id="owner-1")

    creds = await _guild_github_token("g1")

    assert creds == ("gh_tok_fake", "owner-login")


@pytest.mark.asyncio
async def test_user_id_with_own_token_prefers_it_over_owner(db_session):
    db_url = db_session
    make_auth_token(db_url, user_id="owner-1", username="owner-login")
    insert_guild(db_url, "g1", owner_user_id="owner-1")
    make_auth_token(db_url, user_id="member-1", username="member-login")
    insert_member(db_url, "g1", "member-1")

    creds = await _guild_github_token("g1", user_id="member-1")

    assert creds == ("gh_tok_fake", "member-login")


@pytest.mark.asyncio
async def test_user_id_without_token_never_falls_back_to_owner(db_session):
    db_url = db_session
    make_auth_token(db_url, user_id="owner-1", username="owner-login")
    insert_guild(db_url, "g1", owner_user_id="owner-1")
    insert_member(db_url, "g1", "member-no-token")

    with pytest.raises(credentials.GithubCredentialError, match="acting user has no GitHub token"):
        await _guild_github_token("g1", user_id="member-no-token")


@pytest.fixture
def granted_guild(db_session):
    insert_guild(db_session, "g1")
    with _sync_session(db_session) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g1"))
        set_bindings(db, guild, ["123", "456"])
        set_repository_grants(db, "123", ["owner/other"])
        set_repository_grants(db, "456", ["owner/repo"])
        db.commit()


@pytest.mark.asyncio
async def test_app_token_refresh_releases_connection_and_runs_off_event_loop(
    db_session, granted_guild, monkeypatch
):
    session = database_module.AsyncSessionLocal()
    main_thread = threading.get_ident()

    def refresh_token(installation_id):
        assert not session.in_transaction()
        assert threading.get_ident() != main_thread
        return "app-token"

    monkeypatch.setattr(tools, "get_db", AsyncMock(return_value=session))
    monkeypatch.setattr(credentials, "get_app_installation_token", refresh_token)
    monkeypatch.setattr(credentials, "get_app_slug", lambda: "pioneer")
    assert await _guild_github_token("g1", repo="owner/repo", operation=GithubOperation.READ) == (
        "app-token",
        "pioneer",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("app_result", ["app-token", None])
async def test_review_prefers_app_then_triggering_member(
    db_session, granted_guild, monkeypatch, caplog, app_result
):
    from unittest.mock import Mock

    make_auth_token(db_session, user_id="owner-1", username="owner-login")
    insert_guild(db_session, "g1", owner_user_id="owner-1")
    make_auth_token(db_session, user_id="member-1", username="member-login")
    insert_member(db_session, "g1", "member-1")
    app = Mock(return_value=app_result)
    if isinstance(app_result, Exception):
        app.side_effect = app_result
    monkeypatch.setattr(credentials, "get_app_installation_token", app)
    monkeypatch.setattr(credentials, "get_app_slug", lambda: "pioneer-square[bot]")

    creds = await _guild_github_token(
        "g1", user_id="member-1", repo="owner/repo", operation=GithubOperation.REVIEW
    )

    expected = (
        ("app-token", "pioneer-square[bot]")
        if app_result == "app-token"
        else ("gh_tok_fake", "member-login")
    )
    assert creds == expected
    app.assert_called_once()
    assert "secret must not leak" not in caplog.text


@pytest.mark.asyncio
async def test_invalid_review_url_does_not_resolve_credentials(db_session, monkeypatch):
    from types import SimpleNamespace

    insert_guild(db_session, "g1")
    lookup = AsyncMock(return_value=("app-token", "pioneer-square[bot]"))
    monkeypatch.setattr(tools, "_guild_github_token", lookup)
    tool = SimpleNamespace(name="review_pr_internal", id="review-call", input={"pr_url": "invalid"})

    result = await tools._exec_one_tool("g1", tool, user_id="member-1")

    assert "Invalid GitHub PR URL" in result["content"]
    lookup.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "list_github_issues",
        "get_github_issue",
        "search_github_issues",
        "list_github_prs",
        "get_pr_status",
    ],
)
async def test_issue_reads_prefer_app_for_human(db_session, monkeypatch, name):
    from types import SimpleNamespace

    insert_guild(db_session, "g1")
    lookup = AsyncMock(return_value=("app-token", "pioneer-square[bot]"))
    handler = AsyncMock(return_value=("issues", False))
    monkeypatch.setattr(tools, "_guild_github_token", lookup)
    monkeypatch.setitem(
        tools._TOOL_REGISTRY, name, tools.ForemanTool(name, tools._CTX_GITHUB, handler)
    )
    tool = SimpleNamespace(name=name, id="issue-call", input={"repo": "owner/repo"})

    result = await tools._exec_one_tool("g1", tool, user_id="member-1")

    assert result["content"] == "issues"
    lookup.assert_awaited_once_with(
        "g1", "member-1", repo="owner/repo", operation=GithubOperation.READ, guild_pk=ANY
    )
    assert handler.call_args.args[1].github_token == "app-token"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,operation",
    [
        ("create_github_issue", GithubOperation.WRITE),
        ("edit_github_issue", GithubOperation.WRITE),
        ("create_pr", GithubOperation.WRITE),
        ("analyze_epic", GithubOperation.WRITE),
        ("claim_github_issue", GithubOperation.CLAIM),
    ],
)
async def test_issue_writes_keep_human_credentials(db_session, monkeypatch, name, operation):
    from types import SimpleNamespace

    insert_guild(db_session, "g1")
    lookup = AsyncMock(return_value=("human-token", "member-login"))
    handler = AsyncMock(return_value=("created", False))
    monkeypatch.setattr(tools, "_guild_github_token", lookup)
    monkeypatch.setitem(
        tools._TOOL_REGISTRY, name, tools.ForemanTool(name, tools._CTX_GITHUB, handler)
    )

    await tools._exec_one_tool(
        "g1",
        SimpleNamespace(name=name, id="write-call", input={"repo": "owner/repo"}),
        user_id="member-1",
    )

    lookup.assert_awaited_once_with(
        "g1", "member-1", repo="owner/repo", operation=operation, guild_pk=ANY
    )


@pytest.mark.parametrize("batch_size", [1, 3])
@pytest.mark.parametrize("context", [tools._CTX_DB, tools._CTX_GITHUB, tools._CTX_NONE])
async def test_tool_batch_resolves_guild_once_with_separate_sessions(
    db_session, monkeypatch, batch_size, context
):
    from types import SimpleNamespace

    import auth_deps

    make_auth_token(db_session, user_id="member-1", username="member-login")
    insert_guild(db_session, "g-batch", owner_user_id="member-1")
    lookup = AsyncMock(wraps=auth_deps.get_guild_pk)
    monkeypatch.setattr(auth_deps, "get_guild_pk", lookup)
    sessions = []

    async def handler(inp, ctx):
        assert isinstance(ctx.guild_pk, int)
        sessions.append(ctx.db)
        if context == tools._CTX_GITHUB:
            assert ctx.github_username == "member-login"
        return str(inp["index"]), False

    name = "test_batch_lookup"
    monkeypatch.setitem(tools._TOOL_REGISTRY, name, tools.ForemanTool(name, context, handler))
    calls = [SimpleNamespace(name=name, id=str(i), input={"index": i}) for i in range(batch_size)]
    for _ in range(2):
        results = await tools.exec_tools("g-batch", calls, user_id="member-1")
        assert [result["content"] for result in results] == [str(i) for i in range(batch_size)]
        assert not any(result.get("is_error") for result in results)
    assert lookup.await_count == 2
    assert len({id(session) for session in sessions}) == batch_size * 2


async def test_tool_batch_rechecks_active_guild_after_slug_reuse(db_session, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from helpers import _sync_session
    from models import Guild
    from sqlmodel import select

    insert_guild(db_session, "g-batch-reused")
    seen = []

    async def handler(inp, ctx):
        seen.append(ctx.guild_pk)
        return "ok", False

    name = "test_batch_lookup"
    monkeypatch.setitem(tools._TOOL_REGISTRY, name, tools.ForemanTool(name, tools._CTX_DB, handler))
    calls = [SimpleNamespace(name=name, id=str(i), input={}) for i in range(2)]
    await tools.exec_tools("g-batch-reused", calls)
    with _sync_session(db_session) as db:
        guild = db.scalars(select(Guild).where(Guild.slug == "g-batch-reused")).one()
        old_pk = guild.id
        guild.deleted_at = datetime.now(UTC)
        db.commit()
    await tools.exec_tools("g-batch-reused", calls)
    insert_guild(db_session, "g-batch-reused")
    await tools.exec_tools("g-batch-reused", calls)
    assert seen[:4] == [old_pk, old_pk, None, None]
    assert seen[4] == seen[5] and seen[4] is not None and seen[4] != old_pk


@pytest.mark.parametrize("soft_deleted", [False, True])
async def test_missing_guild_batch_does_not_repeat_lookup_for_credentials(
    db_session, monkeypatch, soft_deleted
):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    import auth_deps
    from helpers import _sync_session
    from models import Guild
    from sqlmodel import select

    if soft_deleted:
        insert_guild(db_session, "g-batch-missing")
        with _sync_session(db_session) as db:
            db.scalars(
                select(Guild).where(Guild.slug == "g-batch-missing")
            ).one().deleted_at = datetime.now(UTC)
            db.commit()
    lookup = AsyncMock(wraps=auth_deps.get_guild_pk)
    credentials = AsyncMock(side_effect=AssertionError("Guild is not active"))
    monkeypatch.setattr(auth_deps, "get_guild_pk", lookup)
    monkeypatch.setattr(tools, "_guild_github_token", credentials)
    calls = [SimpleNamespace(name="get_github_issue", id=str(i), input={}) for i in range(2)]
    results = await tools.exec_tools("g-batch-missing", calls)
    assert all(
        result.get("is_error") and "No GitHub token" in result["content"] for result in results
    )
    assert lookup.await_count == 1
    credentials.assert_not_awaited()


async def test_tool_batch_cancellation_closes_lookup_and_tool_sessions(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import auth_deps

    entered = asyncio.Event()
    sessions = []

    async def get_db():
        session = AsyncMock()
        sessions.append(session)
        return session

    async def get_guild_pk(db, guild_id):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(tools, "get_db", get_db)
    monkeypatch.setattr(auth_deps, "get_guild_pk", get_guild_pk)
    calls = [SimpleNamespace(name="get_task_status", id=str(i), input={}) for i in range(2)]
    batch = asyncio.create_task(tools.exec_tools("cancelled-guild", calls))
    await asyncio.wait_for(entered.wait(), timeout=1)
    batch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await batch
    assert sessions
    for session in sessions:
        session.close.assert_awaited_once()
    assert not any(
        task.get_name() == "foreman.tool-guild:cancelled-guild" for task in asyncio.all_tasks()
    )


async def test_tool_batch_keeps_lookup_errors_in_individual_results(monkeypatch):
    from types import SimpleNamespace

    import auth_deps

    session = AsyncMock()
    monkeypatch.setattr(tools, "get_db", AsyncMock(return_value=session))
    monkeypatch.setattr(auth_deps, "get_guild_pk", AsyncMock(side_effect=RuntimeError("db down")))
    calls = [SimpleNamespace(name="get_task_status", id=str(i), input={}) for i in range(2)]
    results = await tools.exec_tools("guild", calls)
    assert [result["tool_use_id"] for result in results] == ["0", "1"]
    assert all(result.get("is_error") and "db down" in result["content"] for result in results)


@pytest.mark.parametrize("order", [["123", "456"], ["456", "123"]])
@pytest.mark.parametrize("name", ["list_github_issues", "review_pr_internal"])
async def test_dispatch_resolves_target_before_credential_selection(
    db_session, granted_guild, monkeypatch, order, name
):
    from types import SimpleNamespace
    from unittest.mock import Mock

    with _sync_session(db_session) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g1"))
        set_bindings(db, guild, order)
        db.commit()
    app = Mock(return_value="app-token")
    monkeypatch.setattr(credentials, "get_app_installation_token", app)
    handler = AsyncMock(return_value=("ok", False))
    monkeypatch.setitem(
        tools._TOOL_REGISTRY, name, tools.ForemanTool(name, tools._CTX_GITHUB, handler)
    )
    inp = (
        {"pr_url": "https://github.com/owner/repo/pull/7/", "repo": "owner/other"}
        if name == "review_pr_internal"
        else {"repo": "OWNER/REPO"}
    )
    result = await tools._exec_one_tool("g1", SimpleNamespace(name=name, id="target", input=inp))
    assert not result.get("is_error"), result
    assert handler.call_args.args[1].github_token == "app-token"
    app.assert_called_once_with("456")


@pytest.mark.parametrize("operation", [GithubOperation.WRITE, GithubOperation.CLAIM])
async def test_human_identity_requires_member_and_never_uses_app(
    db_session, granted_guild, monkeypatch, operation
):
    from unittest.mock import Mock

    make_auth_token(db_session, user_id="gh-user-test", username="owner-login")
    make_auth_token(db_session, user_id="member-1", username="member-login")
    insert_member(db_session, "g1", "member-1")
    make_auth_token(db_session, user_id="stranger", username="stranger-login")
    app = Mock(side_effect=AssertionError("Human operations must not mint an App token"))
    monkeypatch.setattr(credentials, "get_app_installation_token", app)
    for user_id, expected in (
        ("member-1", "member-login"),
        (None, "owner-login"),
    ):
        assert await _guild_github_token("g1", user_id, repo="owner/repo", operation=operation) == (
            "gh_tok_fake",
            expected,
        )
    with pytest.raises(credentials.GithubCredentialError, match="not a member"):
        await _guild_github_token("g1", "stranger", repo="owner/repo", operation=operation)
    app.assert_not_called()


@pytest.mark.parametrize("operation", [GithubOperation.READ, GithubOperation.REVIEW])
async def test_missing_grants_deny_without_switching_to_member(
    db_session, granted_guild, monkeypatch, operation
):
    from unittest.mock import Mock

    make_auth_token(db_session, user_id="member-1", username="member-login")
    insert_member(db_session, "g1", "member-1")
    app = Mock()
    monkeypatch.setattr(credentials, "get_app_installation_token", app)
    with pytest.raises(
        credentials.GithubCredentialError, match="Repository installation is not bound"
    ):
        await _guild_github_token("g1", "member-1", repo="ungranted/repo", operation=operation)
    app.assert_not_called()


@pytest.mark.parametrize(
    "inp",
    [
        {"pr_url": "https://evil.example/owner/repo/pull/1"},
        {"pr_url": "https://github.com/owner/repo/pull/1?repo=other"},
        {"pr_url": "https://github.com/owner/../pull/1"},
    ],
)
async def test_invalid_targets_never_resolve_credentials(db_session, monkeypatch, inp):
    from types import SimpleNamespace

    insert_guild(db_session, "g1")
    lookup = AsyncMock()
    monkeypatch.setattr(tools, "_guild_github_token", lookup)
    result = await tools._exec_one_tool(
        "g1", SimpleNamespace(name="review_pr_internal", id="invalid", input=inp)
    )
    assert result["is_error"]
    lookup.assert_not_awaited()


@pytest.mark.parametrize("app_result", ["app-token", None, RuntimeError("App unavailable")])
async def test_auto_dismiss_uses_only_app_identity_even_when_app_lookup_fails(
    db_session, granted_guild, monkeypatch, app_result
):
    from unittest.mock import Mock

    make_auth_token(db_session, user_id="gh-user-test", username="human-owner")
    monkeypatch.setenv("AUTO_DISMISS_CHANGES_REQUESTED", "true")
    monkeypatch.setenv("AUTO_DISMISS_REQUIRE_FIX_KEYWORD", "false")
    app = Mock(return_value=app_result)
    if isinstance(app_result, Exception):
        app.side_effect = app_result
    monkeypatch.setattr(credentials, "get_app_installation_token", app)
    monkeypatch.setattr(credentials, "get_app_slug", lambda: "pioneer[bot]")
    reviews = [
        {
            "id": number,
            "user": {"login": login},
            "state": "CHANGES_REQUESTED",
            "submitted_at": "2026-08-10T10:00:00Z",
        }
        for number, login in ((1, "pioneer[bot]"), (99, "human-owner"))
    ]
    monkeypatch.setattr(tools, "_gh_api", Mock(return_value=reviews))
    post = Mock()
    monkeypatch.setattr(tools, "_gh_api_post", post)
    if isinstance(app_result, Exception):
        with pytest.raises(type(app_result), match="App unavailable"):
            await tools.maybe_dismiss_stale_changes_requested_review(
                "g1", "owner/repo", 7, "2026-08-10T12:00:00Z", "sha"
            )
        app.assert_called_once_with("456")
        post.assert_not_called()
        return
    result = await tools.maybe_dismiss_stale_changes_requested_review(
        "g1", "owner/repo", 7, "2026-08-10T12:00:00Z", "sha"
    )
    app.assert_called_once_with("456")
    if app_result != "app-token":
        assert result is None
        post.assert_not_called()
        return
    assert result == "pioneer[bot]"
    assert post.call_count == 1
    assert post.call_args.args[:2] == (
        "/repos/owner/repo/pulls/7/reviews/1/dismissals",
        "app-token",
    )


@pytest.mark.parametrize("repo", [None])
async def test_review_dismissal_never_uses_humans_without_app_grant(
    db_session, granted_guild, monkeypatch, repo
):
    from unittest.mock import Mock

    make_auth_token(db_session, user_id="gh-user-test", username="human-owner")
    app = Mock()
    monkeypatch.setattr(credentials, "get_app_installation_token", app)
    assert (
        await _guild_github_token("g1", repo=repo, operation=GithubOperation.DISMISS_REVIEW) is None
    )
    app.assert_not_called()


async def test_background_pr_reads_use_each_repository_grant_without_owner_oauth(
    db_session, granted_guild, monkeypatch
):
    from unittest.mock import Mock

    from foreman import runner

    app = Mock(side_effect=lambda installation_id: f"app-{installation_id}")
    monkeypatch.setattr(credentials, "get_app_installation_token", app)
    fetch = AsyncMock(return_value={"state": "open", "merged": False})
    monkeypatch.setattr(tools, "fetch_pr_status", fetch)
    tasks = [
        {
            "id": f"t-{number}",
            "pr_repo": repo,
            "pr_number": number,
            "pr_url": f"https://github.com/{repo}/pull/{number}",
        }
        for number, repo in ((1, "owner/other"), (2, "owner/repo"))
    ]
    lines = await runner._fetch_pr_status_lines("g1", tasks)
    assert len(lines) == 2
    assert [call.args[:3] for call in fetch.await_args_list] == [
        ("owner/other", 1, "app-123"),
        ("owner/repo", 2, "app-456"),
    ]
    assert [call.args[0] for call in app.call_args_list] == ["123", "456"]


@pytest.mark.asyncio
async def test_unknown_guild_returns_none(db_session):
    creds = await _guild_github_token("no-such-guild", user_id="whoever")

    assert creds is None


@pytest.mark.parametrize("status", [401, 403, 404, 429])
async def test_denied_foreman_write_never_retries_as_owner_or_app(db_session, monkeypatch, status):
    import urllib.error
    from types import SimpleNamespace
    from unittest.mock import Mock

    make_auth_token(db_session, user_id="owner-1", username="owner-login")
    insert_guild(db_session, "g1", owner_user_id="owner-1")
    make_auth_token(db_session, user_id="member-1", username="member-login")
    insert_member(db_session, "g1", "member-1")
    app = Mock()
    monkeypatch.setattr(credentials, "get_app_installation_token", app)
    post = Mock(
        side_effect=urllib.error.HTTPError("https://api.github.com", status, "denied", {}, None)
    )
    monkeypatch.setattr(tools, "_gh_api_post", post)
    result = await tools._exec_one_tool(
        "g1",
        SimpleNamespace(
            name="create_github_issue",
            id="write",
            input={
                "repo": "owner/repo",
                "title": "Test issue",
            },
        ),
        user_id="member-1",
    )
    assert result["is_error"]
    assert str(status) in result["content"]
    post.assert_called_once_with(
        "/repos/owner/repo/issues", "gh_tok_fake", {"title": "Test issue", "body": ""}
    )
    app.assert_not_called()


@pytest.mark.parametrize("stale_cache", [False, True])
@pytest.mark.parametrize("operation", [GithubOperation.READ, GithubOperation.AUTOMATION_WRITE])
async def test_configured_app_key_failure_never_selects_human(
    db_session, granted_guild, monkeypatch, tmp_path, stale_cache, operation
):
    from datetime import UTC, datetime, timedelta

    from models import GithubAppInstallation

    make_auth_token(db_session, user_id="gh-user-test", username="owner-login")
    monkeypatch.setenv("GITHUB_APP_ID", "123")
    monkeypatch.delenv("GITHUB_APP_PRIVATE_KEY", raising=False)
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_PATH", str(tmp_path / "missing.pem"))
    if stale_cache:
        with _sync_session(db_session) as db:
            for installation in db.scalars(select(GithubAppInstallation)):
                installation.repositories_synced_at = datetime.now(UTC) - timedelta(days=1)
            db.commit()
    with pytest.raises(FileNotFoundError):
        await _guild_github_token("g1", repo="owner/repo", operation=operation)


async def test_missing_foreman_acting_token_never_attempts_write(db_session, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    make_auth_token(db_session, user_id="owner-1", username="owner-login")
    insert_guild(db_session, "g1", owner_user_id="owner-1")
    insert_member(db_session, "g1", "member-no-token")
    post = Mock()
    monkeypatch.setattr(tools, "_gh_api_post", post)
    result = await tools._exec_one_tool(
        "g1",
        SimpleNamespace(
            name="create_github_issue",
            id="write",
            input={
                "repo": "owner/repo",
                "title": "Test issue",
            },
        ),
        user_id="member-no-token",
    )
    assert result["is_error"]
    assert "acting user has no GitHub token" in result["content"]
    post.assert_not_called()
