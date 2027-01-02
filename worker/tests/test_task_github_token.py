"""Dynamic task credentials never fall back; explicitly configured static tokens are supported."""

from unittest.mock import AsyncMock

import httpx
import pytest
from pioneer_worker.config import Config
from pioneer_worker.worker import Worker


@pytest.fixture
def token_worker(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ambient-gh-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-github-secret")
    worker = Worker(
        Config(
            backend_url="ws://backend.test",
            guild_id="guild",
            worker_id="w-test",
            auth_token="worker-token",
            max_agents=1,
        )
    )
    return worker


def _mock_backend(worker, monkeypatch, handler):
    client = httpx.AsyncClient(
        base_url=worker.cfg.http_url,
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(worker, "_http", AsyncMock(return_value=client))


@pytest.mark.parametrize("operation", ["read", "review", "write"])
@pytest.mark.parametrize("task_id", ["t-test", None])
async def test_task_github_token_uses_backend_selection(
    token_worker, monkeypatch, operation, task_id
):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200, json={"access_token": "selected-secret", "username": "selected-user"}
        )

    _mock_backend(token_worker, monkeypatch, respond)
    token = await token_worker._task_github_token(task_id, repo="owner/repo", operation=operation)

    assert token == "selected-secret"
    assert len(requests) == 1
    assert requests[0].url.path == "/auth/github/token"
    assert dict(requests[0].url.params) == {
        "guild_id": "guild",
        "repo": "owner/repo",
        "operation": operation,
        **({"task_id": task_id} if task_id else {}),
    }
    token_worker._http.assert_awaited_once_with(authed=True)
    assert token_worker.cfg.github_token is None


@pytest.mark.parametrize("operation", ["read", "review", "write"])
@pytest.mark.parametrize("task_id", ["t-test", None])
async def test_task_github_token_uses_explicit_static_configuration(
    token_worker, monkeypatch, operation, task_id
):
    token_worker.cfg.github_token = "configured-secret"
    monkeypatch.setattr(token_worker, "_http", AsyncMock())

    assert (
        await token_worker._task_github_token(task_id, repo="owner/repo", operation=operation)
        == "configured-secret"
    )
    token_worker._http.assert_not_awaited()


@pytest.mark.parametrize("operation", ["read", "review", "write"])
@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 503])
async def test_task_github_token_preserves_http_failure(
    token_worker, monkeypatch, operation, status
):
    response = httpx.Response(status, json={"detail": "denied"}, headers={"Retry-After": "60"})
    requests = []

    def respond(request):
        requests.append(request)
        return response

    _mock_backend(token_worker, monkeypatch, respond)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await token_worker._task_github_token("t-test", repo="owner/repo", operation=operation)

    assert caught.value.response is response
    assert caught.value.request is requests[0]
    assert caught.value.response.status_code == status
    assert caught.value.response.headers["Retry-After"] == "60"
    assert len(requests) == 1
    token_worker._http.assert_awaited_once_with(authed=True)


@pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.ReadTimeout, RuntimeError])
async def test_task_github_token_preserves_original_exception(
    token_worker, monkeypatch, error_type
):
    error = error_type("backend unavailable")
    requests = []

    def respond(request):
        requests.append(request)
        raise error

    _mock_backend(token_worker, monkeypatch, respond)
    with pytest.raises(error_type) as caught:
        await token_worker._task_github_token("t-test", repo="owner/repo", operation="write")

    assert caught.value is error
    assert len(requests) == 1
    token_worker._http.assert_awaited_once_with(authed=True)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"access_token": None},
        {"access_token": ""},
        {"access_token": "  "},
        {"access_token": 123},
    ],
)
async def test_task_github_token_rejects_missing_or_invalid_token(token_worker, monkeypatch, body):
    _mock_backend(token_worker, monkeypatch, lambda request: httpx.Response(200, json=body))
    with pytest.raises(ValueError, match="Backend did not return a GitHub access token"):
        await token_worker._task_github_token("t-test", repo="owner/repo", operation="write")
    token_worker._http.assert_awaited_once_with(authed=True)


@pytest.mark.parametrize("username", [None, "", "  ", 123])
async def test_task_github_token_rejects_missing_identity(token_worker, monkeypatch, username):
    _mock_backend(
        token_worker,
        monkeypatch,
        lambda request: httpx.Response(
            200, json={"access_token": "valid-secret", "username": username}
        ),
    )
    with pytest.raises(ValueError, match="credential identity"):
        await token_worker._task_github_token("t-test", repo="owner/repo", operation="read")
    assert token_worker._github_principals == {}


async def test_task_github_token_rejects_invalid_json(token_worker, monkeypatch):
    _mock_backend(token_worker, monkeypatch, lambda request: httpx.Response(200, text="not JSON"))
    with pytest.raises(ValueError):
        await token_worker._task_github_token("t-test", repo="owner/repo", operation="write")
    token_worker._http.assert_awaited_once_with(authed=True)
