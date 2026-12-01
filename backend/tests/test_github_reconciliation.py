"""Durable checkpoints, installation isolation and guarded task repairs."""

from unittest.mock import AsyncMock

import pytest
from github_graphql import GraphQLError
from github_reconciliation import reconcile_watched_once
from helpers import _sync_session, insert_task
from models import GithubReconciliation, Task
from test_github_app_webhooks import bind
from test_github_graphql import base_node


@pytest.mark.parametrize("kind", ["issue", "pullRequest"])
async def test_reconciliation_repairs_and_checkpoints_once(client, monkeypatch, kind):
    _, url = client
    slug = f"gql-{kind}"
    installation = f"installation-{kind}"
    bind(url, slug, installation)
    task_id = f"t-gql-{kind}"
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
        merged=kind == "pullRequest",
        mergedAt="2026-01-02T00:00:00Z" if kind == "pullRequest" else None,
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
        observation = db.get(GithubReconciliation, (installation, "org/repo", kind, 7))
        assert observation.snapshot["state"] == "CLOSED"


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
