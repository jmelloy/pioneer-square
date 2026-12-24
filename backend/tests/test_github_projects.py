"""Linked GitHub Project issues are served from the DB cache and resynced (#1513)."""

from __future__ import annotations

import os
import sys
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

sys.path.insert(0, os.path.dirname(__file__))
import github_projects
from helpers import insert_guild, make_auth_token

V2 = {"id": "PVT_1", "name": "Roadmap", "url": "https://x/p/1", "owner": "team", "kind": "v2"}
CLASSIC = {"id": "classic-9", "name": "Old", "url": "https://x/p/9", "owner": "team", "kind": "org"}


def _issue(number: int, title: str) -> dict:
    return {
        "number": number,
        "title": title,
        "state": "open",
        "html_url": f"https://github.com/team/app/issues/{number}",
        "created_at": "2026-11-01T00:00:00Z",
        "updated_at": "2026-11-02T00:00:00Z",
        "labels": [{"name": "bug", "color": "d73a4a"}],
        "assignees": [{"login": "amy"}],
        "priority": "P1",
        "parent_issue_url": "https://github.com/team/app/issues/9",
        "depends_on": [
            {"number": 8, "repo": "team/app", "html_url": "https://github.com/team/app/issues/8"}
        ],
    }


async def test_project_issues_cached_and_resynced(client, monkeypatch):
    test_client, db_url = client
    h = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    insert_guild(db_url, "g-pi1")
    base = "/api/guilds/g-pi1/projects"
    assert (
        test_client.put(
            "/api/guilds/g-pi1/browse-projects", headers=h, json={"projects": [V2, CLASSIC]}
        ).status_code
        == 200
    )

    board = [("team/app", _issue(1, "One"), "Todo"), ("team/app", _issue(2, "Two"), "Done")]
    calls = []

    sync_project = github_projects.sync_project
    active_db = None

    async def checked_sync(db, project_id, token):
        nonlocal active_db
        active_db = db
        return await sync_project(db, project_id, token)

    async def fake_fetch(project_id, token):
        assert not active_db.in_transaction()
        calls.append(project_id)
        return list(board)

    monkeypatch.setattr(github_projects, "sync_project", checked_sync)
    monkeypatch.setattr(github_projects, "_fetch_items", fake_fetch)

    # First view fills the empty cache; the second is served from the DB.
    issues = test_client.get(f"{base}/PVT_1/issues", headers=h).json()["issues"]
    assert [(i["number"], i["status"]) for i in issues] == [(1, "Todo"), (2, "Done")]
    assert issues[0]["labels"] == [{"name": "bug", "color": "d73a4a"}]
    assert issues[0]["html_url"].endswith("/issues/1")
    assert issues[0]["assignees"] == [{"login": "amy"}]
    assert issues[0]["priority"] == "P1"
    assert issues[0]["parent_issue_url"].endswith("/issues/9")
    assert issues[0]["depends_on"][0]["number"] == 8
    test_client.get(f"{base}/PVT_1/issues", headers=h)
    assert calls == ["PVT_1"]

    # A manual sync drops items that left the board and picks up changes.
    board[:] = [("team/app", _issue(2, "Two renamed"), "In Progress")]
    issues = test_client.post(f"{base}/PVT_1/issues/sync", headers=h).json()["issues"]
    assert [(i["number"], i["title"], i["status"]) for i in issues] == [
        (2, "Two renamed", "In Progress")
    ]

    # The background sweep resyncs every linked v2 board, never classic ones.
    calls.clear()
    assert await github_projects.sync_all_projects_once() >= 1
    assert "PVT_1" in calls and "classic-9" not in calls

    assert test_client.get(f"{base}/classic-9/issues", headers=h).status_code == 400
    assert test_client.get(f"{base}/PVT_other/issues", headers=h).status_code == 404
    stranger = {
        "Authorization": f"Bearer {make_auth_token(db_url, 'project-outsider', 'outsider')}"
    }
    for request, path in (
        (test_client.get, f"{base}/PVT_1/issues"),
        (test_client.post, f"{base}/PVT_1/issues/sync"),
    ):
        assert request(path).status_code == 401
        assert request(path, headers=stranger).status_code == 403


async def test_sync_project_releases_reads_before_http(monkeypatch):
    pages = []
    async with AsyncSession(expire_on_commit=False) as db:
        await db.begin()
        monkeypatch.setattr(db, "exec", AsyncMock())

        async def fetch(self, url, headers, json):
            assert not db.in_transaction()
            pages.append(json["variables"]["after"])
            page = {"hasNextPage": len(pages) == 1, "endCursor": "next"}
            body = {"data": {"node": {"items": {"nodes": [], "pageInfo": page}}}}
            return httpx.Response(200, json=body, request=httpx.Request("POST", url))

        monkeypatch.setattr(httpx.AsyncClient, "post", fetch)
        assert await github_projects.sync_project(db, "PVT_1", "tok") == 0
        assert pages == [None, "next"]
        assert not db.in_transaction()


@pytest.mark.parametrize("cache_miss", [False, True])
async def test_project_routes_release_reads_before_credentials(monkeypatch, cache_miss):
    from routes import guilds

    async with AsyncSession(expire_on_commit=False) as db:

        async def read(statement):
            if not db.in_transaction():
                await db.begin()
            return Mock(one_or_none=Mock(return_value=Mock(browse_projects=[V2])))

        async def cached_issues(db, project_id):
            if not db.in_transaction():
                await db.begin()
            return []

        async def credentials(guild_id, user_id):
            assert not db.in_transaction()
            return ("tok", "viewer")

        async def fetch(project_id, token):
            assert not db.in_transaction()
            return []

        monkeypatch.setattr(db, "exec", read)
        monkeypatch.setattr("foreman.tools._guild_github_token", credentials)
        monkeypatch.setattr(github_projects, "list_project_issues", cached_issues)
        monkeypatch.setattr(github_projects, "_fetch_items", fetch)
        route = guilds.get_project_issues if cache_miss else guilds.sync_project_issues
        assert await route("guild", "PVT_1", "viewer", db) == {"issues": []}


async def test_fetch_items_keeps_issues_and_pages(monkeypatch):
    import httpx

    issue = {
        "number": 7,
        "title": "T",
        "state": "CLOSED",
        "url": "u",
        "repository": {"nameWithOwner": "team/app"},
        "labels": {"nodes": [{"name": "bug", "color": "f00"}]},
        "assignees": {"nodes": [{"login": "amy"}]},
        "parent": {"url": "https://github.com/team/app/issues/1"},
        "blockedBy": {
            "nodes": [
                {
                    "number": 2,
                    "url": "https://github.com/team/other/issues/2",
                    "repository": {"nameWithOwner": "team/other"},
                }
            ]
        },
    }
    pages = [
        {"hasNextPage": True, "endCursor": "c1"},
        {"hasNextPage": False, "endCursor": None},
    ]
    seen_after = []

    async def fake_post(self, url, headers, json):
        seen_after.append(json["variables"]["after"])
        nodes = [
            {"status": {"name": "Done"}, "priority": {"name": "P0"}, "content": issue},
            {"status": None, "content": {}},
        ]
        page = pages[len(seen_after) - 1]
        body = {"data": {"node": {"items": {"pageInfo": page, "nodes": nodes}}}}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    items = await github_projects._fetch_items("PVT_1", "tok")
    assert seen_after == [None, "c1"]
    assert len(items) == 2  # the draft (empty content) is skipped on each page
    repo, payload, status = items[0]
    assert (repo, payload["state"], status) == ("team/app", "closed", "Done")
    assert payload["labels"] == [{"name": "bug", "color": "f00"}]
    assert payload["assignees"] == [{"login": "amy"}]
    assert payload["priority"] == "P0"
    assert payload["parent_issue_url"] == "https://github.com/team/app/issues/1"
    assert payload["depends_on"] == [
        {"number": 2, "repo": "team/other", "html_url": "https://github.com/team/other/issues/2"}
    ]
