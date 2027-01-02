"""Publication and normalized cleanup URLs must enforce effective Git destinations."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pioneer_worker import git_ops, publish
from pioneer_worker.task_worktree import TaskWorktree, WorktreeEntry

from .test_git_operation_credentials import _git_token, _Proc
from .test_publish import git
from .test_publish import publisher as publisher
from .test_publish import workspace as workspace

CANONICAL = "https://github.com/owner/repo.git"


def _rewrite(root, rule):
    git(root, "config", f"url.https://github.com/second/private.git.{rule}", CANONICAL)


@pytest.fixture
def intercepted_transport(monkeypatch):
    """Run validation against real Git config, but never launch a network command."""
    execute = git_ops.asyncio.create_subprocess_exec
    launched = []

    async def intercept(*args, **kwargs):
        if args[:2] in (("git", "fetch"), ("git", "push")) or (
            args[:2] == ("git", "ls-remote") and "--get-url" not in args
        ):
            launched.append((args, kwargs))
            return _Proc(b"transport-result\n")
        return await execute(*args, **kwargs)

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", intercept)
    return launched


@pytest.mark.parametrize(
    ("operation", "rule"),
    [("fetch", "insteadOf"), ("push", "insteadOf"), ("push", "pushInsteadOf")],
)
@pytest.mark.parametrize("during_refresh", [False, True])
async def test_explicit_publication_transport_rejects_rewritten_destination(
    workspace, intercepted_transport, operation, rule, during_refresh
):
    root, base = workspace

    async def credential():
        await asyncio.sleep(0)
        if during_refresh:
            _rewrite(root, rule)
        return "owner-repo-token"

    provider = AsyncMock(side_effect=credential)
    if not during_refresh:
        _rewrite(root, rule)
    assert git(root, "config", "--get", "remote.origin.url") == CANONICAL
    command = (
        ["fetch", "--no-tags", CANONICAL, base]
        if operation == "fetch"
        else ["push", CANONICAL, "HEAD:refs/heads/task"]
    )
    with pytest.raises(publish.PublishError, match="destination does not match"):
        await publish._git(command, cwd=root, token=provider, expected_repo="owner/repo")
    assert provider.await_count == int(during_refresh)
    assert intercepted_transport == []
    assert git(root, "rev-parse", "HEAD") == base


@pytest.mark.parametrize("operation", ["fetch", "push"])
async def test_explicit_publication_transport_ignores_unrelated_origin_pushurl(
    workspace, intercepted_transport, operation
):
    root, base = workspace
    git(root, "config", "remote.origin.pushurl", "https://github.com/second/private.git")
    provider = AsyncMock(return_value="owner-repo-token")
    command = (
        ["fetch", "--no-tags", CANONICAL, base]
        if operation == "fetch"
        else ["push", CANONICAL, "HEAD:refs/heads/task"]
    )
    assert (
        await publish._git(command, cwd=root, token=provider, expected_repo="owner/repo")
        == b"transport-result\n"
    )
    provider.assert_awaited_once_with()
    assert len(intercepted_transport) == 1
    args, kwargs = intercepted_transport[0]
    assert args == ("git", *command)
    assert _git_token(kwargs["env"]) == "owner-repo-token"


@pytest.mark.parametrize("rule", ["insteadOf", "pushInsteadOf"])
@pytest.mark.parametrize("during_refresh", [False, True])
async def test_unsigned_publication_rejects_rewritten_push_before_network(
    publisher, intercepted_transport, rule, during_refresh
):
    root, server, context = publisher
    server.credentials_status = 503
    (root / "original.txt").write_text("unsigned progress\n")

    async def credential():
        await asyncio.sleep(0)
        if during_refresh:
            _rewrite(root, rule)
        return "human-owner-repo-token"

    provider = AsyncMock(side_effect=credential)
    if not during_refresh:
        _rewrite(root, rule)
    with pytest.raises(publish.PublishError, match="destination does not match"):
        await publish.publish_checkpoint(
            root, context, "unsigned progress", fallback_token=provider, expected_repo="owner/repo"
        )
    assert provider.await_count == int(during_refresh)
    assert intercepted_transport == []
    assert server.remote is None
    assert server.commits == {}
    # The ordinary unsigned local commit remains available for recovery; nothing was pushed.
    assert git(root, "show", "HEAD:original.txt") == "unsigned progress"


@pytest.mark.parametrize("during_refresh", [False, True])
async def test_cleanup_rejects_https_rewrite_after_normalizing_ssh_origin(
    workspace, intercepted_transport, during_refresh
):
    root, base = workspace
    tw = TaskWorktree(lambda: str(root / "tasks"), ttl_seconds=3600)
    wt = tw.wt_path("t-cleanup", "owner/repo")
    git(root, "worktree", "add", "--detach", wt, base)
    tw._register("t-cleanup", [WorktreeEntry("owner/repo", str(root), wt)])
    git(root, "remote", "set-url", "origin", "git@github.com:owner/repo.git")

    async def credential(repo):
        assert repo == "owner/repo"
        await asyncio.sleep(0)
        if during_refresh:
            _rewrite(root, "insteadOf")
        return "owner-repo-token"

    provider = AsyncMock(side_effect=credential)
    if not during_refresh:
        _rewrite(root, "insteadOf")
    # The SSH origin itself is unchanged; only the normalized HTTPS target is rewritten.
    assert git(root, "remote", "get-url", "origin") == "git@github.com:owner/repo.git"
    assert not await tw.finalize("t-cleanup", branch="task", credential_provider=provider)
    assert provider.await_count == int(during_refresh)
    assert intercepted_transport == []
    assert "t-cleanup" in tw
    assert Path(wt).exists()
    assert git(wt, "rev-parse", "HEAD") == base
