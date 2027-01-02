"""Repository reconciliation repairs missed webhooks without task links."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import database
import github_sync
import httpx
import pytest
from db import github_cache
from db.github_installations import replace_installation_bindings
from models import GithubRepositorySync, Guild, Task
from sqlalchemy import delete
from sqlmodel import select, update


def payload(number, state="open", **extra):
    return {
        "number": number,
        "title": f"Item {number}",
        "state": state,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-02-01T00:00:00Z",
        **extra,
    }


async def test_reconcile_repairs_counts_and_discovers_unlinked_items(client, monkeypatch):
    from models import GithubIssue, GithubPullRequest
    from routes.issues import _issue_count

    repo = "sync/repair"
    async with database.AsyncSessionLocal() as db:
        await github_cache.upsert_pr(db, repo, payload(1))
        await github_cache.upsert_issue(db, repo, payload(3, "closed"))

        calls = []

        async def get(self, url, params):
            calls.append((url, params))
            if url.endswith("/issues"):
                items = [payload(3), payload(1, pull_request={})]
            elif params["page"] == 1:
                items = [payload(1, "closed", merged_at="2026-02-01T00:00:00Z")]
            else:
                items = [payload(2)]
            headers = {}
            if url.endswith("/pulls") and params["page"] == 1:
                headers["Link"] = f'<{url}?page=2>; rel="next"'
            return httpx.Response(
                200, json=items, headers=headers, request=httpx.Request("GET", url)
            )

        monkeypatch.setattr(httpx.AsyncClient, "get", get)
        async with httpx.AsyncClient() as http:
            await github_sync.sync_repo(db, http, repo)

        assert await _issue_count(db, repo, GithubPullRequest) == (2, 1, 1)
        assert await _issue_count(db, repo, GithubIssue) == (1, 1, 0)
        assert (await github_cache.get_pr(db, repo, 1)).state == "merged"
        assert all(params["state"] == "all" for _, params in calls)


@pytest.mark.parametrize("fail_page", [None, 2])
async def test_sync_prunes_deleted_issues_only_after_complete_scan(client, monkeypatch, fail_page):
    from github_projects import list_project_issues
    from models import GithubIssue, GithubProjectItem
    from routes.issues import _issue_count, list_issues

    repo = f"sync/deleted-{fail_page}"
    since = datetime(2026, 3, 1, tzinfo=UTC)
    async with database.AsyncSessionLocal() as db:
        for number in (1, 2, 3):
            await github_cache.upsert_issue(
                db, repo, payload(number, "closed" if number == 3 else "open")
            )
            db.add(GithubProjectItem(project_id=repo, repo=repo, number=number))
        await db.commit()
        await github_cache.upsert_issue(db, "sync/other", payload(1))
        calls = []

        async def get(self, url, params):
            if url.endswith("/issues/1"):
                return httpx.Response(410, request=httpx.Request("GET", url))
            calls.append((url.rsplit("/", 1)[-1], params["page"]))
            if url.endswith("/pulls"):
                items, headers = [], {}
            elif params["page"] == 1:
                # A concurrent webhook must not be pruned by this older snapshot.
                await github_cache.upsert_issue(db, repo, payload(4))
                items = [payload(2, updated_at=since.isoformat())]
                headers = {"Link": f'<{url}?page=2>; rel="next"'}
            elif fail_page:
                return httpx.Response(503, request=httpx.Request("GET", url))
            else:
                # Older active issues must survive even outside the update window.
                items, headers = [payload(3, "closed")], {}
            return httpx.Response(
                200, json=items, headers=headers, request=httpx.Request("GET", url)
            )

        monkeypatch.setattr(httpx.AsyncClient, "get", get)
        async with httpx.AsyncClient() as http:
            if fail_page:
                with pytest.raises(httpx.HTTPStatusError):
                    await github_sync.sync_repo(db, http, repo, since=since)
            else:
                await github_sync.sync_repo(db, http, repo, since=since)
        expected = {1, 2, 3, 4} if fail_page else {2, 3, 4}
        assert {i.number for i in await github_cache.list_issues(db, repo)} == expected
        assert {i["number"] for i in await list_project_issues(db, repo)} == expected - {4}
        assert await _issue_count(db, repo, GithubIssue) == (len(expected), len(expected) - 1, 1)
        monkeypatch.setattr("routes.issues._require_repo", AsyncMock())
        page = await list_issues(
            "sync",
            f"deleted-{fail_page}",
            "guild",
            state="all",
            kind="issues",
            github_user_id="user",
            db=db,
            limit=100,
            offset=0,
            include="",
        )
        assert {i["number"] for i in page["issues"]} == expected
        assert await github_cache.get_issue(db, "sync/other", 1) is not None
        assert ("issues", 2) in calls


async def test_sync_prunes_last_deleted_issue_from_empty_repository(client, monkeypatch):
    repo = "sync/empty"
    async with database.AsyncSessionLocal() as db:
        await github_cache.upsert_issue(db, repo, payload(1))

        async def get(self, url, params):
            if url.endswith("/issues/1"):
                return httpx.Response(404, request=httpx.Request("GET", url))
            return httpx.Response(200, json=[], request=httpx.Request("GET", url))

        monkeypatch.setattr(httpx.AsyncClient, "get", get)
        async with httpx.AsyncClient() as http:
            await github_sync.sync_repo(db, http, repo)
        assert await github_cache.list_issues(db, repo) == []


@pytest.mark.parametrize("lookup_status", [200, 403, 500])
async def test_sync_preserves_live_issue_skipped_by_mutable_pagination(
    client, monkeypatch, lookup_status
):
    repo = f"sync/page-shift-{lookup_status}"
    async with database.AsyncSessionLocal() as db:
        for number in (1, 2, 3):
            await github_cache.upsert_issue(db, repo, payload(number))

        async def get(self, url, params):
            if url.endswith("/issues/1"):
                return httpx.Response(410, request=httpx.Request("GET", url))
            if url.endswith("/issues/3"):
                return httpx.Response(
                    lookup_status, json=payload(3), request=httpx.Request("GET", url)
                )
            if url.endswith("/issues") and params["page"] == 1:
                # Issue 1 disappears after page 1; live issue 3 shifts onto that page.
                return httpx.Response(
                    200,
                    json=[payload(2)],
                    request=httpx.Request("GET", url),
                    headers={"Link": f'<{url}?page=2>; rel="next"'},
                )
            return httpx.Response(200, json=[], request=httpx.Request("GET", url))

        monkeypatch.setattr(httpx.AsyncClient, "get", get)
        async with httpx.AsyncClient() as http:
            if lookup_status == 200:
                await github_sync.sync_repo(db, http, repo)
            else:
                with pytest.raises(httpx.HTTPStatusError):
                    await github_sync.sync_repo(db, http, repo)
        assert await github_cache.get_issue(db, repo, 3) is not None
        assert await github_cache.get_issue(db, repo, 2) is not None
        if lookup_status == 200:
            assert await github_cache.get_issue(db, repo, 1) is None


async def test_sync_filters_large_seen_set_without_expanding_sql_parameters(client, monkeypatch):
    repo = "sync/large-seen-set"
    seen_count = 33_000  # Above asyncpg's 32,767 SQL argument limit.
    since = datetime(2026, 3, 1, tzinfo=UTC)
    async with database.AsyncSessionLocal() as db:
        await github_cache.upsert_issue(db, repo, payload(1))
        await github_cache.upsert_issue(db, repo, payload(seen_count + 1))
        lookups = []

        async def get(self, url, params):
            headers = {}
            if url.endswith("/issues"):
                start = (params["page"] - 1) * 100 + 1
                items = [
                    payload(number, **({"pull_request": {}} if number != 1 else {}))
                    for number in range(start, min(start + 100, seen_count + 1))
                ]
                if start + 100 <= seen_count:
                    headers["Link"] = f'<{url}?page={params["page"] + 1}>; rel="next"'
            elif url.endswith("/pulls"):
                items = []
            else:
                lookups.append(url)
                assert url.endswith(f"/issues/{seen_count + 1}")
                return httpx.Response(410, request=httpx.Request("GET", url))
            return httpx.Response(
                200, json=items, headers=headers, request=httpx.Request("GET", url)
            )

        monkeypatch.setattr(httpx.AsyncClient, "get", get)
        async with httpx.AsyncClient() as http:
            await github_sync.sync_repo(db, http, repo, since=since)
        assert [issue.number for issue in await github_cache.list_issues(db, repo)] == [1]
        assert len(lookups) == 1


async def test_transferred_candidate_does_not_block_deletions_prs_or_checkpoint(
    client, monkeypatch
):
    repo = "transfer/source"
    previous = datetime.now(UTC) - timedelta(hours=7)
    async with database.AsyncSessionLocal() as db:
        db.add(Guild(slug="sync-transfer", name="Transfer", created_at=previous, primary_repo=repo))
        db.add(GithubRepositorySync(repo=repo, last_synced_at=previous))
        await db.commit()
        for number in (1, 2, 3):
            await github_cache.upsert_issue(db, repo, payload(number))
        await github_cache.upsert_pr(db, repo, payload(4))

    async def token(slug):
        return ("token", "user") if slug == "sync-transfer" else None

    monkeypatch.setattr(github_sync, "_guild_github_token", token)
    calls = []
    destination = "https://api.github.com/repos/transfer/destination/issues/99"

    async def get(self, url, params):
        calls.append(url)
        assert url != destination
        headers = {}
        status = 200
        if url.endswith("/issues"):
            items = [payload(3)]
        elif url.endswith("/issues/1"):
            status, items, headers = 301, {}, {"Location": destination}
        elif url.endswith("/issues/2"):
            status, items = 410, {}
        elif url.endswith("/pulls"):
            items = [
                payload(
                    4,
                    "closed",
                    merged_at="2026-02-01T00:00:00Z",
                    updated_at=datetime.now(UTC).isoformat(),
                )
            ]
        else:
            pytest.fail(f"Unexpected GitHub request: {url}")
        return httpx.Response(
            status, json=items, headers=headers, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    await github_sync.sync_all_repos_once()
    async with database.AsyncSessionLocal() as db:
        assert [issue.number for issue in await github_cache.list_issues(db, repo)] == [3]
        assert (await github_cache.get_pr(db, repo, 4)).state == "merged"
        checkpoint = (
            await db.exec(
                select(GithubRepositorySync.last_synced_at).where(GithubRepositorySync.repo == repo)
            )
        ).one()
        assert checkpoint > previous
        await db.exec(delete(GithubRepositorySync).where(GithubRepositorySync.repo == repo))
        await db.commit()
    prefix = f"{github_sync.GH_API}/repos/{repo}"
    assert calls[0] == f"{prefix}/issues"
    assert set(calls[1:-1]) == {f"{prefix}/issues/1", f"{prefix}/issues/2"}
    assert calls[-1] == f"{prefix}/pulls"


async def test_incremental_sync_stops_after_overlap(monkeypatch):
    since = datetime(2026, 2, 2, tzinfo=UTC)
    upsert_issue = AsyncMock()
    upsert_pr = AsyncMock()
    monkeypatch.setattr(github_cache, "upsert_issue", upsert_issue)
    monkeypatch.setattr(github_cache, "upsert_pr", upsert_pr)
    calls = []

    async def get(self, url, params):
        calls.append(params)
        items = (
            []
            if params["page"] == 2
            else [
                payload(1, updated_at=(since + timedelta(seconds=1)).isoformat()),
                payload(2, updated_at=(since - timedelta(seconds=30)).isoformat()),
                payload(3),
            ]
        )
        return httpx.Response(
            200,
            json=items,
            headers={"Link": f'<{url}?page=2>; rel="next"'},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    db = AsyncMock()
    db.exec.return_value = Mock(all=lambda: [])
    async with httpx.AsyncClient() as http:
        await github_sync.sync_repo(db, http, "sync/incremental", since=since)
    assert len(calls) == 3
    assert upsert_issue.await_count == upsert_pr.await_count == 2


async def test_sweep_covers_primary_browse_and_finished_task_repos(client, monkeypatch):
    async with database.AsyncSessionLocal() as db:
        guild = Guild(
            slug="sync-scope",
            name="Sync",
            created_at=datetime.now(UTC),
            primary_repo="sync/primary",
            browse_repos=["sync/browse"],
        )
        db.add(guild)
        await db.commit()
        await db.refresh(guild)
        db.add(
            Task(
                id="t-sync-finished",
                guild_id=guild.id,
                name="Finished",
                description="Finished task",
                created_at=datetime.now(UTC),
                state="done",
                finished_at=datetime.now(UTC),
                issue_repo="sync/task",
                issue_number=1,
                pr_repo="sync/pr",
                pr_number=2,
                pr_url="https://github.com/sync/legacy-pr/pull/2",
            )
        )
        await db.commit()

    async def token(slug):
        return ("token", "user") if slug == "sync-scope" else None

    monkeypatch.setattr(github_sync, "_guild_github_token", token)
    sync = AsyncMock()
    monkeypatch.setattr(github_sync, "sync_repo", sync)
    # A NULL checkpoint is due immediately, just like a missing row.
    async with database.AsyncSessionLocal() as db:
        db.add(GithubRepositorySync(repo="sync/primary"))
        await db.commit()

    await github_sync.sync_all_repos_once()
    async with database.AsyncSessionLocal() as db:
        checkpoints = dict(
            (
                await db.exec(
                    select(GithubRepositorySync.repo, GithubRepositorySync.last_synced_at)
                )
            ).all()
        )
    assert set(checkpoints) == {
        "sync/primary",
        "sync/browse",
        "sync/task",
        "sync/pr",
        "sync/legacy-pr",
    }
    assert sync.await_count == 5
    assert all(call.kwargs["since"] is None for call in sync.await_args_list)
    assert all(value is not None for value in checkpoints.values())

    # A new invocation/session (as after a restart) reads the persisted checkpoint and skips.
    sync.reset_mock()
    await github_sync.sync_all_repos_once()
    sync.assert_not_awaited()

    previous = datetime.now(UTC) - timedelta(hours=7)
    async with database.AsyncSessionLocal() as db:
        await db.exec(update(GithubRepositorySync).values(last_synced_at=previous))
        await db.commit()

    sync.side_effect = httpx.HTTPError("GitHub unavailable")
    await github_sync.sync_all_repos_once()
    assert sync.await_count == 5  # one failed repo does not prevent attempts on the others
    async with database.AsyncSessionLocal() as db:
        assert set((await db.exec(select(GithubRepositorySync.last_synced_at))).all()) == {previous}

    sync.reset_mock(side_effect=True)
    await github_sync.sync_all_repos_once()
    assert sync.await_count == 5
    assert all(call.kwargs["since"] == previous for call in sync.await_args_list)
    async with database.AsyncSessionLocal() as db:
        assert all(
            value > previous
            for value in (await db.exec(select(GithubRepositorySync.last_synced_at))).all()
        )


async def test_sweeper_repeats_and_cancels(monkeypatch):
    sync = AsyncMock()
    sleeps = []

    async def sleep(seconds):
        assert sync.await_count == len(sleeps) + 1  # first pass precedes the first sleep
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(github_sync.asyncio, "sleep", sleep)
    monkeypatch.setattr(github_sync, "sync_all_repos_once", sync)
    with pytest.raises(asyncio.CancelledError):
        await github_sync.repository_sync_sweeper()
    assert github_sync.SYNC_INTERVAL_SECONDS == 21600
    assert sleeps == [60, 60, 60]
    assert sync.await_count == 3


async def test_sync_resolves_each_repositories_bound_installation(client, monkeypatch):
    async with database.AsyncSessionLocal() as db:
        guild = Guild(
            slug="sync-multi-installation",
            name="Multiple installations",
            created_at=datetime.now(UTC),
            primary_repo="sync-multi/one",
            browse_repos=["sync-multi/two"],
        )
        db.add(guild)
        await db.flush()
        await replace_installation_bindings(db, guild.id, ["42", "99"])
        await db.commit()

    async def installation(db, repo, ids):
        return "42" if repo == "sync-multi/one" else "99"

    monkeypatch.setattr(github_sync, "resolve_repo_installation", installation)
    monkeypatch.setattr(github_sync, "get_app_installation_token", lambda i: f"app-{i}")
    monkeypatch.setattr(github_sync, "_guild_github_token", AsyncMock(return_value=None))
    seen = {}

    async def sync(db, http, repo, **kwargs):
        seen[repo] = http.headers["Authorization"]

    monkeypatch.setattr(github_sync, "sync_repo", sync)
    await github_sync.sync_all_repos_once()
    # Other tests leave guilds in the shared database; only assert on this test's repos.
    mine = {repo: auth for repo, auth in seen.items() if repo.startswith("sync-multi/")}
    assert mine == {"sync-multi/one": "Bearer app-42", "sync-multi/two": "Bearer app-99"}


async def test_sync_propagates_http_failure(monkeypatch):
    async def get(self, url, params):
        return httpx.Response(403, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    async with httpx.AsyncClient() as http:
        with pytest.raises(httpx.HTTPStatusError):
            await github_sync.sync_repo(None, http, "sync/denied")
