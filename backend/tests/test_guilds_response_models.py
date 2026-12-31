"""Wire-shape and OpenAPI checks for the fixed-shape routes in routes.guilds.

Use the real handlers and response serialization without a database or app lifespan.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from models import Guild, GuildInvite, GuildMember
from routes import guilds

STAMP = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)

# Exact properties matter: invite creation includes guild_id, invite listing does not;
# singular installation updates must not gain the plural endpoint's list field.
RESPONSE_ROUTES = [
    ("post", "/guilds", "GuildCreatedOut", {"id", "created_at", "name"}),
    ("get", "/guilds", "GuildListItemOut", {"id", "created_at", "name", "agent_count"}),
    (
        "patch",
        "/guilds/{guild_id}",
        "GuildUpdatedOut",
        {"id", "name", "primary_repo", "description", "url", "version"},
    ),
    (
        "get",
        "/api/guilds/{guild_id}/members",
        "GuildMemberOut",
        {"user_id", "role", "created_at", "github_login", "display_name", "avatar_url"},
    ),
    (
        "post",
        "/api/guilds/{guild_id}/members",
        "GuildMemberChangedOut",
        {"slug", "user_id", "role"},
    ),
    (
        "patch",
        "/api/guilds/{guild_id}/members/{user_id}",
        "GuildMemberChangedOut",
        {"slug", "user_id", "role"},
    ),
    (
        "delete",
        "/api/guilds/{guild_id}/members/{user_id}",
        "GuildMemberRemovedOut",
        {"status", "user_id"},
    ),
    (
        "get",
        "/guilds/{guild_id}/webhook-secret",
        "GuildWebhookSecretOut",
        {"slug", "webhook_secret"},
    ),
    (
        "post",
        "/guilds/{guild_id}/webhook-secret",
        "GuildWebhookSecretOut",
        {"slug", "webhook_secret"},
    ),
    (
        "put",
        "/guilds/{guild_id}/github-app-installation",
        "GuildAppInstallationOut",
        {"slug", "github_app_installation_id"},
    ),
    (
        "put",
        "/guilds/{guild_id}/github-app-installations",
        "GuildAppInstallationsOut",
        {"slug", "github_app_installation_id", "github_app_installation_ids"},
    ),
    (
        "put",
        "/api/guilds/{guild_id}/browse-repos",
        "GuildBrowseReposOut",
        {"browse_repos"},
    ),
    (
        "put",
        "/api/guilds/{guild_id}/browse-projects",
        "GuildBrowseProjectsOut",
        {"browse_projects"},
    ),
    (
        "get",
        "/api/guilds/{guild_id}/settings",
        "GuildSettingsOut",
        {"pre_agents_prompt", "pre_agents_prompt_updated_at"},
    ),
    (
        "patch",
        "/api/guilds/{guild_id}/settings",
        "GuildSettingsOut",
        {"pre_agents_prompt", "pre_agents_prompt_updated_at"},
    ),
    (
        "post",
        "/api/guilds/{guild_id}/invites",
        "GuildInviteCreatedOut",
        {"id", "guild_id", "github_login", "github_id", "role", "created_at", "status"},
    ),
    (
        "get",
        "/api/guilds/{guild_id}/invites",
        "GuildInviteOut",
        {"id", "github_login", "github_id", "role", "created_at", "status"},
    ),
    (
        "delete",
        "/api/guilds/{guild_id}/invites/{invite_id}",
        "GuildInviteCancelledOut",
        {"status", "id"},
    ),
]


@pytest.fixture
def route_client(monkeypatch):
    app = FastAPI()
    app.include_router(guilds.router)
    guild = Guild(id=1, slug="typed", created_at=STAMP, name=None)
    db = MagicMock()
    db.exec = AsyncMock(return_value=MagicMock(one_or_none=lambda: guild))
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    app.dependency_overrides[guilds.get_db_dep] = lambda: db
    for route in guilds.router.routes:
        for dependency in route.dependant.dependencies:
            if dependency.call is not guilds.get_db_dep:
                app.dependency_overrides[dependency.call] = lambda: "owner"
    monkeypatch.setattr(guilds, "get_guild_pk", AsyncMock(return_value=1))
    monkeypatch.setattr(guilds, "broadcast_msg", AsyncMock())
    monkeypatch.setattr(guilds, "replace_installation_bindings", AsyncMock())
    monkeypatch.setattr(guilds, "_resolve_user_identifier", AsyncMock(return_value="42"))
    with TestClient(app) as http:
        yield http, db, guild


@pytest.mark.parametrize("method,path,model,properties", RESPONSE_ROUTES)
def test_guilds_openapi_has_concrete_response_properties(
    route_client, method, path, model, properties
):
    http, _, _ = route_client
    spec = http.get("/openapi.json").json()
    schema = spec["paths"][path][method]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    if method == "get" and path in (
        "/guilds",
        "/api/guilds/{guild_id}/members",
        "/api/guilds/{guild_id}/invites",
    ):
        assert schema["type"] == "array"
        schema = schema["items"]
    assert schema == {"$ref": f"#/components/schemas/{model}"}
    component = spec["components"]["schemas"][model]
    assert component["type"] == "object"
    assert set(component["properties"]) == properties
    assert set(component["required"]) == properties
    assert all(field for field in component["properties"].values())
    if "created_at" in properties:
        assert component["properties"]["created_at"]["type"] == "string"
        assert component["properties"]["created_at"]["format"] == "date-time"
    project_schema = spec["components"]["schemas"]["GuildBrowseProjectsOut"]
    assert project_schema["properties"]["browse_projects"]["items"] == {
        "$ref": "#/components/schemas/LinkedProject"
    }


def test_create_guild_response_preserves_timestamp_and_keys(route_client):
    http, db, _ = route_client
    db.exec.return_value = MagicMock(all=lambda: [])
    response = http.post("/guilds", json={"name": "Typed Guild"})
    assert response.status_code == 200
    body = response.json()
    created = db.add.call_args_list[0].args[0]
    assert body == {
        "id": created.slug,
        "name": "Typed Guild",
        "created_at": created.created_at.isoformat(),
    }
    assert body["created_at"].endswith("+00:00")


@pytest.mark.parametrize("empty", [False, True])
def test_list_guilds_response_preserves_nullable_name_and_count(route_client, empty):
    http, db, _ = route_client
    row = {"id": "typed", "created_at": STAMP, "name": None, "agent_count": 2}
    db.exec.return_value = MagicMock(all=lambda: [] if empty else [SimpleNamespace(_mapping=row)])
    response = http.get("/guilds")
    assert response.status_code == 200
    assert response.json() == ([] if empty else [{**row, "created_at": STAMP.isoformat()}])


def test_update_guild_response_preserves_null_fields(route_client):
    http, _, _ = route_client
    response = http.patch("/guilds/typed", json={"description": "A guild"})
    assert response.status_code == 200
    assert response.json() == {
        "id": "typed",
        "name": None,
        "primary_repo": None,
        "description": "A guild",
        "url": None,
        "version": None,
    }


@pytest.mark.parametrize("empty", [False, True])
def test_list_guild_members_preserves_outer_join_nulls(route_client, empty):
    http, db, _ = route_client
    row = {
        "user_id": "42",
        "role": "viewer",
        "created_at": STAMP,
        "github_login": None,
        "display_name": None,
        "avatar_url": None,
    }
    db.exec.return_value = MagicMock(all=lambda: [] if empty else [SimpleNamespace(_mapping=row)])
    response = http.get("/api/guilds/typed/members")
    assert response.status_code == 200
    assert response.json() == ([] if empty else [{**row, "created_at": STAMP.isoformat()}])


@pytest.mark.parametrize("method", ["post", "patch", "delete"])
def test_guild_member_mutation_response_shapes(route_client, method):
    http, db, _ = route_client
    member = GuildMember(guild_id=1, user_id="42", role="member", created_at=STAMP)
    db.exec.return_value = MagicMock(one_or_none=lambda: member)
    path = "/api/guilds/typed/members" + ("" if method == "post" else "/42")
    kwargs = {} if method == "delete" else {"json": {"user": "octocat", "role": "viewer"}}
    response = http.request(method, path, **kwargs)
    assert response.status_code == 200
    assert response.json() == (
        {"status": "removed", "user_id": "42"}
        if method == "delete"
        else {"slug": "typed", "user_id": "42", "role": "viewer"}
    )


@pytest.mark.parametrize("method,stored", [("get", "stored"), ("get", None), ("post", "stored")])
def test_webhook_secret_response_shape(route_client, monkeypatch, method, stored):
    http, _, guild = route_client
    guild.webhook_secret = stored
    monkeypatch.setattr(guilds.secrets, "token_hex", lambda _: "new-secret")
    response = http.request(method, "/guilds/typed/webhook-secret")
    assert response.status_code == 200
    assert response.json() == {
        "slug": "typed",
        "webhook_secret": "stored" if method == "get" and stored else "new-secret",
    }


@pytest.mark.parametrize("plural", [False, True])
@pytest.mark.parametrize("clear", [False, True])
def test_installation_responses_preserve_null_and_plural_omission(route_client, plural, clear):
    http, _, _ = route_client
    ids = [] if clear else ["42", "99", "42"]
    body = {"installation_ids": ids} if plural else {"installation_id": "" if clear else "42"}
    response = http.put(f"/guilds/typed/github-app-installation{'s' if plural else ''}", json=body)
    assert response.status_code == 200
    expected = {"slug": "typed", "github_app_installation_id": None if clear else "42"}
    if plural:
        expected["github_app_installation_ids"] = [] if clear else ["42", "99"]
    assert response.json() == expected


@pytest.mark.parametrize("projects", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_browse_list_responses_preserve_nested_values(route_client, projects, empty):
    http, _, _ = route_client
    project = {
        "id": "PVT_1",
        "name": "Project",
        "url": "https://github.com/orgs/a/projects/1",
        "owner": "a",
        "kind": "v2",
    }
    value = project if projects else "a/repo"
    key = "projects" if projects else "repos"
    response = http.put(
        f"/api/guilds/typed/browse-{key}", json={key: [] if empty else [value, value]}
    )
    assert response.status_code == 200
    assert response.json() == {f"browse_{key}": [] if empty else [value]}


@pytest.mark.parametrize(
    "method,body",
    [
        ("get", None),
        ("patch", {}),
        ("patch", {"pre_agents_prompt": "hello"}),
        ("patch", {"pre_agents_prompt": None}),
        ("patch", {"pre_agents_prompt": "  "}),
    ],
)
def test_guild_settings_response_preserves_null_and_isoformat(route_client, method, body):
    http, _, guild = route_client
    response = http.request(
        method, "/api/guilds/typed/settings", **({"json": body} if body is not None else {})
    )
    assert response.status_code == 200
    assert response.json() == {
        "pre_agents_prompt": guild.pre_agents_prompt,
        "pre_agents_prompt_updated_at": guild.pre_agents_prompt_updated_at.isoformat()
        if guild.pre_agents_prompt_updated_at
        else None,
    }
    if body and "pre_agents_prompt" in body:
        assert response.json()["pre_agents_prompt_updated_at"].endswith("+00:00")


def _invite():
    return GuildInvite(
        id=7,
        guild_id=1,
        github_login="octocat",
        github_id=None,
        role="viewer",
        invited_by="owner",
        created_at=STAMP,
        status="pending",
    )


def _invite_json():
    return {
        "id": 7,
        "github_login": "octocat",
        "github_id": None,
        "role": "viewer",
        "created_at": STAMP.isoformat(),
        "status": "pending",
    }


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("numeric", [False, True])
def test_create_guild_invite_response_has_slug_and_nullable_identifier(
    route_client, existing, numeric
):
    http, db, _ = route_client
    invite = _invite()
    if numeric:
        invite.github_login, invite.github_id = None, "42"
    db.exec.return_value = MagicMock(one_or_none=lambda: invite if existing else None)

    async def refresh(row):
        row.id, row.created_at = 7, STAMP

    db.refresh.side_effect = refresh
    response = http.post(
        "/api/guilds/typed/invites", json={"user": "42" if numeric else "Octocat", "role": "viewer"}
    )
    assert response.status_code == 200
    expected = {**_invite_json(), "guild_id": "typed"}
    if numeric:
        expected.update(github_login=None, github_id="42")
    assert response.json() == expected


@pytest.mark.parametrize("empty", [False, True])
def test_list_guild_invites_omits_guild_id(route_client, empty):
    http, db, _ = route_client
    db.exec.return_value = MagicMock(all=lambda: [] if empty else [_invite()])
    response = http.get("/api/guilds/typed/invites")
    assert response.status_code == 200
    assert response.json() == ([] if empty else [_invite_json()])


def test_cancel_guild_invite_response_shape(route_client):
    http, db, _ = route_client
    db.exec.return_value = MagicMock(one_or_none=_invite)
    response = http.delete("/api/guilds/typed/invites/7")
    assert response.status_code == 200
    assert response.json() == {"status": "cancelled", "id": 7}
