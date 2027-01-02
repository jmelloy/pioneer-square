"""Deferred credentials are resolved at each git/gh network boundary (#1883)."""

import base64
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pioneer_worker import git_ops
from pioneer_worker.task_worktree import WorktreeEntry

from .test_task_worktree import _clone, _git, _init_origin, _tw


class _Proc:
    returncode = 0

    def __init__(self, stdout=b""):
        self.stdout = stdout

    async def communicate(self):
        return self.stdout, b""


def _git_token(env):
    header = env["GIT_CONFIG_VALUE_0"].removeprefix("Authorization: Basic ")
    return base64.b64decode(header).decode().removeprefix("x-access-token:")


@pytest.mark.parametrize("runner", [git_ops.run_git, git_ops.run_gh])
async def test_subprocess_resolves_provider_immediately_on_every_call(monkeypatch, runner):
    events = []
    provider = AsyncMock(side_effect=["first-token", "refreshed-token"])
    logged = []

    async def credential():
        events.append("resolve")
        return await provider()

    async def execute(*args, **kwargs):
        env = kwargs["env"]
        token = _git_token(env) if args[0] == "git" else env["GH_TOKEN"]
        if args[0] == "gh":
            assert env["GITHUB_TOKEN"] == token
        assert token not in args
        events.append(token)
        return _Proc()

    monkeypatch.setenv("GH_TOKEN", "ambient-token")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token")
    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", execute)
    monkeypatch.setattr(git_ops, "log_gh", lambda *args: logged.append(args[2]))
    for _ in range(2):
        assert await runner(["fetch"], token=credential) == (0, "", "")
    assert events == ["resolve", "first-token", "resolve", "refreshed-token"]
    assert logged == (["first-token", "refreshed-token"] if runner is git_ops.run_gh else [])


@pytest.mark.parametrize("runner", [git_ops.run_git, git_ops.run_gh])
@pytest.mark.parametrize("failure", [RuntimeError("denied"), "", None])
async def test_provider_failure_never_launches_with_ambient_credentials(
    monkeypatch, runner, failure
):
    provider = AsyncMock()
    if isinstance(failure, Exception):
        provider.side_effect = failure
    else:
        provider.return_value = failure
    execute = AsyncMock()
    monkeypatch.setenv("GH_TOKEN", "ambient-token")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token")
    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", execute)
    with pytest.raises((RuntimeError, ValueError)):
        await runner(["fetch"], token=provider)
    provider.assert_awaited_once_with()
    execute.assert_not_awaited()


async def test_pr_checkout_refreshes_between_git_fetch_and_gh_checkout(tmp_path, monkeypatch):
    provider = AsyncMock(side_effect=["fetch-token", "checkout-token"])
    commands = []

    async def execute(*args, **kwargs):
        commands.append((args[:2], kwargs["env"]))
        return _Proc()

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", execute)
    assert await git_ops.checkout_pr_worktree(
        str(tmp_path), str(tmp_path / "review"), 42, "owner/repo", provider
    )
    assert [command for command, _ in commands] == [
        ("git", "fetch"),
        ("git", "worktree"),
        ("gh", "pr"),
    ]
    assert _git_token(commands[0][1]) == "fetch-token"
    local_credentials_unchanged = all(
        commands[1][1].get(key) == os.environ.get(key)
        for key in ("GIT_CONFIG_COUNT", "GH_TOKEN", "GITHUB_TOKEN")
    )
    assert local_credentials_unchanged
    assert commands[2][1]["GH_TOKEN"] == "checkout-token"
    assert provider.await_count == 2


@pytest.fixture
def repos(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    result = []
    for owner in ("first", "second"):
        origin = tmp_path / "origins" / owner
        _init_origin(origin)
        clone = tmp_path / "cache" / owner / "private"
        _clone(origin, clone)
        result.append((f"{owner}/private", str(clone)))
    return result


@pytest.fixture
async def github_transport(repos, monkeypatch):
    """Keep validation real, but route only network subprocesses to local origins."""
    rewrites = []
    for repo, path in repos:
        rc, origin, _ = await git_ops.run_git(["remote", "get-url", "origin"], cwd=path)
        assert rc == 0
        canonical = f"https://github.com/{repo}.git"
        rewrites.append((origin.strip(), canonical))
        _git(["remote", "set-url", "origin", canonical], cwd=path)
    execute = git_ops.asyncio.create_subprocess_exec

    async def local_network(*args, **kwargs):
        if args[:2] in (("git", "fetch"), ("git", "ls-remote")) and "--get-url" not in args:
            env = dict(kwargs["env"] or os.environ)
            count = int(env.get("GIT_CONFIG_COUNT", "0"))
            for local, canonical in rewrites:
                env[f"GIT_CONFIG_KEY_{count}"] = f"url.{local}.insteadOf"
                env[f"GIT_CONFIG_VALUE_{count}"] = canonical
                count += 1
            env["GIT_CONFIG_COUNT"] = str(count)
            kwargs["env"] = env
        return await execute(*args, **kwargs)

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", local_network)


async def test_acquire_refreshes_each_repo_through_attach_probe_and_create(
    tmp_path, repos, monkeypatch, github_transport
):
    requested = []
    network_tokens = []
    execute = git_ops.asyncio.create_subprocess_exec

    async def credential(repo):
        requested.append(repo)
        return f"{repo}-{len(requested)}"

    async def record(*args, **kwargs):
        if args[:2] in (("git", "fetch"), ("git", "ls-remote")):
            network_tokens.append(_git_token(kwargs["env"]))
        return await execute(*args, **kwargs)

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", record)
    tw = _tw(tmp_path)
    for _ in range(2):
        result = await tw.acquire(
            "t-refresh",
            repos,
            mode="followup",
            branch="feature/not-published",
            token="wrong-static-token",
            repo_tokens={},
            credential_provider=credential,
        )
        assert result.failed == []
        assert len(result.entries) == 2
    # First acquire: missing-branch fetch, ls-remote confirmation, fresh fetch per repo.
    # Second acquire: retained worktree refresh, keeping each local-only branch intact.
    assert requested == [repos[0][0]] * 3 + [repos[1][0]] * 3 + [repo for repo, _ in repos]
    assert network_tokens == [f"{repo}-{i}" for i, repo in enumerate(requested, start=1)]


async def test_acquire_provider_denial_keeps_retained_worktree(
    tmp_path, repos, monkeypatch, github_transport
):
    tw = _tw(tmp_path)
    first = await tw.acquire("t-denied", repos, mode="fresh", branch="feature/task")
    provider = AsyncMock(side_effect=RuntimeError("denied"))
    execute = git_ops.asyncio.create_subprocess_exec
    network = []

    async def record(*args, **kwargs):
        if args[:2] in (("git", "fetch"), ("git", "ls-remote"), ("git", "reset")):
            network.append(args)
        return await execute(*args, **kwargs)

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", record)
    with pytest.raises(RuntimeError, match="denied"):
        await tw.acquire(
            "t-denied", repos, mode="followup", branch="feature/task", credential_provider=provider
        )
    provider.assert_awaited_once_with(repos[0][0])
    assert network == []
    assert "t-denied" in tw
    assert all(Path(entry.wt_path).exists() for entry in first.entries)


@pytest.mark.parametrize(
    "remote",
    ["https://github.com/{repo}.git", "git@github.com:{repo}.git", "ssh://git@github.com/{repo}"],
)
@pytest.mark.parametrize("deny_second", [False, True])
async def test_finalize_uses_each_actual_remote_and_retains_all_on_denial(
    tmp_path, repos, monkeypatch, remote, deny_second
):
    tw = _tw(tmp_path)
    acquired = await tw.acquire("t-final", repos, mode="fresh", branch="feature/task")
    local_origins = {}
    actual_repos = []
    for index, entry in enumerate(acquired.entries):
        _git(["push", "origin", "HEAD:refs/heads/feature/task"], cwd=entry.wt_path)
        rc, origin, _ = await git_ops.run_git(["remote", "get-url", "origin"], cwd=entry.wt_path)
        assert rc == 0
        local_origins[entry.wt_path] = origin.strip()
        # The URL, not the acquired repo name or checkout basename, controls auth.
        actual = f"actual-{index}/renamed"
        actual_repos.append(actual)
        _git(["remote", "set-url", "origin", remote.format(repo=actual)], cwd=entry.wt_path)

    requested = []
    network_tokens = []
    execute = git_ops.asyncio.create_subprocess_exec

    async def credential(repo):
        requested.append(repo)
        if deny_second and repo == actual_repos[1]:
            raise RuntimeError("denied")
        return f"token-{repo}"

    async def local_network(*args, **kwargs):
        if args[:2] == ("git", "ls-remote") and "--get-url" not in args:
            network_tokens.append(_git_token(kwargs["env"]))
            expected_repo = actual_repos[len(network_tokens) - 1]
            assert args[4] == f"https://github.com/{expected_repo}.git"
            args = (*args[:4], local_origins[kwargs["cwd"]], *args[5:])
        return await execute(*args, **kwargs)

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", local_network)
    assert (
        await tw.finalize(
            "t-final",
            branch="feature/task",
            token="wrong-static-token",
            credential_provider=credential,
        )
        is not deny_second
    )
    assert requested == actual_repos
    assert network_tokens == [f"token-{repo}" for repo in actual_repos[: 1 if deny_second else 2]]
    assert ("t-final" in tw) is deny_second
    assert all(Path(entry.wt_path).exists() is deny_second for entry in acquired.entries)


@pytest.mark.parametrize(
    "origin",
    [
        "https://github.com.evil.test/owner/repo.git",
        "https://evil.test/github.com/owner/repo.git",
        "https://github.com/owner/repo.git?redirect=evil",
        "https://github.com/owner/repo/extra",
        "https://token@github.com/owner/repo.git",
        "git@github.com:owner/../repo.git",
        "/local/repo",
        "",
    ],
)
async def test_finalize_unknown_remote_keeps_recovery_without_requesting_token(
    tmp_path, monkeypatch, origin
):
    tw = _tw(tmp_path)
    wt = tmp_path / "retained"
    wt.mkdir()
    tw._register("t-unknown", [WorktreeEntry("owner/repo", str(tmp_path), str(wt))])
    commands = []

    async def execute(*args, **kwargs):
        commands.append(args)
        assert args[:2] in (("git", "status"), ("git", "remote"))
        return _Proc(origin.encode() if args[1] == "remote" else b"")

    provider = AsyncMock(return_value="must-not-be-used")
    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", execute)
    assert not await tw.finalize("t-unknown", branch="feature/task", credential_provider=provider)
    assert len(commands) == 2
    provider.assert_not_awaited()
    assert "t-unknown" in tw
    assert wt.exists()
