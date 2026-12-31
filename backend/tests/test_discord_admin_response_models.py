"""Serialization and OpenAPI checks for all seven Discord admin operations."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from discord import gateway
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from models import DiscordAccountLink, DiscordChannelGuild
from routes import discord_admin
from utils import row_to_dict

STAMP = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
PREFIX = "/api/guilds/{guild_id}/discord"
RESPONSE_ROUTES = [
    (
        "get",
        "/status",
        "DiscordStatusOut",
        {
            "bot_configured",
            "bot_token_set",
            "channel_id_set",
            "slash_commands_configured",
            "application_id_set",
            "public_key_set",
            "stream_tasks_enabled",
            "pioneer_guild_slug",
            "allowed_role_ids",
            "operator_role_name",
            "gateway",
        },
    ),
    (
        "get",
        "/accounts",
        "DiscordAccountOut",
        {
            "user_id",
            "github_login",
            "display_name",
            "avatar_url",
            "discord_user_id",
            "discord_username",
            "linked_at",
        },
    ),
    (
        "delete",
        "/accounts/{discord_user_id}",
        "DiscordAccountUnlinkedOut",
        {"status", "discord_user_id"},
    ),
    (
        "get",
        "/channels",
        "DiscordChannelOut",
        {column.name for column in DiscordChannelGuild.__table__.columns},
    ),
    (
        "post",
        "/channels",
        "DiscordChannelOut",
        {column.name for column in DiscordChannelGuild.__table__.columns},
    ),
    ("delete", "/channels/{binding_id}", "DiscordChannelRemovedOut", {"status", "id"}),
    (
        "get",
        "/bots",
        "DiscordBotOut",
        {
            "user_id",
            "display_name",
            "discord_channel_id",
            "bot_metadata",
            "parent_user_id",
            "created_at",
            "role",
        },
    ),
]


@pytest.fixture
def route_client(monkeypatch):
    app = FastAPI()
    app.include_router(discord_admin.router)
    db = MagicMock()
    db.exec = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.delete = AsyncMock()
    app.dependency_overrides[discord_admin.get_db_dep] = lambda: db
    for route in discord_admin.router.routes:
        for dependency in route.dependant.dependencies:
            if dependency.call is not discord_admin.get_db_dep:
                app.dependency_overrides[dependency.call] = lambda: "owner"
    monkeypatch.setattr(discord_admin, "get_guild_pk", AsyncMock(return_value=1))
    for name in (
        "DISCORD_BOT_TOKEN",
        "DISCORD_CHANNEL_ID",
        "DISCORD_APPLICATION_ID",
        "DISCORD_PUBLIC_KEY",
        "DISCORD_STREAM_TASKS",
        "DISCORD_PIONEER_GUILD_SLUG",
        "DISCORD_ALLOWED_ROLE_IDS",
        "DISCORD_OPERATOR_ROLE_NAME",
        "DISCORD_GATEWAY_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(gateway, "_gateway_task", None)
    with TestClient(app) as http:
        yield http, db


@pytest.mark.parametrize("method,path,model,properties", RESPONSE_ROUTES)
def test_discord_admin_openapi_has_concrete_response_properties(
    route_client, method, path, model, properties
):
    http, _ = route_client
    spec = http.get("/openapi.json").json()
    schema = spec["paths"][PREFIX + path][method]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    if method == "get" and path in ("/accounts", "/channels", "/bots"):
        assert schema["type"] == "array"
        schema = schema["items"]
    assert schema == {"$ref": f"#/components/schemas/{model}"}
    component = spec["components"]["schemas"][model]
    assert component["type"] == "object"
    assert set(component["properties"]) == properties
    assert set(component["required"]) == properties
    assert all(field for field in component["properties"].values())
    for field in ("created_at", "linked_at"):
        if field in properties:
            assert component["properties"][field]["type"] == "string"
            assert component["properties"][field]["format"] == "date-time"


def test_discord_admin_openapi_preserves_nested_types_and_required_nulls(route_client):
    http, _ = route_client
    schemas = http.get("/openapi.json").json()["components"]["schemas"]
    status = schemas["DiscordStatusOut"]["properties"]
    assert status["gateway"] == {"$ref": "#/components/schemas/DiscordGatewayStatusOut"}
    gateway_schema = schemas["DiscordGatewayStatusOut"]
    assert set(gateway_schema["properties"]) == {"enabled", "running"}
    assert set(gateway_schema["required"]) == {"enabled", "running"}
    assert all(field["type"] == "boolean" for field in gateway_schema["properties"].values())
    assert status["allowed_role_ids"]["items"] == {"type": "string"}
    for model, fields in (
        ("DiscordStatusOut", ("pioneer_guild_slug",)),
        ("DiscordAccountOut", ("github_login", "display_name", "avatar_url")),
        ("DiscordChannelOut", ("deleted_at",)),
        (
            "DiscordBotOut",
            ("display_name", "discord_channel_id", "bot_metadata", "parent_user_id"),
        ),
    ):
        for field in fields:
            assert {"type": "null"} in schemas[model]["properties"][field]["anyOf"]
    assert schemas["DiscordBotOut"]["properties"]["bot_metadata"]["anyOf"] == [
        {"type": "object", "additionalProperties": True},
        {"type": "null"},
    ]
    assert schemas["DiscordChannelOut"]["properties"]["deleted_at"]["anyOf"] == [
        {"type": "string", "format": "date-time"},
        {"type": "null"},
    ]
    assert schemas["DiscordAccountUnlinkedOut"]["properties"]["status"]["const"] == "unlinked"
    assert schemas["DiscordChannelRemovedOut"]["properties"]["status"]["const"] == "removed"


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("task_state", ["absent", "running", "finished"])
def test_discord_status_preserves_env_and_live_gateway_shape(
    route_client, monkeypatch, configured, task_state
):
    http, _ = route_client
    if configured:
        for name, value in {
            "DISCORD_BOT_TOKEN": "secret-token",
            "DISCORD_CHANNEL_ID": "channel-1",
            "DISCORD_APPLICATION_ID": "application-1",
            "DISCORD_PUBLIC_KEY": "public-key",
            "DISCORD_STREAM_TASKS": " YES ",
            "DISCORD_PIONEER_GUILD_SLUG": "typed",
            "DISCORD_ALLOWED_ROLE_IDS": "role-1, , role-2 ,",
            "DISCORD_OPERATOR_ROLE_NAME": "Operators",
            "DISCORD_GATEWAY_ENABLED": "true",
        }.items():
            monkeypatch.setenv(name, value)
    if task_state != "absent":
        monkeypatch.setattr(
            gateway, "_gateway_task", MagicMock(done=lambda: task_state == "finished")
        )
    response = http.get("/api/guilds/typed/discord/status")
    assert response.status_code == 200
    assert response.json() == {
        "bot_configured": configured,
        "bot_token_set": configured,
        "channel_id_set": configured,
        "slash_commands_configured": configured,
        "application_id_set": configured,
        "public_key_set": configured,
        "stream_tasks_enabled": configured,
        "pioneer_guild_slug": "typed" if configured else None,
        "allowed_role_ids": ["role-1", "role-2"] if configured else [],
        "operator_role_name": "Operators" if configured else "Pioneer Square Operator",
        "gateway": {"enabled": configured, "running": task_state == "running"},
    }


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("populated", [False, True])
def test_discord_accounts_preserve_keys_nulls_and_timestamp(route_client, empty, populated):
    http, db = route_client
    row = {
        "user_id": "42",
        "github_login": "octocat" if populated else None,
        "display_name": "Octocat" if populated else None,
        "avatar_url": "https://example.com/avatar" if populated else None,
        "discord_user_id": "123456789012345678",
        "discord_username": "discord-user",
        "linked_at": STAMP,
    }
    db.exec.return_value = MagicMock(all=lambda: [] if empty else [SimpleNamespace(_mapping=row)])
    response = http.get("/api/guilds/typed/discord/accounts")
    assert response.status_code == 200
    assert response.json() == jsonable_encoder([] if empty else [row])


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        {
            "discord_user_id": "123",
            "discord_username": "discord-user",
            "unknown": [1, True, None, {"nested": "kept"}],
        },
    ],
)
@pytest.mark.parametrize("populated", [False, True])
def test_discord_bots_preserve_dynamic_nullable_metadata(route_client, empty, metadata, populated):
    http, db = route_client
    row = {
        "user_id": "discordbot:123",
        "display_name": "Discord Bot" if populated else None,
        "discord_channel_id": "channel-1" if populated else None,
        "bot_metadata": metadata,
        "parent_user_id": "42" if populated else None,
        "created_at": STAMP,
        "role": "member",
    }
    db.exec.return_value = MagicMock(all=lambda: [] if empty else [SimpleNamespace(_mapping=row)])
    response = http.get("/api/guilds/typed/discord/bots")
    assert response.status_code == 200
    assert response.json() == jsonable_encoder([] if empty else [row])


@pytest.fixture
def binding():
    return DiscordChannelGuild(
        id=7,
        discord_guild_id="discord-guild",
        discord_channel_id="discord-channel",
        ps_guild_id="typed",
        created_at=STAMP,
    )


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("deleted_at", [None, STAMP])
def test_discord_channels_preserve_all_orm_columns(route_client, binding, empty, deleted_at):
    http, db = route_client
    binding.deleted_at = deleted_at
    db.exec.return_value = MagicMock(all=lambda: [] if empty else [binding])
    response = http.get("/api/guilds/typed/discord/channels")
    assert response.status_code == 200
    assert response.json() == jsonable_encoder([] if empty else [row_to_dict(binding)])


@pytest.mark.parametrize("existing", [False, True])
def test_add_discord_channel_preserves_new_and_rewired_response(route_client, binding, existing):
    http, db = route_client
    binding.ps_guild_id = "previous-guild"
    db.exec.return_value = MagicMock(one_or_none=lambda: binding if existing else None)
    db.refresh.side_effect = lambda row: setattr(row, "id", 7)
    response = http.post(
        "/api/guilds/typed/discord/channels",
        json={"discord_guild_id": "discord-guild", "discord_channel_id": "discord-channel"},
    )
    assert response.status_code == 200
    saved = db.add.call_args.args[0]
    assert response.json() == jsonable_encoder(row_to_dict(saved))
    assert response.json()["ps_guild_id"] == "typed"
    assert response.json()["deleted_at"] is None
    assert response.json()["created_at"].endswith("+00:00")
    if existing:
        assert saved is binding
        assert response.json()["created_at"] == STAMP.isoformat()


@pytest.mark.parametrize("account", [False, True])
def test_discord_admin_delete_acknowledgements(route_client, binding, account):
    http, db = route_client
    row = (
        DiscordAccountLink(
            ps_user_id="42",
            discord_user_id="123",
            discord_username="discord-user",
            created_at=STAMP,
        )
        if account
        else binding
    )
    db.exec.return_value = MagicMock(one_or_none=lambda: row)
    response = http.delete(
        "/api/guilds/typed/discord/" + ("accounts/123" if account else "channels/7")
    )
    assert response.status_code == 200
    assert response.json() == (
        {"status": "unlinked", "discord_user_id": "123"}
        if account
        else {"status": "removed", "id": 7}
    )
    db.delete.assert_awaited_once_with(row)
    db.commit.assert_awaited_once()


@pytest.mark.parametrize("method,path,model,properties", RESPONSE_ROUTES)
def test_discord_admin_missing_guild_response_unchanged(
    route_client, monkeypatch, method, path, model, properties
):
    http, _ = route_client
    monkeypatch.setattr(discord_admin, "get_guild_pk", AsyncMock(return_value=None))
    path = path.replace("{discord_user_id}", "123").replace("{binding_id}", "7")
    kwargs = (
        {"json": {"discord_guild_id": "discord-guild", "discord_channel_id": "discord-channel"}}
        if method == "post"
        else {}
    )
    response = http.request(method, "/api/guilds/typed/discord" + path, **kwargs)
    assert response.status_code == 404
    assert response.json() == {"detail": "Guild not found"}


@pytest.mark.parametrize(
    "path,detail",
    [
        ("accounts/123", "Discord account link not found"),
        ("channels/7", "Channel binding not found"),
    ],
)
def test_discord_admin_missing_delete_target_response_unchanged(route_client, path, detail):
    http, db = route_client
    db.exec.return_value = MagicMock(one_or_none=lambda: None)
    response = http.delete("/api/guilds/typed/discord/" + path)
    assert response.status_code == 404
    assert response.json() == {"detail": detail}
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()
