"""Shipped worker boundaries request credentials for the target and operation (#1881)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pioneer_worker import git_ops, github_pr, publish, repo_setup
from pioneer_worker.config import Config
from pioneer_worker.runner_types import RunResult, StopReason
from pioneer_worker.task_worktree import AcquireResult, WorktreeEntry
from pioneer_worker.worker import Worker


@pytest.fixture(params=["app", "mixed"])
def credential_worker(tmp_path, monkeypatch, request):
    worker = Worker(
        Config(
            backend_url="ws://backend.test",
            guild_id="guild",
            worker_id="w-test",
            auth_token="worker-token",
            max_agents=1,
            repos=["first/private", "second/private"],
            repos_dir=str(tmp_path / "repos"),
            work_dir=str(tmp_path / "work"),
        )
    )
    worker._send = AsyncMock()
    requests = []
    read_tokens = {
        repo: f"app-{repo}" if request.param == "app" or repo == "first/private" else "human-token"
        for repo in worker.cfg.repos
    }

    def credential_request(request):
        assert request.url.path == "/auth/github/token"
        assert request.headers["Authorization"] == "Bearer worker-token"
        params = dict(request.url.params)
        requests.append(params)
        repo, operation = params.get("repo"), params.get("operation")
        if repo in worker.cfg.repos and operation in ("read", "review"):
            return httpx.Response(
                200, json={"access_token": read_tokens[repo], "username": "app[bot]"}
            )
        return httpx.Response(200, json={"access_token": "human-token", "username": "pr-author"})

    def client(**kwargs):
        return httpx.AsyncClient(
            base_url=worker.cfg.http_url,
            headers={"Authorization": "Bearer worker-token"},
            transport=httpx.MockTransport(credential_request),
        )

    monkeypatch.setattr(worker, "_http", AsyncMock(side_effect=client))
    return worker, requests, read_tokens


@pytest.mark.parametrize(
    ("phase", "deny_final_write"),
    [(phase, False) for phase in ("review", "execute", "plan", "followup")]
    + [(phase, True) for phase in ("execute", "followup")],
)
async def test_task_runner_and_git_use_operation_specific_credentials(
    credential_worker, tmp_path, monkeypatch, phase, deny_final_write
):
    worker, requests, read_tokens = credential_worker
    monkeypatch.setattr(worker, "_task_commit_identity", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(worker, "_report_usage", AsyncMock())
    monkeypatch.setattr(publish, "check_access", AsyncMock())
    monkeypatch.setattr(repo_setup, "install_mise", AsyncMock(return_value=True))
    monkeypatch.setattr(
        repo_setup,
        "toolchain_env",
        AsyncMock(return_value={"GH_TOKEN": "human-token", "GITHUB_TOKEN": "human-token"}),
    )
    monkeypatch.setattr(
        repo_setup, "fetch_setup_config", AsyncMock(return_value=repo_setup.SetupConfig())
    )
    ensured = {}

    async def ensure_repo(_, repo, token, *, expected_repo):
        assert expected_repo == repo
        ensured[repo] = await token()
        return str(tmp_path / repo)

    ensure = AsyncMock(side_effect=ensure_repo)
    monkeypatch.setattr(git_ops, "ensure_repo", ensure)
    branch_tokens = []

    async def head_branch(repo, number, token):
        branch_tokens.append(await token())
        return "feature/pr"

    branch = AsyncMock(side_effect=head_branch)
    monkeypatch.setattr(git_ops, "get_pr_head_branch", branch)
    entries = [
        WorktreeEntry(repo, str(tmp_path / repo), str(tmp_path / "work" / repo))
        for repo in worker.cfg.repos
    ]
    for entry in entries:
        (tmp_path / "work" / entry.repo_full).mkdir(parents=True)
    # The review's primary checkout is the PR repository, not a supporting repository.
    primary = entries[1].wt_path if phase == "review" else entries[0].wt_path
    acquired_tokens = {}

    async def acquire_worktrees(*args, **kwargs):
        for repo in worker.cfg.repos:
            acquired_tokens[repo] = await kwargs["credential_provider"](repo)
        return AcquireResult(entries, primary, [])

    acquire = AsyncMock(side_effect=acquire_worktrees)
    monkeypatch.setattr(worker.worktrees, "acquire", acquire)
    pushed_tokens = {}

    async def push_branch(**kwargs):
        pushed_tokens[kwargs["worktree_path"]] = await kwargs["token"]()
        return "pushed"

    push = AsyncMock(side_effect=push_branch)
    monkeypatch.setattr(github_pr, "push_branch", push)
    found_tokens = []

    async def find_existing_pr(**kwargs):
        repo = next(
            entry.repo_full for entry in entries if entry.wt_path == kwargs["worktree_path"]
        )
        found_tokens.append(await kwargs["credential_provider"](repo, "read"))
        return "https://github.com/second/private/pull/7"

    monkeypatch.setattr(github_pr, "find_existing_pr", AsyncMock(side_effect=find_existing_pr))
    monkeypatch.setattr(git_ops, "run_git", AsyncMock(return_value=(0, "", "")))

    async def run(request):
        token = request.env["GH_TOKEN"]
        assert request.env["GITHUB_TOKEN"] == token
        # GitHub rejects APPROVE/REQUEST_CHANGES by the PR's own author.
        if phase == "review":
            assert token == read_tokens["second/private"]
        else:
            assert token == "human-token", "Writes must remain attributed to the acting human"
        return RunResult(True, StopReason.SUCCESS)

    runner = AsyncMock(side_effect=run)
    worker._runners["claude"] = SimpleNamespace(run=runner)
    denial = httpx.Response(403, json={"detail": "write denied"})
    if deny_final_write:
        monkeypatch.setenv("GH_TOKEN", "ambient-secret")
        monkeypatch.setenv("GITHUB_TOKEN", "ambient-secret")
        original_http = worker._http

        def deny(request):
            requests.append(dict(request.url.params))
            return denial

        async def client(**kwargs):
            if runner.await_count:
                return httpx.AsyncClient(
                    base_url=worker.cfg.http_url, transport=httpx.MockTransport(deny)
                )
            return await original_http(**kwargs)

        monkeypatch.setattr(worker, "_http", client)

    task = {
        "id": "t-test",
        "phase": phase,
        "description": "Act on the PR",
        "tool": "claude",
        "pr_repo": "second/private",
        "pr_number": 7,
        "issue_repo": "first/private",
        "issue_number": 1,
        "followup_branch": "feature/pr" if phase == "followup" else "",
    }
    if deny_final_write:
        open_pr = AsyncMock()
        monkeypatch.setattr(github_pr, "open_pr", open_pr)
        with pytest.raises(httpx.HTTPStatusError) as caught:
            await worker._execute_task(task, worker.agents[0])
        assert caught.value.response is denial
        runner.assert_awaited_once()
        push.assert_awaited_once()
        assert pushed_tokens == {}  # Denial occurs inside the deferred network operation.
        github_pr.find_existing_pr.assert_not_awaited()
        open_pr.assert_not_awaited()
        assert sum(p["operation"] == "write" for p in requests) == 2  # Initial + denied refresh.
        return
    await worker._execute_task(task, worker.agents[0])

    runner.assert_awaited_once()
    assert ensured == read_tokens
    assert acquired_tokens == read_tokens
    if branch.await_count:
        assert branch_tokens == [read_tokens["second/private"]]
    if phase == "review":
        push.assert_not_awaited()
        assert any(
            p.get("operation") == "review" and p.get("repo") == "second/private" for p in requests
        )
        assert not any(p.get("operation") == "write" for p in requests)
    else:
        assert pushed_tokens == {entry.wt_path: "human-token" for entry in entries}
        assert found_tokens == [read_tokens[entries[0].repo_full]]
        assert any(p.get("operation") == "write" for p in requests)
    assert all(
        p.get("operation") in ("read", "review", "write") and p.get("repo") for p in requests
    )
    assert all(p.get("task_id") == "t-test" for p in requests)


async def test_startup_clone_requests_each_repository_read_credential(
    credential_worker, monkeypatch
):
    worker, requests, read_tokens = credential_worker
    for name in (
        "_register",
        "_fetch_guild_env_vars",
        "_refresh_github_repos",
        "_check_gh_auth",
        "_ensure_tools_installed",
        "_check_codex_doctor",
        "_detect_available_tools",
        "_listen",
    ):
        monkeypatch.setattr(worker, name, AsyncMock())
    for name in ("_install_signal_handlers", "_start_control_api", "_apply_local_env_overrides"):
        monkeypatch.setattr(worker, name, Mock())
    monkeypatch.setattr(worker.ws, "connect", AsyncMock())
    ensured = {}

    async def ensure_repo(_, repo, token, *, expected_repo):
        assert expected_repo == repo
        await asyncio.sleep(0)
        ensured[repo] = await token()

    ensure = AsyncMock(side_effect=ensure_repo)
    monkeypatch.setattr(git_ops, "ensure_repo", ensure)

    class StartupCloned(Exception):
        pass

    monkeypatch.setattr(worker, "_initial_worktree_sweep", AsyncMock(side_effect=StartupCloned))
    with pytest.raises(StartupCloned):
        await worker.run()
    assert ensured == read_tokens
    assert worker.cfg.github_token is None
    assert requests == [
        {"guild_id": "guild", "repo": repo, "operation": "read"} for repo in worker.cfg.repos
    ]


async def test_idle_pull_requests_each_repository_read_credential(credential_worker, monkeypatch):
    worker, requests, read_tokens = credential_worker
    worker._last_repo_refresh = asyncio.get_running_loop().time()
    pulled_tokens = []

    async def pull_repos(_, repos, token, emit, *, expected_repo):
        assert repos == [expected_repo]
        pulled_tokens.append((repos, await token()))

    pulls = AsyncMock(side_effect=pull_repos)
    monkeypatch.setattr(git_ops, "pull_repos", pulls)

    async def tick(coro, *, timeout):
        coro.close()
        worker._shutdown_event.set()
        raise TimeoutError

    monkeypatch.setattr(asyncio, "wait_for", tick)
    await worker._idle_puller()
    assert pulled_tokens == [([repo], read_tokens[repo]) for repo in worker.cfg.repos]
    assert worker.cfg.github_token is None
    assert requests == [
        {"guild_id": "guild", "repo": repo, "operation": "read"} for repo in worker.cfg.repos
    ]
