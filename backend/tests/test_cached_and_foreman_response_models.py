"""Response projections preserve optional keys and open nested values."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from database import get_db_dep
from fastapi import FastAPI
from fastapi.testclient import TestClient
from routes import conversations, discord_connect, foreman, github_catalog, issues

MODULES = (conversations, discord_connect, foreman, github_catalog, issues)
ROUTES = [
    ("post", "/api/discord/connect", "DiscordConnectOut"),
    ("get", "/api/issues/{owner}/{repo}", "IssuePageOut"),
    ("get", "/api/issues/{owner}/{repo}/counts", "IssueCountsOut"),
    ("get", "/api/guilds/{guild_id}/github-projects", "GithubProjectOut"),
    ("post", "/guilds/{guild_id}/foreman/clear-context", "ForemanClearOut"),
    ("get", "/guilds/{guild_id}/foreman/env-vars", "ForemanEnvOut"),
    (
        "post",
        "/api/guilds/{guild_id}/conversations/{conversation_id}/clear-history",
        "ConversationClearOut",
    ),
]


@pytest.fixture
def response_api():
    app = FastAPI()
    db = SimpleNamespace(exec=AsyncMock(), commit=AsyncMock())

    async def principal():
        return "user:test-user"

    async def session():
        return db

    for module in MODULES:
        app.include_router(module.router)
        for route in module.router.routes:
            for dependency in route.dependant.dependencies:
                app.dependency_overrides[dependency.call] = principal
    app.dependency_overrides[get_db_dep] = session
    with TestClient(app) as client:
        yield client, db


@pytest.mark.parametrize(("method", "path", "model"), ROUTES)
def test_named_success_schema(response_api, method, path, model):
    client, _ = response_api
    schema = client.app.openapi()
    result = schema["paths"][path][method]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    if result.get("type") == "array":
        result = result["items"]
    assert result == {"$ref": f"#/components/schemas/{model}"}
    assert schema["components"]["schemas"][model]["properties"]


@pytest.mark.parametrize("kind", ["issues", "pulls"])
def test_cached_page_preserves_absent_defaults_and_nested_maps(response_api, monkeypatch, kind):
    client, db = response_api
    now = datetime(2026, 1, 2, tzinfo=UTC)
    values = dict(
        id=3,
        number=7,
        title="Title",
        state="merged" if kind == "pulls" else "open",
        created_at=now,
        updated_at=now,
        raw_id=None,
        raw_labels=[{"name": "bug", "color": "ffffff", "extra": "discarded"}],
        raw_url=None,
        raw_html_url=None,
        raw_sub_issues_summary={"custom": [None, 1]},
        raw_parent_issue_url=None,
        raw_assignees=[{"login": "human", "extra": True}],
        raw_priority=None,
        raw_depends_on=[{"unknown": {"key": None}}],
        draft=False,
        merged_at=None,
    )
    db.exec.return_value = SimpleNamespace(all=lambda: [SimpleNamespace(_mapping=values)])
    monkeypatch.setattr(issues, "_require_repo", AsyncMock())
    response = client.get(f"/api/issues/owner/repo?guild_id=g&kind={kind}")
    assert response.status_code == 200
    expected = {
        "id": -(6 + int(kind == "pulls")),
        "number": 7,
        "title": "Title",
        "state": "closed" if kind == "pulls" else "open",
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "labels": [{"name": "bug", "color": "ffffff"}],
        "sub_issues_summary": {"custom": [None, 1]},
        "assignees": [{"login": "human", "extra": True}],
        "depends_on": [{"unknown": {"key": None}}],
    }
    if kind == "pulls":
        expected.update(draft=False, pull_request={"merged_at": None})
    assert response.json() == {"issues": [expected], "has_more": False, "limit": 50, "offset": 0}


def test_issue_counts_serialize_zero_and_nonzero_caches(response_api, monkeypatch):
    client, _ = response_api
    monkeypatch.setattr(issues, "_require_repo", AsyncMock())
    monkeypatch.setattr(issues, "_issue_count", AsyncMock(side_effect=[(0, 0, 0), (5, 2, 3)]))
    response = client.get("/api/issues/owner/repo/counts?guild_id=g")
    assert response.status_code == 200
    assert response.json() == {
        "open": 2,
        "closed": 3,
        "all": 5,
        "issues": {"open": 0, "closed": 0, "all": 0},
        "pulls": {"open": 2, "closed": 3, "all": 5},
    }


@pytest.mark.parametrize("removed", [0, 4])
def test_clear_receipts(response_api, monkeypatch, removed):
    client, db = response_api
    db.exec.return_value = SimpleNamespace(one_or_none=lambda: "g")
    monkeypatch.setattr(foreman, "clear_foreman_history", AsyncMock(return_value=removed))

    def discard_background(coro, **kwargs):
        coro.close()

    monkeypatch.setattr(foreman, "spawn", discard_background)
    response = client.post("/guilds/g/foreman/clear-context")
    assert response.status_code == 200
    assert response.json() == {"status": "cleared", "removed": removed}
    monkeypatch.setattr(conversations, "_get_conversation_in_guild", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(conversations, "_require_owner_or_shared", Mock())
    monkeypatch.setattr(
        conversations, "clear_conversation_history", AsyncMock(return_value=removed)
    )
    response = client.post("/api/guilds/g/conversations/3/clear-history")
    assert response.status_code == 200
    assert response.json() == {"removed": removed}


@pytest.mark.parametrize("empty", [False, True])
def test_env_projection_preserves_values_and_open_tool_keys(response_api, monkeypatch, empty):
    client, db = response_api
    db.exec.return_value = SimpleNamespace(one_or_none=lambda: SimpleNamespace(id=1))
    env = {} if empty else {"KEY": "test-secret", "EMPTY": ""}
    tools = {} if empty else {"future-tool": {"KEY": "other-test-secret"}, "pi": {}}
    monkeypatch.setattr(
        "spawn_config.resolve_spawn",
        AsyncMock(
            return_value=SimpleNamespace(
                env_vars=env,
                tool_env_vars=tools,
            )
        ),
    )
    response = client.get("/guilds/g/foreman/env-vars")
    assert response.status_code == 200
    assert response.json() == {
        "env_vars": [{"key": k, "value": v} for k, v in env.items()],
        "tool_env_vars": {
            tool: [{"key": k, "value": v} for k, v in kv.items()] for tool, kv in tools.items()
        },
    }


def test_discord_connect_receipt(response_api):
    client, db = response_api
    db.add = Mock()
    db.exec.return_value = SimpleNamespace(
        one_or_none=lambda: SimpleNamespace(
            used_at=None,
            expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            discord_user_id="123",
            discord_username="human",
        )
    )
    response = client.post("/api/discord/connect", json={"token": "test-token"})
    assert response.status_code == 200
    assert response.json() == {
        "status": "linked",
        "discord_user_id": "123",
        "discord_username": "human",
    }


def test_project_projection_preserves_classic_and_v2_shapes(response_api, monkeypatch):
    client, _ = response_api
    monkeypatch.setattr(
        github_catalog,
        "_guild",
        AsyncMock(
            return_value=SimpleNamespace(
                primary_repo=None,
                browse_repos=[],
            )
        ),
    )
    monkeypatch.setattr(github_catalog, "_get_github_token", AsyncMock(return_value="test-token"))
    monkeypatch.setattr(
        github_catalog,
        "_pages",
        AsyncMock(
            return_value=[
                {
                    "id": 2,
                    "name": "Classic",
                    "html_url": "https://example.test/classic",
                    "state": "open",
                }
            ]
        ),
    )

    def github(request):
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "human"})
        return httpx.Response(
            200,
            json={
                "data": {
                    "user": {
                        "projectsV2": {
                            "nodes": [
                                {
                                    "id": "P_1",
                                    "title": "Modern",
                                    "url": "https://example.test/project",
                                    "closed": False,
                                }
                            ]
                        }
                    }
                }
            },
        )

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        github_catalog.httpx,
        "AsyncClient",
        lambda **kw: client_class(
            transport=httpx.MockTransport(github),
            **kw,
        ),
    )
    response = client.get("/api/guilds/g/github-projects")
    assert response.status_code == 200
    assert response.json() == [
        {
            "id": "classic-2",
            "name": "Classic",
            "url": "https://example.test/classic",
            "owner": "human",
            "kind": "user",
        },
        {
            "id": "P_1",
            "name": "Modern",
            "url": "https://example.test/project",
            "owner": "human",
            "kind": "v2",
        },
    ]
