"""Worker reviews prefer the App; normal task tokens retain human attribution."""

import logging
from datetime import UTC, datetime
from unittest.mock import ANY, AsyncMock, Mock

import pytest
from helpers import _sync_session, insert_guild, make_auth_token
from installation_helpers import set_bindings
from models import Guild, Task
from routes import auth
from sqlmodel import select


@pytest.fixture
def review_task(client, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="routes.auth")
    monkeypatch.setattr(auth.logger, "disabled", False)
    http, db_url = client
    insert_guild(db_url, "g-review-token", owner_user_id="review-token-owner")
    token = make_auth_token(db_url, user_id="review-token-owner", username="owner")
    make_auth_token(db_url, user_id="review-triggerer", username="triggerer")
    worker = http.post(
        "/guilds/g-review-token/workers",
        headers={"Authorization": f"Bearer {token}"},
        json={"repos": ["owner/repo"]},
    ).json()
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g-review-token"))
        set_bindings(db, guild, ["123"])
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
    yield http, db_url, worker, app
    assert "app-token" not in caplog.text
    assert "gh_tok_fake" not in caplog.text
    assert "secret must not leak" not in caplog.text


def token_request(review_task):
    http, _, worker, _ = review_task
    return http.get(
        "/auth/github/token",
        params={"guild_id": "g-review-token", "task_id": "t-review-token"},
        headers={"Authorization": f"Bearer {worker['auth_token']}"},
    )


def test_review_task_prefers_app_over_triggering_human(review_task, caplog):
    response = token_request(review_task)
    assert response.status_code == 200, response.text
    assert response.json() == {"access_token": "app-token", "username": "pioneer-square[bot]"}
    review_task[3].assert_called_once_with("123")
    assert "task=t-review-token phase=review review=True" in caplog.text
    assert "source=app-review username=pioneer-square[bot]" in caplog.text


@pytest.mark.parametrize("failure", [None, RuntimeError("secret must not leak")])
def test_review_task_falls_back_to_triggering_human(review_task, failure, caplog):
    review_task[3].return_value = None
    review_task[3].side_effect = failure
    response = token_request(review_task)
    assert response.status_code == 200, response.text
    assert response.json() == {"access_token": "gh_tok_fake", "username": "triggerer"}
    review_task[3].assert_called_once_with("123")
    assert "falling back" in caplog.text
    assert "source=task-user username=triggerer" in caplog.text
    assert "secret must not leak" not in caplog.text


def test_normal_task_still_prefers_triggering_human(review_task, caplog):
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
    assert "phase=execute review=False" in caplog.text
    assert "source=task-user username=triggerer" in caplog.text


def test_guild_token_logs_app_source(review_task, caplog):
    http, _, worker, _ = review_task
    response = http.get(
        "/auth/github/token",
        params={"guild_id": "g-review-token"},
        headers={"Authorization": f"Bearer {worker['auth_token']}"},
    )
    assert response.status_code == 200, response.text
    assert "source=app-guild username=pioneer-square[bot]" in caplog.text


@pytest.mark.parametrize("repo_field", ["pr_repo", "issue_repo"])
def test_review_selects_repository_installation(review_task, monkeypatch, repo_field):
    _, db_url, _, app = review_task
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g-review-token"))
        set_bindings(db, guild, ["123", "456"])
        task = db.get(Task, "t-review-token")
        setattr(task, repo_field, "known-systems/dnsid")
        if repo_field == "pr_repo":
            task.issue_repo = "owner/other"
        db.add(task)
        db.commit()
    resolver = AsyncMock(return_value="456")
    monkeypatch.setattr(auth, "resolve_repo_installation", resolver)

    response = token_request(review_task)

    assert response.status_code == 200, response.text
    assert response.json()["access_token"] == "app-token"
    resolver.assert_awaited_once_with(ANY, "known-systems/dnsid", ["123", "456"])
    app.assert_called_once_with("456")


@pytest.mark.parametrize("has_bindings", [True, False])
def test_review_repository_lookup_failure_uses_human_not_default_installation(
    review_task, monkeypatch, has_bindings, caplog
):
    _, db_url, _, app = review_task
    with _sync_session(db_url) as db:
        task = db.get(Task, "t-review-token")
        task.pr_repo = "known-systems/dnsid"
        db.add(task)
        if not has_bindings:
            guild = db.scalar(select(Guild).where(Guild.slug == "g-review-token"))
            set_bindings(db, guild, [])
        db.commit()
    resolver = AsyncMock(side_effect=ValueError("secret must not leak"))
    monkeypatch.setattr(auth, "resolve_repo_installation", resolver)

    response = token_request(review_task)

    assert response.status_code == 200, response.text
    assert response.json() == {"access_token": "gh_tok_fake", "username": "triggerer"}
    resolver.assert_awaited_once_with(ANY, "known-systems/dnsid", ["123"] if has_bindings else [])
    app.assert_not_called()
    assert "secret must not leak" not in caplog.text


def test_review_without_triggering_human_uses_owner_fallback(review_task, caplog):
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
    assert "source=guild-owner username=owner" in caplog.text


@pytest.mark.parametrize("installation_ids,expected", [(["456", "123"], "456"), ([], None)])
@pytest.mark.parametrize("task_scoped", [True, False])
def test_repo_less_tokens_use_first_binding_or_legacy_default(
    review_task, monkeypatch, installation_ids, expected, task_scoped
):
    http, db_url, worker, app = review_task
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g-review-token"))
        set_bindings(db, guild, installation_ids)
        db.commit()
    resolver = AsyncMock()
    monkeypatch.setattr(auth, "resolve_repo_installation", resolver)
    params = {"guild_id": "g-review-token"}
    if task_scoped:
        params["task_id"] = "t-review-token"
    response = http.get(
        "/auth/github/token",
        params=params,
        headers={"Authorization": f"Bearer {worker['auth_token']}"},
    )
    assert response.status_code == 200, response.text
    app.assert_called_once_with(expected)
    resolver.assert_not_awaited()
