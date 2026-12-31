"""Worker repository credentials use explicit operations, never task phase or binding order."""

import logging
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import github_credentials as credentials
import httpx
import pytest
from helpers import _sync_session, insert_guild, insert_member, make_auth_token
from installation_helpers import set_bindings, set_repository_grants
from models import GithubToken, Guild, Task, UserSession
from routes import auth
from sqlalchemy import delete
from sqlmodel import select


@pytest.fixture
def review_task(client, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(auth.logger, "disabled", False)
    http, db_url = client
    insert_guild(db_url, "g-review-token", owner_user_id="review-token-owner")
    make_auth_token(db_url, user_id="review-token-owner", username="owner")
    make_auth_token(db_url, user_id="review-triggerer", username="triggerer")
    worker = http.post("/guilds/g-review-token/workers", json={"repos": ["owner/repo"]}).json()
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g-review-token"))
        set_bindings(db, guild, ["123", "456"])
        set_repository_grants(db, "123", ["owner/other"])
        set_repository_grants(db, "456", ["owner/repo"])
        db.merge(
            Task(
                id="t-review-token",
                guild_id=guild.id,
                user_id="review-triggerer",
                worker_id=worker["id"],
                phase="review",
                pr_repo="owner/repo",
                description="Review PR",
                state="working",
                created_at=datetime.now(UTC),
            )
        )
        db.commit()
    app = Mock(return_value="app-token")
    monkeypatch.setattr(credentials, "get_app_installation_token", app)
    monkeypatch.setattr(credentials, "get_app_slug", lambda: "pioneer-square[bot]")
    monkeypatch.setattr(auth, "get_app_bot_identity", lambda: None)
    yield http, db_url, worker, app
    assert "app-token" not in caplog.text
    assert "gh_tok_fake" not in caplog.text
    assert "secret must not leak" not in caplog.text


def token_request(review_task, **params):
    http, _, worker, _ = review_task
    return http.get(
        "/auth/github/token",
        params={"guild_id": "g-review-token", "task_id": "t-review-token", **params},
        headers={"Authorization": f"Bearer {worker['auth_token']}"},
    )


@pytest.mark.parametrize("order", [["123", "456"], ["456", "123"]])
@pytest.mark.parametrize("operation", ["read", "review", "automation_write"])
@pytest.mark.parametrize("phase", ["review", "execute"])
def test_automation_selects_repository_grant_independently_of_order_and_phase(
    review_task, order, operation, phase
):
    _, db_url, _, app = review_task
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g-review-token"))
        set_bindings(db, guild, order)
        db.get(Task, "t-review-token").phase = phase
        db.commit()
    response = token_request(review_task, operation=operation)
    assert response.status_code == 200, response.text
    assert response.json() == {"access_token": "app-token", "username": "pioneer-square[bot]"}
    app.assert_called_once_with("456")


@pytest.mark.parametrize("operation", ["write", "claim", None])
@pytest.mark.parametrize("phase", ["review", "execute"])
def test_human_operations_do_not_select_app_even_for_review_tasks(review_task, operation, phase):
    _, db_url, _, app = review_task
    with _sync_session(db_url) as db:
        db.get(Task, "t-review-token").phase = phase
        db.commit()
    response = token_request(review_task, **({"operation": operation} if operation else {}))
    assert response.status_code == 200, response.text
    assert response.json() == {"access_token": "gh_tok_fake", "username": "triggerer"}
    app.assert_not_called()


def test_review_falls_back_to_triggering_human_only_when_app_unconfigured(review_task):
    review_task[3].return_value = None
    response = token_request(review_task, operation="review")
    assert response.status_code == 200, response.text
    assert response.json() == {"access_token": "gh_tok_fake", "username": "triggerer"}
    review_task[3].assert_called_once_with("456")


@pytest.mark.parametrize("bindings", [[], ["123"], ["123", "456"]])
def test_missing_grants_never_use_an_unrelated_or_default_installation(review_task, bindings):
    _, db_url, _, app = review_task
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g-review-token"))
        set_bindings(db, guild, bindings)
        db.commit()
    response = token_request(review_task, repo="unknown/repo", operation="read")
    if bindings:
        assert response.status_code == 403, response.text
        assert response.json()["detail"]["code"] == "repository_grant_denied"
    else:
        assert response.status_code == 200, response.text
        assert response.json()["username"] == "triggerer"
    app.assert_not_called()


@pytest.mark.parametrize("repo_field", ["pr_repo", "issue_repo"])
def test_task_repository_default(review_task, repo_field):
    _, db_url, _, app = review_task
    with _sync_session(db_url) as db:
        task = db.get(Task, "t-review-token")
        task.pr_repo = None
        task.issue_repo = "owner/other"
        setattr(task, repo_field, "owner/repo")
        db.commit()
    response = token_request(review_task, operation="review")
    assert response.status_code == 200, response.text
    app.assert_called_once_with("456")


def test_explicit_repository_takes_precedence_over_task_default(review_task):
    response = token_request(review_task, repo="owner/other", operation="read")
    assert response.status_code == 200, response.text
    review_task[3].assert_called_once_with("123")


@pytest.mark.parametrize("task_scoped", [True, False])
def test_no_repository_uses_human_not_first_binding_or_environment(review_task, task_scoped):
    http, db_url, worker, app = review_task
    with _sync_session(db_url) as db:
        task = db.get(Task, "t-review-token")
        task.pr_repo = task.issue_repo = None
        db.commit()
    params = {"guild_id": "g-review-token", "operation": "read"}
    if task_scoped:
        params["task_id"] = "t-review-token"
    response = http.get(
        "/auth/github/token",
        params=params,
        headers={"Authorization": f"Bearer {worker['auth_token']}"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["username"] == ("triggerer" if task_scoped else "owner")
    app.assert_not_called()


@pytest.mark.parametrize("operation", ["read", "write"])
def test_guild_credentials_use_acting_member_without_task(review_task, operation):
    http, db_url, _, app = review_task
    token = make_auth_token(db_url, user_id="credential-member", username="member")
    insert_member(db_url, "g-review-token", "credential-member")
    response = http.get(
        "/auth/github/token",
        params={"guild_id": "g-review-token", "operation": operation},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["username"] == "member"
    app.assert_not_called()


def test_guild_read_selects_matching_installation_and_includes_bot_identity(
    review_task, monkeypatch
):
    http, _, worker, app = review_task
    monkeypatch.setattr(auth, "get_app_bot_identity", lambda: ("bot", "bot@example.test"))
    response = http.get(
        "/auth/github/token",
        params={"guild_id": "g-review-token", "repo": "owner/repo", "operation": "read"},
        headers={"Authorization": f"Bearer {worker['auth_token']}"},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "access_token": "app-token",
        "username": "pioneer-square[bot]",
        "git_author_name": "bot",
        "git_author_email": "bot@example.test",
    }
    app.assert_called_once_with("456")


def test_missing_task_human_uses_owner_not_app_for_write(review_task):
    _, db_url, _, app = review_task
    with _sync_session(db_url) as db:
        db.get(Task, "t-review-token").user_id = None
        db.commit()
    response = token_request(review_task, operation="write")
    assert response.status_code == 200, response.text
    assert response.json()["username"] == "owner"
    app.assert_not_called()


@pytest.mark.parametrize("operation", ["catalog", "project", "prefer_app", "unknown"])
def test_non_repository_operations_are_rejected(review_task, operation):
    response = token_request(review_task, operation=operation)
    assert response.status_code == 422
    review_task[3].assert_not_called()


@pytest.mark.parametrize("repo", ["repo", "owner/..", "owner/repo?x=1", "owner/repo/other"])
def test_invalid_repository_rejected_before_credentials(review_task, repo):
    response = token_request(review_task, repo=repo, operation="write")
    assert response.status_code == 422
    review_task[3].assert_not_called()


def shipped_worker(review_task, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "worker"))
    from pioneer_worker.config import Config
    from pioneer_worker.worker import Worker

    http, _, registered, _ = review_task
    worker = Worker(
        Config(
            backend_url="ws://testserver",
            guild_id="g-review-token",
            worker_id=registered["id"],
            auth_token=registered["auth_token"],
            max_agents=1,
        )
    )

    async def client(**kwargs):
        return httpx.AsyncClient(
            base_url=worker.cfg.http_url,
            headers={"Authorization": f"Bearer {worker.cfg.auth_token}"},
            transport=httpx.ASGITransport(app=http.app),
        )

    monkeypatch.setattr(worker, "_http", client)
    return worker


@pytest.mark.parametrize("order", [["123", "456"], ["456", "123"]])
async def test_shipped_worker_can_review_the_acting_humans_own_pr_as_app(
    review_task, monkeypatch, order
):
    _, db_url, _, app = review_task
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g-review-token"))
        set_bindings(db, guild, order)
        db.commit()
    worker = shipped_worker(review_task, monkeypatch)
    # The PR author is the task's triggering human; using their OAuth token
    # would make GitHub reject APPROVE/REQUEST_CHANGES as a self-review.
    assert (
        await worker._task_github_token("t-review-token", repo="owner/repo", operation="review")
        == "app-token"
    )
    app.assert_called_once_with("456")
    app.reset_mock()
    assert (
        await worker._task_github_token("t-review-token", repo="owner/repo", operation="write")
        == "gh_tok_fake"
    )
    app.assert_not_called()


@pytest.mark.parametrize("order", [["123", "456"], ["456", "123"]])
async def test_shipped_worker_reads_private_repositories_without_owner_oauth(
    review_task, monkeypatch, order
):
    _, db_url, _, app = review_task
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g-review-token"))
        set_bindings(db, guild, order)
        db.execute(delete(UserSession).where(UserSession.github_user_id == "review-token-owner"))
        db.execute(delete(GithubToken).where(GithubToken.github_user_id == "review-token-owner"))
        db.commit()
    app.side_effect = lambda installation_id: f"app-{installation_id}"
    worker = shipped_worker(review_task, monkeypatch)
    for repo, expected in (("owner/other", "app-123"), ("owner/repo", "app-456")):
        assert await worker._task_github_token(repo=repo, operation="read") == expected
    assert [call.args[0] for call in app.call_args_list] == ["123", "456"]
    assert worker.cfg.github_token is None


def test_task_must_belong_to_guild(review_task):
    response = token_request(review_task, task_id="missing-task", operation="review")
    assert response.status_code == 404
    review_task[3].assert_not_called()


@pytest.mark.parametrize("operation", ["read", "review", "automation_write", "dismiss_review"])
@pytest.mark.parametrize("source", ["grant", "mint"])
@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_credential_http_failure_preserves_status_without_identity_fallback(
    review_task, monkeypatch, operation, source, status
):
    response = httpx.Response(
        status,
        request=httpx.Request("GET", "https://api.github.com/installation/repositories"),
        headers={"X-GitHub-SSO": "required; url=https://github.com/orgs/team/sso"},
        text="credential denied",
    )
    failure = httpx.HTTPStatusError("denied", request=response.request, response=response)
    if source == "grant":
        from unittest.mock import AsyncMock

        monkeypatch.setattr(
            credentials, "resolve_repo_installation", AsyncMock(side_effect=failure)
        )
    else:
        review_task[3].side_effect = failure
    result = token_request(review_task, operation=operation)
    assert result.status_code == status
    assert "access_token" not in result.json()
    if status == 401:
        assert result.json()["detail"]["code"] == "github_reconnect_required"
    elif status == 403:
        assert result.json()["detail"]["code"] == "github_sso_required"
    else:
        assert "credential denied" in result.json()["detail"]


@pytest.mark.parametrize("source", ["grant", "mint"])
def test_credential_network_failure_returns_503_without_identity_fallback(
    review_task, monkeypatch, source
):
    failure = httpx.ConnectError("offline")
    if source == "grant":
        from unittest.mock import AsyncMock

        monkeypatch.setattr(
            credentials, "resolve_repo_installation", AsyncMock(side_effect=failure)
        )
    else:
        review_task[3].side_effect = failure
    result = token_request(review_task, operation="read")
    assert result.status_code == 503
    assert "access_token" not in result.json()


@pytest.mark.parametrize("operation", ["read", "write", "claim", "review", "automation_write"])
def test_missing_acting_task_user_token_never_uses_owner(review_task, operation):
    _, db_url, _, app = review_task
    with _sync_session(db_url) as db:
        db.execute(delete(UserSession).where(UserSession.github_user_id == "review-triggerer"))
        db.execute(delete(GithubToken).where(GithubToken.github_user_id == "review-triggerer"))
        db.commit()
    app.return_value = None
    result = token_request(review_task, operation=operation)
    assert result.status_code == 401
    assert result.json()["detail"]["code"] == "acting_user_token_missing"
    assert "access_token" not in result.json()


def test_missing_acting_member_oauth_token_never_uses_owner(review_task):
    http, db_url, _, app = review_task
    token = make_auth_token(db_url, user_id="member-no-oauth", username="member")
    insert_member(db_url, "g-review-token", "member-no-oauth")
    with _sync_session(db_url) as db:
        db.scalar(
            select(GithubToken).where(GithubToken.github_user_id == "member-no-oauth")
        ).access_token = ""
        db.commit()
    result = http.get(
        "/auth/github/token",
        params={"guild_id": "g-review-token"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert result.status_code == 401
    assert result.json()["detail"]["code"] == "acting_user_token_missing"
    app.assert_not_called()


@pytest.mark.parametrize("configuration", ["no_bindings", "no_repo", "no_token"])
def test_dismiss_review_never_uses_human_when_app_absent(review_task, configuration):
    _, db_url, _, app = review_task
    with _sync_session(db_url) as db:
        if configuration == "no_bindings":
            guild = db.scalar(select(Guild).where(Guild.slug == "g-review-token"))
            set_bindings(db, guild, [])
        elif configuration == "no_repo":
            task = db.get(Task, "t-review-token")
            task.pr_repo = task.issue_repo = None
        db.commit()
    app.return_value = None
    result = token_request(review_task, operation="dismiss_review")
    assert result.status_code == 404
    assert "access_token" not in result.json()
