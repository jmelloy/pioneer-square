"""Denied task credentials stop the worker before git or runner writes (#1884)."""

from unittest.mock import AsyncMock

import httpx
import pytest
from pioneer_worker import git_ops, github_pr
from pioneer_worker.config import Config
from pioneer_worker.worker import _SHUTDOWN_SENTINEL, Worker


@pytest.mark.parametrize("phase", ["execute", "review"])
@pytest.mark.parametrize(
    "detail",
    [
        {"code": "acting_user_token_missing", "message": "Reconnect GitHub ghp_secret"},
        {"code": "repository_grant_denied", "message": "Repository access denied ghp_secret"},
        "SSO authorization required ghp_secret",
    ],
)
async def test_agent_loop_fails_denied_task_without_retry(
    tmp_path, monkeypatch, caplog, phase, detail
):
    worker = Worker(
        Config(
            backend_url="ws://backend.test",
            guild_id="guild",
            worker_id="w-test",
            auth_token="worker-token",
            github_token="configured-secret",
            repos=["owner/repo"],
            work_dir=str(tmp_path),
            max_agents=1,
        )
    )
    monkeypatch.setenv("GH_TOKEN", "ambient-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-secret")
    worker._send = AsyncMock()
    worker._task_update = AsyncMock()
    requests = []

    def deny(request):
        requests.append(request)
        return httpx.Response(403, json={"detail": detail, "access_token": "body-secret"})

    client = httpx.AsyncClient(base_url=worker.cfg.http_url, transport=httpx.MockTransport(deny))
    monkeypatch.setattr(worker, "_http", AsyncMock(return_value=client))
    ensure = AsyncMock()
    push = AsyncMock()
    open_pr = AsyncMock()
    monkeypatch.setattr(git_ops, "ensure_repo", ensure)
    monkeypatch.setattr(github_pr, "push_branch", push)
    monkeypatch.setattr(github_pr, "open_pr", open_pr)
    runner = AsyncMock()
    monkeypatch.setattr(worker._runners["claude"], "run", runner)
    await worker.task_queue.put(
        {
            "id": "t-denied",
            "description": "Act on the PR",
            "phase": phase,
            "pr_repo": "owner/repo",
            "pr_number": 7,
            "create_pr": True,
        }
    )
    await worker.task_queue.put(_SHUTDOWN_SENTINEL)

    await worker._agent_loop(worker.agents[0])

    assert len(requests) == 1
    assert requests[0].url.params["operation"] == ("review" if phase == "review" else "write")
    ensure.assert_not_awaited()
    runner.assert_not_awaited()
    push.assert_not_awaited()
    open_pr.assert_not_awaited()
    assert worker._task_update.await_args.kwargs["state"] == "failed"
    summary = worker._task_update.await_args.kwargs["lastText"]
    reason = detail["code"] if isinstance(detail, dict) else "SSO authorization required"
    assert reason in summary
    assert reason in caplog.text
    output = str(worker._send.await_args_list) + caplog.text + summary
    for secret in ("ghp_secret", "body-secret", "configured-secret", "ambient-secret"):
        assert secret not in output
    assert "[redacted]" in summary
    assert worker.agents[0].current_task_id is None
    states = [
        call.args[0]["state"]
        for call in worker._send.await_args_list
        if call.args[0].get("type") == "agent-state"
    ]
    assert states[-3:] == ["error", "idle", "offline"]
