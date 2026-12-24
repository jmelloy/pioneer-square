"""Durable checkpoints, installation isolation and guarded task repairs."""

from datetime import UTC, datetime, timedelta
from unittest.mock import ANY, AsyncMock, Mock

import database
import github_reconciliation
import httpx
import pytest
from github_graphql import GraphQLError
from github_reconciliation import reconcile_watched_once, retry_time
from helpers import _sync_session, insert_task
from installation_helpers import set_bindings
from models import GithubAppPollState, GithubReconciliation, Guild, Task
from sqlalchemy import func, select
from test_github_app_webhooks import bind
from test_github_graphql import base_node


@pytest.mark.parametrize(
    "kind,merged", [("issue", False), ("pullRequest", True), ("pullRequest", False)]
)
async def test_reconciliation_repairs_and_checkpoints_once(client, monkeypatch, kind, merged):
    _, url = client
    slug = f"gql-{kind}-{merged}"
    installation = f"installation-{kind}-{merged}"
    bind(url, slug, installation)
    task_id = f"t-gql-{kind}-{merged}"
    args = (
        {"issue_repo": "org/repo", "issue_number": 7, "phase": "issue"}
        if kind == "issue"
        else {"pr_repo": "org/repo", "pr_number": 7}
    )
    insert_task(url, slug, task_id, state="awaiting-review", **args)
    node = base_node(
        state="CLOSED",
        labels=[],
        assignees=[],
        merged=merged,
        mergedAt="2026-01-02T00:00:00Z" if merged else None,
    )
    fetch = AsyncMock(return_value=node)
    token_ids = []

    def token(installation_id):
        token_ids.append(installation_id)
        return "installation-token"

    monkeypatch.setattr("github_reconciliation.get_app_installation_token", token)
    monkeypatch.setattr("github_reconciliation.fetch_observation", fetch)
    await reconcile_watched_once()
    await reconcile_watched_once()
    assert fetch.await_count == 1
    assert token_ids == [installation]
    with _sync_session(url) as db:
        task = db.get(Task, task_id)
        assert task.state == "done"
        if kind == "issue":
            assert task.issue_state == "closed"
            assert task.completion_reason is None
        else:
            assert task.completion_reason == ("pr_merged" if merged else "pr_closed_unmerged")
        assert task.finished_at is not None
        observation = db.get(GithubReconciliation, (installation, "org/repo", kind, 7))
        assert observation.snapshot["state"] == "CLOSED"


async def test_reconciliation_uses_repository_installation(client, monkeypatch):
    _, url = client
    bind(url, "gql-multiple", "42")
    with _sync_session(url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "gql-multiple"))
        set_bindings(db, guild, ["42", "99"])
        db.commit()
    insert_task(
        url, "gql-multiple", "t-gql-multiple", state="working", pr_repo="second/repo", pr_number=17
    )
    resolver = AsyncMock(return_value="99")
    monkeypatch.setattr("github_reconciliation.resolve_repo_installation", resolver)
    token_ids = []

    def token(installation_id):
        token_ids.append(installation_id)
        return "second-installation-token"

    monkeypatch.setattr("github_reconciliation.get_app_installation_token", token)
    fetch = AsyncMock(return_value=base_node(labels=[], assignees=[]))
    monkeypatch.setattr("github_reconciliation.fetch_observation", fetch)
    await reconcile_watched_once()
    resolver.assert_any_await(ANY, "second/repo", ["42", "99"])
    assert "99" in token_ids
    assert any(
        call.args[0].headers["Authorization"] == "Bearer second-installation-token"
        for call in fetch.await_args_list
    )


@pytest.mark.parametrize("lookup_failure", [False, True])
async def test_reconciliation_releases_installation_lock_before_next_resolution(
    client, monkeypatch, lookup_failure
):
    _, url = client
    targets = {"lock/first": "lock-2", "lock/second": "lock-1"}
    for index, (repo, installation_id) in enumerate(targets.items()):
        slug = f"gql-lock-{index}"
        bind(url, slug, installation_id, repo=repo)
        insert_task(url, slug, f"t-gql-lock-{index}", pr_repo=repo, pr_number=7)
    original_resolver = github_reconciliation.resolve_repo_installation
    resolved = []

    async def resolve(db, repo, installation_ids):
        if repo not in targets:
            return installation_ids[0]
        if resolved:
            async with database.AsyncSessionLocal() as other:
                available = (
                    await other.exec(
                        select(
                            func.pg_try_advisory_xact_lock(
                                func.hashtextextended(f"app-installation:{resolved[-1]}", 0)
                            )
                        )
                    )
                ).scalar_one()
                assert available, "previous resolution retained its installation lock"
                await other.rollback()
        installation_id = await original_resolver(db, repo, installation_ids)
        resolved.append(installation_id)
        if lookup_failure and len(resolved) == 1:
            raise ValueError("Repository not granted")
        return installation_id

    monkeypatch.setattr(github_reconciliation, "resolve_repo_installation", resolve)
    monkeypatch.setattr(github_reconciliation, "get_app_installation_token", lambda _: "app-token")
    monkeypatch.setattr(
        github_reconciliation,
        "fetch_observation",
        AsyncMock(return_value=base_node(labels=[], assignees=[])),
    )
    await reconcile_watched_once()
    assert set(resolved) == set(targets.values())


def test_retry_after_honors_seconds_and_date():
    now = datetime.now(UTC)
    assert retry_time(httpx.Response(429, headers={"Retry-After": "7200"})) >= now + timedelta(
        hours=2
    )
    future = now + timedelta(hours=3)
    response = httpx.Response(
        403, headers={"Retry-After": future.strftime("%a, %d %b %Y %H:%M:%S GMT")}
    )
    assert retry_time(response) >= future


async def test_rate_limit_persisted_for_entire_installation(client, monkeypatch):
    _, url = client
    bind(url, "gql-rate", "rate-installation")
    insert_task(
        url, "gql-rate", "t-gql-rate", state="working", pr_url="https://github.com/org/repo/pull/9"
    )
    monkeypatch.setattr(
        "github_reconciliation.get_app_installation_token", lambda _: "installation-token"
    )
    request = httpx.Request("POST", "https://api.github.com/graphql")
    response = httpx.Response(429, request=request, headers={"Retry-After": "7200"})
    fetch = AsyncMock(
        side_effect=httpx.HTTPStatusError("rate limit", request=request, response=response)
    )
    monkeypatch.setattr("github_reconciliation.fetch_observation", fetch)
    await reconcile_watched_once()
    await reconcile_watched_once()
    assert fetch.await_count == 1
    with _sync_session(url) as db:
        state = db.get(GithubAppPollState, "rate-installation")
        assert state.retry_at > datetime.now(UTC) + timedelta(hours=1)
        assert (
            db.get(GithubReconciliation, ("rate-installation", "org/repo", "pullRequest", 9))
            is None
        )


async def test_partial_query_never_advances_checkpoint_or_finalizes(client, monkeypatch):
    _, url = client
    bind(url, "gql-error", "error-installation")
    insert_task(url, "gql-error", "t-gql-error", state="working", pr_repo="org/repo", pr_number=8)
    monkeypatch.setattr(
        "github_reconciliation.get_app_installation_token", lambda _: "installation-token"
    )
    monkeypatch.setattr(
        "github_reconciliation.fetch_observation", AsyncMock(side_effect=GraphQLError("partial"))
    )
    await reconcile_watched_once()
    with _sync_session(url) as db:
        assert db.get(Task, "t-gql-error").state == "working"
        assert (
            db.get(GithubReconciliation, ("error-installation", "org/repo", "pullRequest", 8))
            is None
        )
