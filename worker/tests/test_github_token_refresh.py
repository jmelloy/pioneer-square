"""Dynamic GitHub credentials are acquired per network operation, never cached globally."""

from __future__ import annotations

import asyncio
import logging
import os
from collections import Counter
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
from pioneer_worker import git_ops
from pioneer_worker.config import Config
from pioneer_worker.worker import Worker


def _make_worker() -> Worker:
    return Worker(
        Config(
            backend_url="ws://backend.test",
            guild_id="test-guild",
            worker_id="w-test01",
            auth_token="tok-worker",
            max_agents=2,
        )
    )


def _mock_backend(worker, monkeypatch, handler):
    def client(**kwargs):
        return httpx.AsyncClient(
            base_url=worker.cfg.http_url,
            transport=httpx.MockTransport(handler),
        )

    monkeypatch.setattr(worker, "_http", AsyncMock(side_effect=client))


async def test_network_operations_refresh_same_repository_credentials(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ambient-gh-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-github-secret")
    worker = _make_worker()
    requests = []

    def respond(request):
        requests.append(dict(request.url.params))
        return httpx.Response(
            200, json={"access_token": f"fresh-{len(requests)}", "username": "app[bot]"}
        )

    _mock_backend(worker, monkeypatch, respond)
    process = AsyncMock(returncode=0)
    process.communicate.return_value = (b"", b"")
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    credentials = partial(worker._task_github_token, "t-test", repo="owner/repo", operation="read")
    for _ in range(2):
        await git_ops.run_git(["fetch", "origin"], cwd="/repo", token=credentials)

    assert (
        requests
        == [
            {
                "guild_id": "test-guild",
                "task_id": "t-test",
                "repo": "owner/repo",
                "operation": "read",
            }
        ]
        * 2
    )
    assert [call.kwargs["env"]["GIT_CONFIG_VALUE_0"] for call in spawn.await_args_list] == [
        git_ops._auth_env(token)["GIT_CONFIG_VALUE_0"] for token in ("fresh-1", "fresh-2")
    ]
    assert worker.cfg.github_token is None
    assert os.environ["GH_TOKEN"] == "ambient-gh-secret"
    assert os.environ["GITHUB_TOKEN"] == "ambient-github-secret"


async def test_concurrent_tasks_keep_repository_and_operation_credentials_scoped(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ambient-gh-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-github-secret")
    worker = _make_worker()
    counts = Counter()
    targets = [
        (task, repo, operation)
        for task in ("t-one", "t-two")
        for repo in ("first/private", "second/private")
        for operation in ("read", "review", "write")
    ]

    async def respond(request):
        params = request.url.params
        key = (params["task_id"], params["repo"], params["operation"])
        counts[key] += 1
        token = f"{'-'.join(key)}-{counts[key]}"
        await asyncio.sleep(0)
        return httpx.Response(
            200, json={"access_token": token, "username": "-".join(key).replace("/", "-")}
        )

    _mock_backend(worker, monkeypatch, respond)
    for generation in (1, 2):
        tokens = await asyncio.gather(
            *(
                worker._task_github_token(task, repo=repo, operation=operation)
                for task, repo, operation in targets
            )
        )
        assert tokens == [f"{'-'.join(key)}-{generation}" for key in targets]
    assert counts == Counter({target: 2 for target in targets})
    assert worker.cfg.github_token is None
    assert os.environ["GH_TOKEN"] == "ambient-gh-secret"
    assert os.environ["GITHUB_TOKEN"] == "ambient-github-secret"


async def test_failed_refresh_does_not_reuse_previous_or_ambient_credentials(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ambient-gh-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-github-secret")
    worker = _make_worker()
    count = 0

    def respond(request):
        nonlocal count
        count += 1
        return (
            httpx.Response(200, json={"access_token": "previous-secret", "username": "app[bot]"})
            if count == 1
            else httpx.Response(403)
        )

    _mock_backend(worker, monkeypatch, respond)
    credentials = partial(worker._task_github_token, "t-test", repo="owner/repo", operation="write")
    assert await credentials() == "previous-secret"
    with pytest.raises(httpx.HTTPStatusError):
        await credentials()
    assert count == 2
    assert worker.cfg.github_token is None


@pytest.mark.parametrize("operation", ["read", "review", "write"])
@pytest.mark.parametrize("runner", [git_ops.run_git, git_ops.run_gh])
@pytest.mark.parametrize(
    ("selected", "replacement"),
    [("app[bot]", "human"), ("human", "another-human"), ("human", "app[bot]")],
)
async def test_principal_change_does_not_launch_second_network_operation(
    monkeypatch, operation, runner, selected, replacement
):
    monkeypatch.setenv("GH_TOKEN", "ambient-secret")
    worker = _make_worker()
    requests = []

    def respond(request):
        requests.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "access_token": f"token-{len(requests)}",
                "username": selected if len(requests) == 1 else replacement,
            },
        )

    _mock_backend(worker, monkeypatch, respond)
    process = AsyncMock(returncode=0)
    process.communicate.return_value = (b"", b"")
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    credentials = partial(
        worker._task_github_token, "t-test", repo="owner/repo", operation=operation
    )
    args = ["fetch", "origin"] if runner is git_ops.run_git else ["api", "repos/owner/repo"]

    await runner(args, token=credentials)
    with pytest.raises(ValueError, match="identity changed"):
        await runner(args, token=credentials)

    assert len(requests) == 2
    assert requests[0] == requests[1]
    spawn.assert_awaited_once()
    assert worker._github_principals[("t-test", "owner/repo", operation)] == selected.casefold()


@pytest.mark.parametrize("outcome", ["success", "unavailable", "network"])
async def test_task_token_trace_does_not_log_secrets(outcome, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="pioneer_worker.worker")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-secret")
    worker = _make_worker()

    def respond(request):
        if outcome == "network":
            raise RuntimeError("secret-error-details")
        return httpx.Response(
            200 if outcome == "success" else 503,
            json={"access_token": "app-secret", "username": "pioneer-square[bot]"},
        )

    _mock_backend(worker, monkeypatch, respond)
    if outcome == "success":
        assert (
            await worker._task_github_token("t-review", repo="owner/repo", operation="review")
            == "app-secret"
        )
        assert "Task t-review GitHub credentials received" in caplog.text
        assert "username=pioneer-square[bot] token_present=True" in caplog.text
    else:
        error = RuntimeError if outcome == "network" else httpx.HTTPStatusError
        with pytest.raises(error):
            await worker._task_github_token("t-review", repo="owner/repo", operation="review")
    assert "using worker GitHub credential fallback" not in caplog.text
    for secret in ("app-secret", "ambient-secret", "secret-error-details"):
        assert secret not in caplog.text
