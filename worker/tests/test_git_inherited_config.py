"""Destination probes and authenticated transports must use identical inherited Git config."""

import asyncio
import base64
import os
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pioneer_worker import git_ops, publish
from pioneer_worker.task_worktree import TaskWorktree, WorktreeEntry

from .test_git_operation_credentials import _Proc
from .test_publish import git
from .test_publish import workspace as workspace

CANONICAL = "https://github.com/owner/repo.git"
ROUTES = [
    "origin_fetch",
    "publication_fetch",
    "publication_push",
    "publication_push_rewrite",
    "cleanup",
    "gh_checkout",
]


def _effective_destination(root, target, env, *, push=False):
    """Ask real Git, independently of the worker's destination-validation helper."""
    if push:
        probe = f"test-effective-{uuid4().hex}"
        command = ["-c", f"remote.{probe}.url={target}", "remote", "-v"]
    else:
        command = ["ls-remote", "--get-url", target]
    out = subprocess.run(
        ["git", *command], cwd=root, env=env, check=True, capture_output=True, text=True
    ).stdout
    if push:
        return next(
            line.removeprefix(f"{probe}\t").removesuffix(" (push)")
            for line in out.splitlines()
            if line.startswith(f"{probe}\t") and line.endswith(" (push)")
        )
    return out.strip()


@pytest.fixture
def inherited_transport(workspace, monkeypatch):
    root, base = workspace
    execute = git_ops.asyncio.create_subprocess_exec
    probes, transports = [], []

    async def intercept(*args, **kwargs):
        env = dict(kwargs.get("env") or os.environ)
        network = (
            args[0] == "gh"
            or args[:2] in (("git", "fetch"), ("git", "push"))
            or (args[:2] == ("git", "ls-remote") and "--get-url" not in args)
        )
        if network:
            target = (
                "origin"
                if args[0] == "gh"
                else next(arg for arg in args[2:] if not arg.startswith("-"))
            )
            effective = _effective_destination(
                kwargs["cwd"], target, env, push=args[:2] == ("git", "push")
            )
            transports.append((effective, env))
            return _Proc(f"{base}\trefs/heads/task\n".encode())
        proc = await execute(*args, **kwargs)
        is_probe = (
            (args[:2] == ("git", "ls-remote") and "--get-url" in args)
            or (args[:3] == ("git", "remote", "get-url") and "--all" in args)
            or (args[:2] == ("git", "-c") and args[-2:] == ("remote", "-v"))
        )
        if not is_probe:
            return proc
        out, err = await proc.communicate()
        assert proc.returncode == 0, err.decode()
        if args[-2:] == ("remote", "-v"):
            probe = args[2].removeprefix("remote.").split(".url=", 1)[0]
            effective = next(
                line.removeprefix(f"{probe}\t").removesuffix(" (push)")
                for line in out.decode().splitlines()
                if line.startswith(f"{probe}\t") and line.endswith(" (push)")
            )
        else:
            effective = out.decode().strip()
        probes.append((effective, env))
        return _Proc(out)

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", intercept)
    return probes, transports


def _configure(root, monkeypatch, route, *, matching=True):
    rule = "pushInsteadOf" if route == "publication_push_rewrite" else "insteadOf"
    git(root, "config", f"url.https://github.com/second/.{rule}", "https://github.com/owner/")
    entries = [(f"url.{CANONICAL}.{rule}", CANONICAL if matching else "https://unmatched.invalid/")]
    if route != "origin_fetch":
        entries.extend([("user.name", "Inherited first"), ("user.name", "Inherited last")])
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(entries)))
    for i, (key, value) in enumerate(entries):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", value)
    return entries


async def _invoke(root, base, route, provider):
    if route == "origin_fetch":
        await git_ops.run_git(
            ["fetch", "origin"], cwd=str(root), token=provider, expected_repo="owner/repo"
        )
    elif route == "gh_checkout":
        await git_ops.run_gh(
            ["pr", "checkout", "42", "--repo", "owner/repo"],
            cwd=str(root),
            token=provider,
            expected_repo="owner/repo",
        )
    elif route.startswith("publication_"):
        command = (
            ["fetch", "--no-tags", CANONICAL, base]
            if route == "publication_fetch"
            else ["push", CANONICAL, "HEAD:refs/heads/task"]
        )
        await publish._git(command, cwd=root, token=provider, expected_repo="owner/repo")
    else:
        tw = TaskWorktree(lambda: str(root / "tasks"), ttl_seconds=3600)
        wt = tw.wt_path("t-inherited", "owner/repo")
        git(root, "worktree", "add", "--detach", wt, base)
        tw._register("t-inherited", [WorktreeEntry("owner/repo", str(root), wt)])
        git(root, "remote", "set-url", "origin", "git@github.com:owner/repo.git")
        removed = await tw.finalize("t-inherited", branch="task", credential_provider=provider)
        assert Path(wt).exists() is not removed
        return removed


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("mutate_environment", [False, True])
async def test_inherited_canonical_rewrite_survives_authentication(
    workspace, inherited_transport, monkeypatch, route, mutate_environment
):
    root, base = workspace
    entries = _configure(root, monkeypatch, route)
    before = dict(os.environ)

    async def credential(*args):
        if mutate_environment:
            monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://changed-during-refresh.invalid/")
        await asyncio.sleep(0)
        return "owner-repo-token"

    provider = AsyncMock(side_effect=credential)
    result = await _invoke(root, base, route, provider)
    if route == "cleanup":
        assert result
    probes, transports = inherited_transport
    assert len(probes) == 2
    assert len(transports) == 1
    assert [target for target, _ in probes] == [CANONICAL, CANONICAL]
    effective, actual_env = transports[0]
    assert effective == probes[0][0] == probes[1][0]
    for i, (key, value) in enumerate(entries):
        assert actual_env[f"GIT_CONFIG_KEY_{i}"] == key
        assert actual_env[f"GIT_CONFIG_VALUE_{i}"] == value
    assert actual_env["GIT_CONFIG_COUNT"] == str(len(entries) + (route != "gh_checkout"))
    if len(entries) > 1:
        assert git(root, "config", "--get", "user.name", env=actual_env) == "Inherited last"
    if route == "gh_checkout":
        assert actual_env["GH_TOKEN"] == actual_env["GITHUB_TOKEN"] == "owner-repo-token"
    else:
        assert (
            actual_env[f"GIT_CONFIG_KEY_{len(entries)}"] == "http.https://github.com/.extraHeader"
        )
        basic = base64.b64encode(b"x-access-token:owner-repo-token").decode()
        assert actual_env[f"GIT_CONFIG_VALUE_{len(entries)}"] == f"Authorization: Basic {basic}"
    provider.assert_awaited_once_with(*(("owner/repo",) if route == "cleanup" else ()))
    expected_global = dict(before)
    if mutate_environment:
        expected_global["GIT_CONFIG_VALUE_0"] = "https://changed-during-refresh.invalid/"
    process_environment_unchanged = dict(os.environ) == expected_global
    assert process_environment_unchanged


@pytest.mark.parametrize("route", ROUTES)
async def test_wrong_effective_inherited_destination_stops_before_credentials(
    workspace, inherited_transport, monkeypatch, route
):
    root, base = workspace
    _configure(root, monkeypatch, route, matching=False)
    before = dict(os.environ)
    provider = AsyncMock(return_value="must-not-be-used")
    if route == "cleanup":
        assert not await _invoke(root, base, route, provider)
    else:
        with pytest.raises((ValueError, publish.PublishError), match="destination does not match"):
            await _invoke(root, base, route, provider)
    probes, transports = inherited_transport
    assert len(probes) == 1
    expected = _effective_destination(
        root, CANONICAL, before, push=route in ("publication_push", "publication_push_rewrite")
    )
    assert probes[0][0] == expected == "https://github.com/second/repo.git"
    provider.assert_not_awaited()
    assert transports == []
    process_environment_unchanged = dict(os.environ) == before
    assert process_environment_unchanged
