"""Worker reviews prefer the App; normal task tokens retain human attribution."""

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from helpers import _sync_session, insert_guild, make_auth_token
from models import Guild, Task
from routes import auth
from sqlmodel import select


@pytest.fixture
def review_task(client, monkeypatch):
    http, db_url = client
    insert_guild(db_url, "g-review-token", owner_user_id="review-token-owner")
    make_auth_token(db_url, user_id="review-token-owner", username="owner")
    make_auth_token(db_url, user_id="review-triggerer", username="triggerer")
    worker = http.post("/guilds/g-review-token/workers", json={"repos": ["owner/repo"]}).json()
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g-review-token"))
        guild.github_app_installation_id = "123"
        db.add(guild)
        db.merge(
            Task(
                id="t-review-token",
                guild_id=guild.id,
                user_id="review-triggerer",
                worker_id=worker["id"],
                phase="review",
                description="Review PR",
                state="working",
                created_at=datetime.now(UTC),
            )
        )
        db.commit()
    app = Mock(return_value="app-token")
    monkeypatch.setattr(auth, "get_app_installation_token", app)
    monkeypatch.setattr(auth, "get_app_slug", lambda: "pioneer-square[bot]")
    monkeypatch.setattr(auth, "get_app_bot_identity", lambda: None)
    return http, db_url, worker, app


def token_request(review_task):
    http, _, worker, _ = review_task
    return http.get(
        "/auth/github/token",
        params={"guild_id": "g-review-token", "task_id": "t-review-token"},
        headers={"Authorization": f"Bearer {worker['auth_token']}"},
    )


def test_review_task_prefers_app_over_triggering_human(review_task):
    response = token_request(review_task)
    assert response.status_code == 200, response.text
    assert response.json() == {"access_token": "app-token", "username": "pioneer-square[bot]"}
    review_task[3].assert_called_once_with("123")


@pytest.mark.parametrize("failure", [None, RuntimeError("secret must not leak")])
def test_review_task_falls_back_to_triggering_human(review_task, failure, caplog):
    review_task[3].return_value = None
    review_task[3].side_effect = failure
    response = token_request(review_task)
    assert response.status_code == 200, response.text
    assert response.json() == {"access_token": "gh_tok_fake", "username": "triggerer"}
    review_task[3].assert_called_once_with("123")
    assert "falling back" in caplog.text
    assert "secret must not leak" not in caplog.text


def test_normal_task_still_prefers_triggering_human(review_task):
    _, db_url, _, app = review_task
    with _sync_session(db_url) as db:
        task = db.get(Task, "t-review-token")
        task.phase = "execute"
        db.add(task)
        db.commit()
    response = token_request(review_task)
    assert response.status_code == 200, response.text
    assert response.json() == {"access_token": "gh_tok_fake", "username": "triggerer"}
    app.assert_not_called()


def test_review_without_triggering_human_uses_owner_fallback(review_task):
    _, db_url, _, app = review_task
    app.return_value = None
    with _sync_session(db_url) as db:
        task = db.get(Task, "t-review-token")
        task.user_id = None
        db.add(task)
        db.commit()
    response = token_request(review_task)
    assert response.status_code == 200, response.text
    assert response.json()["username"] == "owner"
