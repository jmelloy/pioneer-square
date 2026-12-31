"""Schema-only contracts: existing JSONResponse returns bypass runtime model validation.

Exercise the actual handlers with mocked storage; no database or key generation is needed.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from models import Guild
from routes import wellknown
from starlette.testclient import TestClient

CARD_PATHS = [
    "/.well-known/agent.json",
    "/.well-known/agent-card.json",
    "/guilds/guild/agent-card",
]


@pytest.fixture
def wellknown_client(monkeypatch):
    app = FastAPI()
    app.include_router(wellknown.router)
    db = Mock(exec=AsyncMock(), commit=AsyncMock())
    app.dependency_overrides[wellknown.get_db_dep] = lambda: db
    for route in wellknown.router.routes:
        for dependency in route.dependant.dependencies:
            if dependency.call is not wellknown.get_db_dep:
                app.dependency_overrides[dependency.call] = lambda: "owner"
    monkeypatch.setattr(wellknown, "get_guild_pk", AsyncMock(return_value=1))
    monkeypatch.setattr("foreman.dnsid_identity.get_dnsid_runtime", lambda: None)
    monkeypatch.setattr(wellknown, "_oidc_security_schemes", lambda: (None, None))
    with TestClient(app) as client:
        yield client, db


@pytest.mark.parametrize("path", CARD_PATHS)
@pytest.mark.parametrize("secured", [False, True])
def test_agent_card_serialization(wellknown_client, monkeypatch, path, secured):
    client, db = wellknown_client
    guild = Guild(id=1, slug="guild", name="Factory", description="Guild agent", version="2.0")
    db.exec.side_effect = [
        Mock(one_or_none=Mock(return_value=guild)),
        Mock(all=Mock(return_value=[])),
    ]
    schemes = {"oidc": {"type": "openIdConnect", "openIdConnectUrl": "https://issuer.example"}}
    security = [{"oidc": []}]
    if secured:
        monkeypatch.setattr(wellknown, "_oidc_security_schemes", lambda: (schemes, security))

    response = client.get(path, headers={"host": "guild.localhost", "x-forwarded-proto": "https"})

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    data = response.json()
    assert data == wellknown._build_agent_card(guild, [], "https://guild.localhost").model_dump(
        by_alias=True, exclude_none=True
    )
    assert data["name"] == "Factory"
    assert data["url"] == "https://guild.localhost"
    assert data["defaultInputModes"] == ["text/plain"]
    assert data["defaultOutputModes"] == ["text/plain"]
    assert data["capabilities"]["pushNotifications"] is False
    assert data["capabilities"]["stateTransitionHistory"] is False
    assert data["skills"][1]["inputModes"] == [
        "text/plain",
        "application/vnd.pioneer.github-pr+json",
    ]
    assert "supportedInterfaces" not in data
    assert "default_input_modes" not in data
    if secured:
        assert data["securitySchemes"] == schemes
        assert data["security"] == security
        assert data["securityRequirements"] == security
    else:
        assert {"securitySchemes", "security", "securityRequirements"}.isdisjoint(data)


@pytest.mark.parametrize("path", CARD_PATHS[:2])
def test_public_agent_card_without_guild(wellknown_client, path):
    client, db = wellknown_client
    response = client.get(path)
    assert response.status_code == 200
    assert response.json()["name"] == "Pioneer Square"
    assert response.json()["url"] == "http://testserver"
    db.exec.assert_not_awaited()


@pytest.mark.parametrize(
    ("custom_jwks", "private_key"),
    [
        (None, None),
        (None, "stored"),
        ({}, None),
        ({"keys": []}, None),
        ({"keys": [], "vendor": {"enabled": True, "values": [1, None]}}, "stored"),
    ],
)
def test_get_jwks_config_serialization(wellknown_client, custom_jwks, private_key):
    client, db = wellknown_client
    row = SimpleNamespace(
        custom_jwks=json.dumps(custom_jwks) if custom_jwks is not None else None,
        private_key_jwk=private_key,
    )
    db.exec.return_value = Mock(one_or_none=Mock(return_value=row))
    response = client.get("/guilds/guild/jwks")
    assert response.status_code == 200
    assert response.json() == {
        "custom_jwks": custom_jwks,
        "has_private_key": custom_jwks is not None and bool(private_key),
    }


def test_get_jwks_config_without_row(wellknown_client):
    client, db = wellknown_client
    db.exec.return_value = Mock(one_or_none=Mock(return_value=None))
    response = client.get("/guilds/guild/jwks")
    assert response.status_code == 200
    assert response.json() == {"custom_jwks": None, "has_private_key": False}


def test_set_jwks_config_serialization(wellknown_client):
    client, db = wellknown_client
    row = SimpleNamespace(custom_jwks=None, private_key_jwk=None)
    db.exec.return_value = Mock(one_or_none=Mock(return_value=row))
    public_jwks = {"keys": [], "vendor": {"label": "custom"}}
    response = client.put("/guilds/guild/jwks", json={"public_jwks": public_jwks})
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert json.loads(row.custom_jwks) == public_jwks
    db.commit.assert_awaited_once()


def test_jsonresponse_still_bypasses_runtime_validation(wellknown_client, monkeypatch):
    client, _ = wellknown_client
    payload = {"name": None, "extension": "unfiltered"}
    card = SimpleNamespace(model_dump=Mock(return_value=payload))
    monkeypatch.setattr(wellknown, "_build_agent_card", lambda *args: card)
    response = client.get("/.well-known/agent.json")
    assert response.status_code == 200
    assert response.json() == payload
    card.model_dump.assert_called_once_with(by_alias=True, exclude_none=True)


@pytest.mark.parametrize(
    ("path", "method", "model"),
    [
        ("/.well-known/agent.json", "get", "AgentCard"),
        ("/.well-known/agent-card.json", "get", "AgentCard"),
        ("/guilds/{guild_id}/agent-card", "get", "AgentCard"),
        ("/guilds/{guild_id}/jwks", "get", "JWKSConfigOut"),
        ("/guilds/{guild_id}/jwks", "put", "JWKSUpdateOut"),
    ],
)
def test_wellknown_openapi_response_models(wellknown_client, path, method, model):
    client, _ = wellknown_client
    document = client.get("/openapi.json").json()
    schema = document["paths"][path][method]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    assert schema == {"$ref": f"#/components/schemas/{model}"}


def test_wellknown_openapi_shapes(wellknown_client):
    client, _ = wellknown_client
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    config = schemas["JWKSConfigOut"]
    assert (
        set(config["properties"]) == set(config["required"]) == {"custom_jwks", "has_private_key"}
    )
    assert config["properties"]["custom_jwks"]["anyOf"] == [
        {"type": "object", "additionalProperties": True},
        {"type": "null"},
    ]
    assert config["properties"]["has_private_key"]["type"] == "boolean"
    update = schemas["JWKSUpdateOut"]
    assert set(update["properties"]) == set(update["required"]) == {"ok"}
    assert update["properties"]["ok"]["type"] == "boolean"
    card = schemas["AgentCard"]
    assert set(card["required"]) == {
        "name",
        "description",
        "url",
        "version",
        "capabilities",
        "defaultInputModes",
        "defaultOutputModes",
        "skills",
    }
    assert "default_input_modes" not in card["properties"]
    assert card["properties"]["capabilities"] == {"$ref": "#/components/schemas/AgentCapabilities"}
    assert card["properties"]["skills"]["items"] == {"$ref": "#/components/schemas/AgentSkill"}
    assert card["properties"]["securitySchemes"]["anyOf"] == [
        {"type": "object", "additionalProperties": True},
        {"type": "null"},
    ]
    assert "pushNotifications" in schemas["AgentCapabilities"]["properties"]
    assert "inputModes" in schemas["AgentSkill"]["properties"]
