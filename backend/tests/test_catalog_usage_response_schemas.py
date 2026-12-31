"""Response contracts without a database or external catalog/S3 calls."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from database import get_db_dep
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from models import Artifact, LlmUsage
from routes import artifacts, cost, models, push, usage
from utils import row_to_dict

MODULES = (artifacts, cost, models, push, usage)
ROUTES = [
    ("post", "/guilds/{guild_id}/artifacts", "ArtifactResponse"),
    ("get", "/guilds/{guild_id}/artifacts/{artifact_id}", "ArtifactResponse"),
    ("get", "/guilds/{guild_id}/cost-summary", "CostSummaryRow"),
    ("get", "/api/models", "CatalogProvider"),
    ("post", "/api/push/register", "PushStatusResponse"),
    ("delete", "/api/push/register", "PushStatusResponse"),
    ("get", "/api/push/tokens", "PushTokenListResponse"),
    ("post", "/guilds/{guild_id}/usage", "UsageStoredResponse"),
    ("get", "/guilds/{guild_id}/usage", "UsageRow"),
]
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.fixture
def response_api(monkeypatch):
    app = FastAPI()
    db = SimpleNamespace(exec=AsyncMock(), commit=AsyncMock(), add=Mock())

    async def principal():
        return "test-user"

    async def session():
        return db

    for module in MODULES:
        app.include_router(module.router)
        if hasattr(module, "get_guild_pk"):
            monkeypatch.setattr(module, "get_guild_pk", AsyncMock(return_value=1))
        for route in module.router.routes:
            for dependency in route.dependant.dependencies:
                app.dependency_overrides[dependency.call] = principal
    app.dependency_overrides[get_db_dep] = session
    with TestClient(app) as client:
        yield client, db


@pytest.mark.parametrize(("method", "path", "model"), ROUTES)
def test_success_response_schema_has_named_properties(response_api, method, path, model):
    client, _ = response_api
    schema = client.app.openapi()
    response = schema["paths"][path][method]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    if response.get("type") == "array":
        response = response["items"]
    assert response == {"$ref": f"#/components/schemas/{model}"}
    assert schema["components"]["schemas"][model]["properties"]


@pytest.mark.parametrize("persisted", [False, True])
def test_catalog_serializes_both_sources(response_api, monkeypatch, persisted):
    client, _ = response_api
    payload = [{"id": "bedrock", "name": "Bedrock", "models": [{"id": "m", "name": "Model"}]}]
    fallback = AsyncMock(return_value=payload)
    monkeypatch.setattr(
        models, "get_providers_from_db", AsyncMock(return_value=payload if persisted else [])
    )
    monkeypatch.setattr(models, "fetch_providers", fallback)
    response = client.get("/api/models")
    assert response.status_code == 200
    assert response.json() == payload
    assert fallback.await_count == (0 if persisted else 1)


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [SimpleNamespace(model_tier=None, model=None, task_count=2, estimated_cost_usd=None)],
        [SimpleNamespace(model_tier="custom", model="m", task_count=1, estimated_cost_usd=0.5)],
    ],
)
def test_cost_serialization_preserves_null_and_open_tier(response_api, rows):
    client, db = response_api
    db.exec.return_value = SimpleNamespace(all=lambda: rows)
    response = client.get("/guilds/g/cost-summary")
    assert response.status_code == 200
    assert response.json() == [vars(row) for row in rows]


def test_usage_rows_preserve_all_columns_and_timestamp(response_api):
    client, db = response_api
    row = LlmUsage(id=7, guild_id=1, kind="api_call", created_at=NOW)
    db.exec.return_value = SimpleNamespace(all=lambda: [row])
    response = client.get("/guilds/g/usage")
    assert response.status_code == 200
    assert response.json() == [jsonable_encoder(row_to_dict(row))]
    assert response.json()[0]["created_at"] == "2026-01-02T03:04:05+00:00"
    assert response.json()[0]["cost_usd"] is None


@pytest.mark.parametrize("records", [[], [{"kind": "result", "cost_usd": 0.5}]])
def test_usage_acknowledgement(response_api, monkeypatch, records):
    client, _ = response_api
    monkeypatch.setattr(usage, "broadcast_msg", AsyncMock())
    response = client.post("/guilds/g/usage", json={"records": records})
    assert response.status_code == 200
    assert response.json() == {"stored": len(records)}


@pytest.mark.parametrize("method", ["post", "delete"])
def test_push_acknowledgement(response_api, method):
    client, _ = response_api
    response = client.request(method, "/api/push/register", json={"token": "device-token"})
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_push_list_keeps_redaction_and_string_timestamps(response_api):
    client, db = response_api
    db.exec.return_value = SimpleNamespace(
        all=lambda: [
            SimpleNamespace(
                token="secret-12345678", platform="ios", created_at=NOW, last_seen_at=NOW
            )
        ]
    )
    response = client.get("/api/push/tokens")
    assert response.status_code == 200
    assert response.json() == {
        "tokens": [
            {
                "token_suffix": "12345678",
                "platform": "ios",
                "created_at": NOW.isoformat(),
                "last_seen_at": NOW.isoformat(),
            }
        ]
    }


@pytest.mark.parametrize("artifact_type", ["image", "html", "text", "pdf"])
def test_artifact_metadata_preserves_links_nulls_and_casing(response_api, artifact_type):
    client, db = response_api
    row = Artifact(
        id="a-test",
        guild_id=1,
        key="g/a-test",
        url="legacy",
        content_type="text/plain",
        type=artifact_type,
        size_bytes=12,
        task_id=None,
        uploaded_by_worker_id=None,
        created_at=NOW,
        updated_at=NOW,
    )
    db.exec.return_value = SimpleNamespace(first=lambda: row)
    response = client.get("/guilds/g/artifacts/a-test")
    assert response.status_code == 200
    data = response.json()
    assert set(data) == {
        "id",
        "key",
        "url",
        "public_url",
        "contentType",
        "type",
        "sizeBytes",
        "taskId",
        "uploadedByWorkerId",
        "createdAt",
        "artifactUri",
        "markdown",
    }
    assert data["createdAt"] == NOW.isoformat()
    assert data["taskId"] is None and data["uploadedByWorkerId"] is None
    assert data["url"] == "/api/artifacts/a-test/public"
    assert data["public_url"] == "http://testserver/api/artifacts/a-test/public"
    suffix = "" if artifact_type == "image" else f"?type={artifact_type}"
    assert data["artifactUri"] == data["public_url"] + suffix
    assert data["markdown"] == f"[artifact]({data['artifactUri']})"


def test_usage_model_list_can_be_omitted_without_changing_serialized_output():
    payload = {
        "id": "worker:1",
        "source": "worker",
        "task_id": "t-1",
        "session_id": None,
        "model": "legacy-model",
        "input_tokens": 1,
        "output_tokens": 2,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "estimated_cost": None,
        "pricing_complete": False,
        "usage_complete": True,
    }
    first = usage.UsageContribution.model_validate(payload)
    second = usage.UsageContribution.model_validate(payload)
    assert first.model_dump() == payload | {"models": []}
    first.models.append("new-model")
    assert second.models == []
    schema = usage.UsageContribution.model_json_schema()
    assert "models" not in schema["required"]
    assert schema["properties"]["models"]["type"] == "array"
