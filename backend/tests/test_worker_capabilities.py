"""HTTP coverage for guild-scoped worker capabilities."""

import pytest
from helpers import _sync_session, insert_guild, insert_member, insert_worker, make_auth_token
from models import Worker


def test_worker_capabilities_report_pi_models_without_secrets(client):
    http, db_url = client
    guild_id = "capabilities-pi"
    worker_id = "w-capabilities-pi"
    insert_guild(db_url, guild_id)
    insert_member(db_url, guild_id, "capabilities-member", role="member")
    insert_worker(db_url, guild_id, worker_id, tools='["pi", "claude"]')
    models = [
        {"provider": "amazon-bedrock", "id": "anthropic.claude-sonnet-4-6", "name": "Sonnet"},
        {"provider": "openai", "id": "gpt-5.5", "name": "GPT 5.5"},
    ]
    with _sync_session(db_url) as db:
        worker = db.get(Worker, worker_id)
        worker.tool = "pi"
        worker.auth_token = "worker-secret"
        worker.excluded_env_keys = ["SECRET_API_KEY"]
        worker.available_models = {"pi": [dict(model, context="200k") for model in models]}
        db.commit()

    response = http.get(
        f"/guilds/{guild_id}/workers/{worker_id}/capabilities",
        headers={"Authorization": f"Bearer {make_auth_token(db_url, 'capabilities-member')}"},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"tool": "pi", "tools": ["pi", "claude"], "models": {"pi": models}}


def test_worker_capabilities_default_missing_model_name_to_id(client):
    http, db_url = client
    guild_id = "capabilities-unnamed-model"
    worker_id = "w-capabilities-unnamed-model"
    insert_guild(db_url, guild_id)
    insert_worker(db_url, guild_id, worker_id, tools='["pi"]')
    model = {"provider": "openai-codex", "id": "gpt-5.5"}
    with _sync_session(db_url) as db:
        worker = db.get(Worker, worker_id)
        worker.tool = "pi"
        worker.available_models = {"pi": [model]}
        db.commit()

    response = http.get(
        f"/guilds/{guild_id}/workers/{worker_id}/capabilities",
        headers={"Authorization": f"Bearer {make_auth_token(db_url)}"},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "tool": "pi",
        "tools": ["pi"],
        "models": {"pi": [{**model, "name": "gpt-5.5"}]},
    }


@pytest.mark.parametrize("catalog", [None, {}], ids=["legacy-null", "empty"])
def test_worker_capabilities_empty_catalog(client, catalog):
    http, db_url = client
    guild_id = f"capabilities-empty-{catalog is None}"
    worker_id = f"w-{guild_id}"
    insert_guild(db_url, guild_id)
    insert_worker(db_url, guild_id, worker_id)
    with _sync_session(db_url) as db:
        worker = db.get(Worker, worker_id)
        worker.available_models = catalog
        db.commit()

    response = http.get(
        f"/guilds/{guild_id}/workers/{worker_id}/capabilities",
        headers={"Authorization": f"Bearer {make_auth_token(db_url)}"},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"tool": None, "tools": [], "models": {}}


def test_worker_capabilities_require_guild_member(client):
    http, db_url = client
    guild_id = "capabilities-auth"
    worker_id = "w-capabilities-auth"
    insert_guild(db_url, guild_id)
    insert_worker(db_url, guild_id, worker_id)
    url = f"/guilds/{guild_id}/workers/{worker_id}/capabilities"

    assert http.get(url).status_code == 401
    assert http.get(url, headers={"Authorization": "Bearer invalid-token"}).status_code == 401
    outsider_token = make_auth_token(db_url, "capabilities-outsider")
    response = http.get(url, headers={"Authorization": f"Bearer {outsider_token}"})
    assert response.status_code == 403
    assert response.json() == {"detail": "Not a member of this guild"}


@pytest.mark.parametrize(
    ("guild_id", "worker_id", "detail"),
    [
        ("capabilities-missing-guild", "w-capabilities-scope", "Guild not found"),
        ("capabilities-scope", "w-capabilities-missing", "Worker not found"),
        ("capabilities-other", "w-capabilities-scope", "Worker not found"),
    ],
)
def test_worker_capabilities_not_found_or_cross_guild(client, guild_id, worker_id, detail):
    http, db_url = client
    insert_guild(db_url, "capabilities-scope")
    insert_guild(db_url, "capabilities-other")
    insert_worker(db_url, "capabilities-scope", "w-capabilities-scope")

    response = http.get(
        f"/guilds/{guild_id}/workers/{worker_id}/capabilities",
        headers={"Authorization": f"Bearer {make_auth_token(db_url)}"},
    )
    assert response.status_code == 404
    assert response.json() == {"detail": detail}
