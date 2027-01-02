"""Repository credentials must not follow a mutable or rewritten Git origin."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pioneer_worker import git_ops

from .test_git_operation_credentials import _Proc, github_transport, repos
from .test_task_worktree import _git, _tw


@pytest.fixture
def no_network(monkeypatch):
    execute = git_ops.asyncio.create_subprocess_exec
    network = []

    async def local_only(*args, **kwargs):
        if args[0] == "gh" or (
            args[:2] in (("git", "fetch"), ("git", "clone"), ("git", "ls-remote"))
            and "--get-url" not in args
        ):
            network.append(args)
            raise AssertionError("unexpected network subprocess")
        return await execute(*args, **kwargs)

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", local_only)
    return network


@pytest.mark.parametrize("operation", ["ensure", "idle", "create", "attach", "checkout"])
@pytest.mark.parametrize("rewritten", [False, True])
@pytest.mark.parametrize("static_token", [False, True])
async def test_helpers_reject_changed_effective_origin_before_credentials(
    tmp_path, repos, no_network, operation, rewritten, static_token
):
    repo, path = repos[0]
    canonical = f"https://github.com/{repo}.git"
    changed = "https://github.com/second/private.git"
    _git(["remote", "set-url", "origin", canonical if rewritten else changed], cwd=path)
    if rewritten:
        _git(["config", f"url.{changed}.insteadOf", canonical], cwd=path)
    provider = AsyncMock(return_value="first-repository-token")
    token = "explicit-static-token" if static_token else provider
    worktree = str(tmp_path / "new-worktree")
    cache = str(Path(path).parent.parent)
    with pytest.raises(ValueError, match="destination does not match"):
        if operation == "ensure":
            await git_ops.ensure_repo(cache, repo, token, expected_repo=repo)
        elif operation == "idle":
            await git_ops.pull_repos(cache, [repo], token, AsyncMock(), expected_repo=repo)
        elif operation == "create":
            await git_ops.create_worktree(path, worktree, "feature/task", token, expected_repo=repo)
        elif operation == "attach":
            await git_ops.attach_worktree(path, worktree, "feature/task", token, expected_repo=repo)
        else:
            await git_ops.checkout_pr_worktree(path, worktree, 42, repo, token, expected_repo=repo)
    provider.assert_not_awaited()
    assert no_network == []
    assert not Path(worktree).exists()


@pytest.mark.parametrize("runner", [git_ops.run_git, git_ops.run_gh])
async def test_destination_is_rechecked_after_awaiting_provider(repos, no_network, runner):
    repo, path = repos[0]
    _git(["remote", "set-url", "origin", f"https://github.com/{repo}.git"], cwd=path)

    async def credential():
        _git(["remote", "set-url", "origin", "https://github.com/second/private.git"], cwd=path)
        return "first-repository-token"

    provider = AsyncMock(side_effect=credential)
    command = ["fetch", "origin"] if runner is git_ops.run_git else ["pr", "checkout", "42"]
    with pytest.raises(ValueError, match="destination does not match"):
        await runner(command, cwd=path, token=provider, expected_repo=repo)
    provider.assert_awaited_once_with()
    assert no_network == []


@pytest.mark.parametrize("before_provider", [False, True])
async def test_clone_rejects_effective_url_rewrite(
    tmp_path, monkeypatch, no_network, before_provider
):
    config = str(tmp_path / "gitconfig")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", config)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def rewrite():
        _git(
            [
                "config",
                "--file",
                config,
                "url.https://github.com/second/private.git.insteadOf",
                "https://github.com/first/private.git",
            ],
            cwd=str(tmp_path),
        )

    async def credential():
        if not before_provider:
            rewrite()
        return "first-repository-token"

    if before_provider:
        rewrite()
    provider = AsyncMock(side_effect=credential)
    with pytest.raises(ValueError, match="destination does not match"):
        await git_ops.ensure_repo(
            str(tmp_path / "cache"), "first/private", provider, expected_repo="first/private"
        )
    assert provider.await_count == (0 if before_provider else 1)
    assert no_network == []


@pytest.mark.parametrize(
    "origin",
    [
        "https://github.com.evil.test/first/private.git",
        "https://token@github.com/first/private.git",
        "http://github.com/first/private.git",
        "git@github.com:first/private.git",
        "ssh://git@github.com/first/private.git",
        "https://github.com/first/private.git?redirect=second",
        "https://github.com/first/private/extra",
    ],
)
async def test_worker_managed_fetch_requires_exact_https_origin(repos, no_network, origin):
    repo, path = repos[0]
    _git(["remote", "set-url", "origin", origin], cwd=path)
    provider = AsyncMock(return_value="first-repository-token")
    with pytest.raises(ValueError, match="destination does not match"):
        await git_ops.run_git(["fetch", "origin"], cwd=path, token=provider, expected_repo=repo)
    provider.assert_not_awaited()
    assert no_network == []


async def test_multiple_origin_urls_are_rejected(repos, no_network):
    repo, path = repos[0]
    _git(["remote", "set-url", "origin", f"https://github.com/{repo}.git"], cwd=path)
    _git(
        ["remote", "set-url", "--add", "origin", "https://github.com/second/private.git"], cwd=path
    )
    provider = AsyncMock(return_value="first-repository-token")
    with pytest.raises(ValueError, match="destination does not match"):
        await git_ops.run_git(["fetch", "origin"], cwd=path, token=provider, expected_repo=repo)
    provider.assert_not_awaited()
    assert no_network == []


@pytest.mark.parametrize("mode", ["fresh", "followup", "review_pr"])
async def test_acquire_binds_new_worktree_fetches_to_acquired_repo(
    tmp_path, repos, no_network, mode
):
    repo, path = repos[0]
    _git(["remote", "set-url", "origin", "https://github.com/second/private.git"], cwd=path)
    provider = AsyncMock(return_value="first-repository-token")
    tw = _tw(tmp_path)
    with pytest.raises(ValueError, match="destination does not match"):
        await tw.acquire(
            "t-changed",
            [repos[0]],
            mode=mode,
            branch="feature/task",
            credential_provider=provider,
            pr_repo=repo,
            pr_number=42,
        )
    provider.assert_not_awaited()
    assert no_network == []
    assert not Path(tw.wt_path("t-changed", repo)).exists()


@pytest.mark.parametrize("mode", ["followup", "review_pr"])
async def test_retained_worktree_origin_change_preserves_recovery(
    tmp_path, repos, monkeypatch, mode
):
    repo, path = repos[0]
    tw = _tw(tmp_path)
    acquired = await tw.acquire("t-retained", [repos[0]], mode="fresh", branch="feature/task")
    _git(["remote", "set-url", "origin", "https://github.com/second/private.git"], cwd=path)
    provider = AsyncMock(return_value="first-repository-token")
    execute = git_ops.asyncio.create_subprocess_exec
    commands = []

    async def local_only(*args, **kwargs):
        commands.append(args)
        assert args[:2] not in (("git", "fetch"), ("git", "ls-remote"), ("git", "reset"))
        return await execute(*args, **kwargs)

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", local_only)
    with pytest.raises(ValueError, match="destination does not match"):
        await tw.acquire(
            "t-retained",
            [repos[0]],
            mode=mode,
            branch="feature/task",
            credential_provider=provider,
            pr_repo=repo,
            pr_number=42,
        )
    provider.assert_not_awaited()
    assert commands
    assert "t-retained" in tw
    assert Path(acquired.primary).exists()


async def test_followup_lsremote_fallback_revalidates_origin(
    tmp_path, repos, monkeypatch, no_network
):
    repo, path = repos[0]
    _git(["remote", "set-url", "origin", f"https://github.com/{repo}.git"], cwd=path)

    async def cannot_attach(*args, **kwargs):
        _git(["remote", "set-url", "origin", "https://github.com/second/private.git"], cwd=path)
        return False

    monkeypatch.setattr(git_ops, "attach_worktree", cannot_attach)
    provider = AsyncMock(return_value="first-repository-token")
    with pytest.raises(ValueError, match="destination does not match"):
        await _tw(tmp_path).acquire(
            "t-fallback",
            [repos[0]],
            mode="followup",
            branch="feature/task",
            credential_provider=provider,
        )
    provider.assert_not_awaited()
    assert no_network == []


@pytest.mark.parametrize(
    "origin", ["https://github.com/FIRST/Private", "https://github.com/first/private.git"]
)
@pytest.mark.parametrize("runner", [git_ops.run_git, git_ops.run_gh])
async def test_matching_https_origin_allows_fresh_token_per_network_call(
    repos, monkeypatch, origin, runner
):
    repo, path = repos[0]
    _git(["remote", "set-url", "origin", origin], cwd=path)
    provider = AsyncMock(side_effect=["first-token", "refreshed-token"])
    execute = git_ops.asyncio.create_subprocess_exec
    network = []

    async def record_network(*args, **kwargs):
        if args[0] == "gh" or args[:2] == ("git", "fetch"):
            network.append((args, kwargs["env"]))
            return _Proc()
        return await execute(*args, **kwargs)

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", record_network)
    command = ["fetch", "origin"] if runner is git_ops.run_git else ["pr", "checkout", "42"]
    for _ in range(2):
        assert await runner(command, cwd=path, token=provider, expected_repo=repo) == (0, "", "")
    assert provider.await_count == 2
    assert len(network) == 2
    assert network[0][1] != network[1][1]


async def test_pr_checkout_revalidates_origin_before_gh(
    tmp_path, repos, monkeypatch, github_transport
):
    repo, path = repos[0]
    execute = git_ops.asyncio.create_subprocess_exec
    network = []

    async def mutate_after_worktree_add(*args, **kwargs):
        assert args[0] != "gh"
        if args[:2] == ("git", "fetch"):
            network.append(args)
        proc = await execute(*args, **kwargs)
        if args[:3] == ("git", "worktree", "add"):
            await proc.wait()
            _git(["remote", "set-url", "origin", "https://github.com/second/private.git"], cwd=path)
        return proc

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", mutate_after_worktree_add)
    provider = AsyncMock(return_value="first-repository-token")
    wt = str(tmp_path / "review")
    with pytest.raises(ValueError, match="destination does not match"):
        await git_ops.checkout_pr_worktree(path, wt, 42, repo, provider, expected_repo=repo)
    provider.assert_awaited_once_with()
    assert (
        len(network) == 1
    )  # The initial fetch matched; the subsequent gh operation must not launch.
    assert Path(wt).exists()
