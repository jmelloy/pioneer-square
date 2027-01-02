"""The publisher uses real Git objects and a simulated GitHub API, never git push."""

from __future__ import annotations

import base64
import dataclasses
import json
import subprocess
from pathlib import Path

import httpx
import pytest
from pioneer_worker import publish


def git(root, *args, data=None, env=None):
    return (
        subprocess.run(
            ["git", *args], cwd=root, input=data, capture_output=True, check=True, env=env
        )
        .stdout.decode()
        .strip()
    )


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    git(tmp_path, "init", "-b", "task")
    git(tmp_path, "config", "user.name", "Local Agent")
    git(tmp_path, "config", "user.email", "agent@example.invalid")
    (tmp_path / "original.txt").write_text("original\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "base")
    git(tmp_path, "remote", "add", "origin", "https://github.com/owner/repo.git")
    base = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", base)
    git(tmp_path, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    return tmp_path, base


class GitHub:
    def __init__(self, root, base):
        self.root, self.base = root, base
        self.remote = None
        self.verified = True
        self.wrong_tree = False
        self.race = False
        self.timeout_after_update = False
        self.calls = []
        self.commits = {}
        self.seen_commit_bodies = []
        self.commit_committer = None  # None: mimic GitHub's real choice
        self.on_verify = None
        self.credentials_status = 200

    def request(self, request):
        import os

        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        self.calls.append((request.method, path, body))
        status = 200
        if path == "/auth/github/publish-token":
            status = self.credentials_status
            assert request.headers["Authorization"] == "Bearer worker-secret"
            assert "task_id" not in request.url.params
            assert request.url.params["guild_id"] == "guild"
            assert request.url.params["repo"] == "owner/repo"
            result = {"access_token": "installation-secret", "username": "app[bot]"}
        else:
            assert request.headers["Authorization"] == "Bearer installation-secret"
            if path == "/repos/owner/repo":
                result = {"node_id": "REPO_NODE", "default_branch": "main"}
            elif path == "/repos/owner/repo/git/ref/heads/task":
                status = 200 if self.remote else 404
                result = {"object": {"sha": self.remote}} if self.remote else {}
            elif path.endswith("/git/blobs"):
                oid = git(
                    self.root,
                    "hash-object",
                    "-w",
                    "--stdin",
                    data=base64.b64decode(body["content"]),
                )
                status, result = 201, {"sha": oid}
            elif path.endswith("/git/trees"):
                index = self.root / ".git" / "server-index"
                env = {**os.environ, "GIT_INDEX_FILE": str(index)}
                git(self.root, "read-tree", body["base_tree"], env=env)
                for entry in body["tree"]:
                    if entry["sha"] is None:
                        git(self.root, "update-index", "--force-remove", entry["path"], env=env)
                    else:
                        git(
                            self.root,
                            "update-index",
                            "--add",
                            "--cacheinfo",
                            f"{entry['mode']},{entry['sha']},{entry['path']}",
                            env=env,
                        )
                tree = git(self.root, "write-tree", env=env)
                status, result = 201, {"sha": self.base if self.wrong_tree else tree}
            elif path.endswith("/git/commits"):
                assert (
                    {"tree", "parents", "message"}
                    <= set(body)
                    <= {"tree", "parents", "message", "author", "committer"}
                )
                self.seen_commit_bodies.append(body)
                # A real object with different identity from the local commit.
                raw = (
                    f"tree {body['tree']}\n"
                    + "".join(f"parent {parent}\n" for parent in body["parents"])
                    + "author app[bot] <bot@example.invalid> 1700000000 +0000\n"
                    "committer GitHub <noreply@github.com> 1700000000 +0000\n\n"
                    + body["message"]
                    + "\n"
                )
                oid = git(
                    self.root, "hash-object", "-w", "-t", "commit", "--stdin", data=raw.encode()
                )
                # Real GitHub: only signs when it chooses the committer (web-flow).
                signed = self.verified and "committer" not in body
                result = {
                    "sha": oid,
                    "tree": {"sha": body["tree"]},
                    "verification": {
                        "verified": signed,
                        "reason": "valid" if signed else "unsigned",
                    },
                }
                self.commits[oid] = {
                    "sha": oid,
                    "author": {"login": "app[bot]"},
                    # Real GitHub: an omitted committer is copied from author.
                    "committer": {
                        "login": self.commit_committer
                        or (body.get("committer") or body.get("author") or {}).get(
                            "name", "web-flow"
                        )
                    },
                    "commit": {
                        "message": body["message"],
                        "tree": {"sha": body["tree"]},
                        "verification": result["verification"],
                    },
                }
                status = 201
            elif "/commits/" in path:
                if self.on_verify:
                    callback, self.on_verify = self.on_verify, None
                    callback()
                result = self.commits[path.rsplit("/", 1)[1]]
            elif path == "/graphql":
                update = body["variables"]["input"]["refUpdates"][0]
                assert update["name"] == "refs/heads/task"
                assert update["force"] is False
                assert update["beforeOid"] == (self.remote or "0" * 40)
                if self.race:
                    result = {"errors": [{"message": "Reference moved", "type": "STALE_DATA"}]}
                else:
                    self.remote = update["afterOid"]
                    result = {"data": {"updateRefs": {"clientMutationId": None}}}
                    if self.timeout_after_update:
                        self.timeout_after_update = False
                        raise httpx.ReadTimeout("ambiguous update", request=request)
            else:
                raise AssertionError((request.method, path))
        return httpx.Response(status, json=result)


@pytest.fixture
def publisher(workspace, monkeypatch):
    root, base = workspace
    server = GitHub(root, base)
    client = httpx.AsyncClient
    monkeypatch.setattr(
        publish.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(server.request), **kw),
    )
    execute = publish.asyncio.create_subprocess_exec

    async def local_git(*args, **kw):
        assert args[:2] != ("git", "push")
        if args[:2] == ("git", "fetch"):
            args = ("git", "fetch", "--no-tags", str(server.root), args[-1])
        return await execute(*args, **kw)

    monkeypatch.setattr(publish.asyncio, "create_subprocess_exec", local_git)
    context = publish.PublishContext(
        "https://backend.invalid", "guild", "t-test", "worker-secret", "task"
    )
    return root, server, context


async def test_publishes_exact_snapshot_and_continues(publisher):
    root, server, context = publisher
    (root / "original.txt").unlink()
    (root / "binary.bin").write_bytes(bytes(range(256)))
    script = root / "run.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    (root / "link").symlink_to("run.sh")
    git(root, "clone", "--quiet", "--no-hardlinks", ".", "submodule")
    git(root, "update-index", "--add", "--cacheinfo", f"160000,{server.base},submodule")
    result = await publish.publish_checkpoint(root, context, "first checkpoint")
    assert result == "pushed"
    assert git(root, "rev-parse", "HEAD") == server.remote
    assert git(root, "status", "--porcelain") == ""
    modes = git(root, "ls-tree", "HEAD")
    assert "100755 blob" in modes and "120000 blob" in modes and "160000 commit" in modes
    assert await publish.publish_checkpoint(root, context, "no changes") == "nothing"
    (root / "binary.bin").write_bytes(b"updated\x00")
    assert await publish.publish_checkpoint(root, context, "second checkpoint") == "pushed"
    assert git(root, "status", "--porcelain") == ""
    assert len(server.commits) == 2


@pytest.mark.parametrize("count", [1, 2])
async def test_existing_local_commits_become_one_checkpoint(publisher, count):
    root, server, context = publisher
    messages = [
        f"Fix café {number}\n\nOriginal body {number}.\n\nMore detail.\n\nRefs: #1638"
        for number in range(count)
    ]
    for number, message in enumerate(messages):
        (root / "original.txt").write_text(str(number))
        git(root, "add", ".")
        git(root, "commit", "-m", message)
    old = git(root, "rev-parse", "HEAD")
    await publish.publish_checkpoint(root, context, "combined checkpoint")
    assert git(root, "rev-parse", "HEAD^") == server.base
    assert git(root, "reflog", "show", "--format=%H", "HEAD").splitlines()[1] == old
    published_message = git(root, "log", "-1", "--format=%B")
    assert published_message.startswith("\n\n".join([*messages, "combined checkpoint"]) + "\n\n")
    assert f"Pioneer-Task: {context.task_id}\n" in published_message
    assert f"Pioneer-Source: {old}\n" in published_message

    (root / "original.txt").write_text("next snapshot")
    await publish.publish_checkpoint(root, context, "next checkpoint")
    next_message = git(root, "log", "-1", "--format=%B")
    assert next_message.startswith("next checkpoint\n\nPioneer-Task:")
    assert all(message not in next_message for message in messages)


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("same_tree", [False, True])
async def test_merge_checkpoint_preserves_ancestry(publisher, committed, same_tree):
    root, server, context = publisher
    (root / "task.txt").write_text("task work\n")
    await publish.publish_checkpoint(root, context, "task checkpoint")
    previous = server.remote
    git(root, "checkout", "-b", "main", server.base)
    if not same_tree:
        (root / "main.txt").write_text("upstream work\n")
        git(root, "add", ".")
    git(root, "commit", "--allow-empty", "-m", "upstream")
    upstream = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "task")
    git(root, "merge", "--no-commit", "main")
    if committed:
        git(root, "commit", "-m", "local merge")
        (root / "later.txt").write_text("later work\n")
        git(root, "add", ".")
        git(root, "commit", "-m", "after merge")
    assert await publish.publish_checkpoint(root, context, "resolve merge") == "pushed"
    assert server.seen_commit_bodies[-1]["parents"] == [previous, upstream]
    assert git(root, "merge-base", "HEAD", upstream) == upstream
    assert not (root / ".git" / "MERGE_HEAD").exists()
    assert git(root, "status", "--porcelain") == ""
    assert await publish.publish_checkpoint(root, context, "retry") == "nothing"


async def test_resolved_conflict_in_linked_worktree(publisher, tmp_path):
    root, server, context = publisher
    (root / "original.txt").write_text("task version\n")
    await publish.publish_checkpoint(root, context, "task checkpoint")
    previous = server.remote
    git(root, "checkout", "-b", "main", server.base)
    (root / "original.txt").write_text("upstream version\n")
    git(root, "commit", "-am", "upstream")
    upstream = git(root, "rev-parse", "HEAD")
    linked = tmp_path / "linked"
    git(root, "worktree", "add", str(linked), "task")
    with pytest.raises(subprocess.CalledProcessError):
        git(linked, "merge", "main")
    (linked / "original.txt").write_text("resolved version\n")
    git(linked, "add", ".")

    def edit_after_snapshot():
        (linked / "original.txt").write_text("later edit\n")

    server.on_verify = edit_after_snapshot
    assert await publish.publish_checkpoint(linked, context, "resolve conflict") == "pushed"
    assert server.seen_commit_bodies[-1]["parents"] == [previous, upstream]
    assert git(linked, "show", "HEAD:original.txt") == "resolved version"
    assert (linked / "original.txt").read_text() == "later edit\n"
    git_dir = Path(git(linked, "rev-parse", "--absolute-git-dir"))
    assert not (git_dir / "MERGE_HEAD").exists()
    assert git(root, "rev-parse", "HEAD") == upstream


async def test_unsigned_fallback_finishes_same_tree_merge(publisher, monkeypatch):
    root, server, context = publisher
    (root / "task.txt").write_text("task work\n")
    await publish.publish_checkpoint(root, context, "task checkpoint")
    previous = server.remote
    git(root, "checkout", "-b", "main", server.base)
    git(root, "commit", "--allow-empty", "-m", "upstream")
    upstream = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "task")
    git(root, "merge", "--no-commit", "main")
    server.credentials_status = 503
    real_git = publish._git
    pushes = []

    async def local_push(args, **kwargs):
        if args[0] == "push":
            pushes.append(args)
            return b""
        return await real_git(args, **kwargs)

    monkeypatch.setattr(publish, "_git", local_push)
    assert await publish.publish_checkpoint(root, context, "merge") == "pushed"
    assert git(root, "show", "-s", "--format=%P").split() == [previous, upstream]
    assert not (root / ".git" / "MERGE_HEAD").exists()
    assert len(pushes) == 1


async def test_merge_ref_failure_preserves_merge_state(publisher):
    root, server, context = publisher
    (root / "task.txt").write_text("task work\n")
    await publish.publish_checkpoint(root, context, "task checkpoint")
    previous = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-b", "main", server.base)
    git(root, "commit", "--allow-empty", "-m", "upstream")
    git(root, "checkout", "task")
    git(root, "merge", "--no-commit", "main")
    server.race = True
    with pytest.raises(publish.PublishError, match="Remote branch moved"):
        await publish.publish_checkpoint(root, context, "merge")
    assert git(root, "rev-parse", "HEAD") == previous
    assert (root / ".git" / "MERGE_HEAD").exists()
    server.race = False
    server.timeout_after_update = True
    with pytest.raises(publish.PublishError, match="interrupted"):
        await publish.publish_checkpoint(root, context, "merge")
    assert (root / ".git" / "MERGE_HEAD").exists()
    count = len(server.commits)
    assert await publish.publish_checkpoint(root, context, "retry") == "pushed"
    assert len(server.commits) == count
    assert not (root / ".git" / "MERGE_HEAD").exists()


@pytest.mark.parametrize("failure", ["wrong_tree", "race"])
async def test_rejects_invalid_publication_without_changing_local_head(publisher, failure):
    root, server, context = publisher
    (root / "original.txt").write_text("changed")
    setattr(server, failure, True)
    with pytest.raises(publish.PublishError):
        await publish.publish_checkpoint(root, context, "must fail")
    assert git(root, "rev-parse", "HEAD") == server.base
    assert (root / "original.txt").read_text() == "changed"
    assert server.remote is None


async def test_recovers_ambiguous_ref_update_without_duplicate_commit(publisher):
    root, server, context = publisher
    (root / "original.txt").write_text("changed")
    server.timeout_after_update = True
    with pytest.raises(publish.PublishError):
        await publish.publish_checkpoint(root, context, "checkpoint")
    assert server.remote is not None
    assert git(root, "rev-parse", "HEAD") == server.base
    assert await publish.publish_checkpoint(root, context, "retry") == "pushed"
    assert git(root, "rev-parse", "HEAD") == server.remote
    assert len(server.commits) == 1


async def test_remote_divergence_is_not_overwritten(publisher):
    root, server, context = publisher
    (root / "original.txt").write_text("remote content")
    await publish.publish_checkpoint(root, context, "remote")
    git(root, "update-ref", "HEAD", server.base)
    (root / "original.txt").write_text("different local content")
    with pytest.raises(publish.PublishError, match="diverged"):
        await publish.publish_checkpoint(root, context, "must not overwrite")
    assert len(server.commits) == 1


async def test_lfs_pointer_fails_before_publication(publisher):
    root, server, context = publisher
    (root / "large.bin").write_text(
        "version https://git-lfs.github.com/spec/v1\noid sha256:abc\nsize 10\n"
    )
    with pytest.raises(publish.PublishError, match="LFS"):
        await publish.publish_checkpoint(root, context, "unsupported")
    assert not server.commits


async def test_followup_from_another_clone_uses_canonical_history(publisher, tmp_path):
    root, server, context = publisher
    (root / "original.txt").write_text("first worker")
    await publish.publish_checkpoint(root, context, "first worker")
    first = server.remote
    other = tmp_path / "other-worker"
    git(root, "clone", "--quiet", "--no-hardlinks", str(root), str(other))
    git(other, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    (other / "original.txt").write_text("second worker")
    await publish.publish_checkpoint(other, context, "followup")
    assert git(other, "rev-parse", "HEAD^") == first
    assert git(root, "rev-parse", "HEAD") == first
    assert git(other, "status", "--porcelain") == ""


async def test_detached_linked_worktree_does_not_move_another_slots_branch(publisher, tmp_path):
    root, server, context = publisher
    (root / "original.txt").write_text("first checkpoint")
    await publish.publish_checkpoint(root, context, "first")
    first = server.remote
    other = tmp_path / "detached"
    git(root, "worktree", "add", "--detach", str(other), first)
    (other / "original.txt").write_text("detached followup")
    await publish.publish_checkpoint(other, context, "followup")
    assert git(other, "rev-parse", "HEAD") == server.remote
    assert git(other, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert git(root, "rev-parse", "HEAD") == first


async def test_edits_during_publication_are_preserved(publisher):
    root, server, context = publisher
    (root / "original.txt").write_text("snapshot")
    server.on_verify = lambda: (root / "original.txt").write_text("later edit")
    await publish.publish_checkpoint(root, context, "checkpoint")
    assert git(root, "show", "HEAD:original.txt") == "snapshot"
    assert (root / "original.txt").read_text() == "later edit"
    assert "original.txt" in git(root, "status", "--porcelain")


async def test_default_branch_is_never_a_task_publication_target(publisher):
    from dataclasses import replace

    root, server, context = publisher
    git(root, "checkout", "-b", "main")
    with pytest.raises(publish.PublishError, match="default branch"):
        await publish.publish_checkpoint(root, replace(context, branch="main"), "forbidden")
    assert not server.commits


async def test_simultaneous_publication_in_one_worktree_is_rejected(publisher):
    import fcntl

    root, server, context = publisher
    with (root / ".git" / "pioneer-publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(publish.PublishError, match="Another publication"):
            await publish.publish_checkpoint(root, context, "concurrent")
    assert not server.calls


@pytest.mark.parametrize("outage", ["missing-config", "network"])
async def test_unavailable_signing_logs_and_publishes_unsigned(
    publisher, monkeypatch, caplog, outage
):
    root, server, context = publisher
    (root / "original.txt").write_text("unsigned progress")
    if outage == "missing-config":
        server.credentials_status = 503
    else:

        def unavailable(request):
            raise httpx.ConnectError("unavailable", request=request)

        monkeypatch.setattr(server, "request", unavailable)
    real_git = publish._git
    pushes = []

    async def git_with_push(args, **kwargs):
        if args[0] == "push":
            pushes.append((args, kwargs.get("token")))
            return b""
        return await real_git(args, **kwargs)

    monkeypatch.setattr(publish, "_git", git_with_push)
    assert (
        await publish.publish_checkpoint(root, context, "progress", fallback_token="human-token")
        == "pushed"
    )
    assert "unsigned" in caplog.text
    assert not server.commits
    assert pushes == [
        (["push", "https://github.com/owner/repo.git", "HEAD:refs/heads/task"], "human-token")
    ]
    assert "gpgsig " not in git(root, "cat-file", "commit", "HEAD")
    assert git(root, "status", "--porcelain") == ""


@pytest.mark.parametrize("failure", ["missing-config", "unverified-commit"])
async def test_unsigned_fallback_pushes_real_git_and_needs_no_preconfigured_identity(
    publisher, monkeypatch, tmp_path_factory, caplog, failure
):
    root, server, context = publisher
    if failure == "missing-config":
        server.credentials_status = 503
    else:
        server.verified = False
    git(root, "config", "--unset", "user.name")
    git(root, "config", "--unset", "user.email")
    remote = tmp_path_factory.mktemp("unsigned-remote") / "repo.git"
    git(root, "init", "--bare", str(remote))
    (root / "original.txt").write_text("unsigned checkpoint")
    real_git = publish._git

    async def local_push(args, **kwargs):
        if args[0] == "push":
            return git(kwargs["cwd"], "push", str(remote), args[-1]).encode()
        return await real_git(args, **kwargs)

    monkeypatch.setattr(publish, "_git", local_push)
    assert await publish.publish_checkpoint(root, context, "unsigned") == "pushed"
    assert git(remote, "rev-parse", "refs/heads/task") == git(root, "rev-parse", "HEAD")
    assert (
        git(root, "show", "-s", "--format=%an <%ae>") == "Pioneer Square <pioneer-square@localhost>"
    )
    assert await publish.publish_checkpoint(root, context, "no duplicate") == "nothing"
    assert git(root, "status", "--porcelain") == ""
    assert "publishing an unsigned Git checkpoint" in caplog.text
    assert not any(path == "/graphql" for _, path, _ in server.calls)


@pytest.mark.parametrize("invalid", ["committer", "author", "tree"])
async def test_unverified_commit_with_invalid_content_does_not_fall_back(
    publisher, monkeypatch, invalid
):
    from unittest.mock import AsyncMock

    root, server, context = publisher
    server.verified = False
    (root / "original.txt").write_text("must not publish")

    def corrupt_commit():
        commit = next(iter(server.commits.values()))
        if invalid == "tree":
            commit["commit"]["tree"]["sha"] = "0" * 40
        else:
            commit[invalid]["login"] = "someone-else"

    server.on_verify = corrupt_commit
    fallback = AsyncMock()
    monkeypatch.setattr(publish, "_publish_unsigned", fallback)
    with pytest.raises(publish.PublishError):
        await publish.publish_checkpoint(root, context, "invalid")
    fallback.assert_not_called()
    assert server.remote is None
    assert git(root, "rev-parse", "HEAD") == server.base


async def test_unavailable_signing_with_no_changes_does_not_create_empty_branch(publisher):
    root, server, context = publisher
    server.credentials_status = 503
    assert await publish.publish_checkpoint(root, context, "no changes") == "nothing"
    assert not server.commits


async def test_credential_authorization_errors_do_not_fall_back(publisher):
    root, server, context = publisher
    server.credentials_status = 403
    (root / "original.txt").write_text("must not publish")
    with pytest.raises(publish.PublishError):
        await publish.publish_checkpoint(root, context, "unauthorized")
    assert git(root, "rev-parse", "HEAD") == server.base


@pytest.mark.parametrize(
    "status,body,detail",
    [
        (401, {"detail": "Invalid credentials"}, "Invalid credentials"),
        (403, {"detail": "Not a member of this guild"}, "Not a member of this guild"),
        (409, {"message": "Git Repository is empty."}, "Git Repository is empty."),
        (502, None, "Bad Gateway"),
    ],
)
async def test_publication_errors_identify_operation_and_reason(status, body, detail):
    response = (
        httpx.Response(status, json=body)
        if body is not None
        else httpx.Response(status, text="<html>proxy error</html>")
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        with pytest.raises(publish.PublishError) as error:
            await publish._json(client, "POST", "https://api.github.com/repos/owner/repo/git/trees")
    assert "POST" in str(error.value)
    assert "/git/trees" in str(error.value)
    assert f"HTTP {status}" in str(error.value)
    assert detail in str(error.value)
    assert "check App access" not in str(error.value)
    assert "<html>" not in str(error.value)


async def test_credential_errors_preserve_backend_detail(publisher, monkeypatch):
    root, server, context = publisher
    monkeypatch.setattr(
        server,
        "request",
        lambda _: httpx.Response(
            503, json={"detail": "Configure this guild's GitHub App installation"}
        ),
    )
    with pytest.raises(publish.SigningUnavailable, match="Configure this guild's") as error:
        await publish.check_access(root, context)
    assert "App credential request" in str(error.value)


async def test_preflight_uses_only_backend_credentials_endpoint(publisher):
    root, server, context = publisher
    await publish.check_access(root, context)
    assert [path for _, path, _ in server.calls] == ["/auth/github/publish-token"]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503, json={"detail": "Unavailable"}),
        httpx.Response(302, headers={"location": "https://other.invalid"}),
        httpx.Response(200, text="not JSON"),
        httpx.Response(200, json=[]),
    ],
)
async def test_invalid_service_responses_fail_closed(response):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        with pytest.raises(publish.PublishError):
            await publish._json(client, "GET", "https://backend.invalid")


async def test_preflight_rejects_personal_credentials(publisher, monkeypatch):
    root, server, context = publisher
    monkeypatch.setattr(
        server,
        "request",
        lambda _: httpx.Response(200, json={"access_token": "personal", "username": "human"}),
    )
    with pytest.raises(publish.PublishError, match="App credentials"):
        await publish.check_access(root, context)


async def test_preflight_connection_failure_is_actionable(publisher, monkeypatch):
    root, server, context = publisher

    def unavailable(request):
        raise httpx.ConnectError("unavailable", request=request)

    monkeypatch.setattr(server, "request", unavailable)
    with pytest.raises(publish.PublishError, match="Cannot reach"):
        await publish.check_access(root, context)


def test_task_environment_roundtrip_hides_secret(monkeypatch):
    context = publish.PublishContext("wss://backend.invalid", "g", "t", "worker-secret", "branch")
    for key, value in context.environment().items():
        monkeypatch.setenv(key, value)
    assert publish.PublishContext.from_env().backend_url == "https://backend.invalid"
    assert "worker-secret" not in repr(context)


def test_unconfigured_cli_fails_without_network(monkeypatch, capsys):
    for key in [
        "PIONEER_BACKEND_URL",
        "PIONEER_GUILD_ID",
        "PIONEER_TASK_ID",
        "PIONEER_AUTH_TOKEN",
        "PIONEER_PUBLISH_BRANCH",
    ]:
        monkeypatch.delenv(key, raising=False)
    assert publish.main(["-m", "checkpoint"]) == 1
    assert "PIONEER_" in capsys.readouterr().err


async def test_user_authored_commit_is_signed_with_user_as_co_author(publisher, monkeypatch):
    root, server, context = publisher
    real_git = publish._git
    pushed = []

    async def no_push(args, **kwargs):
        if args[0] == "push":
            pushed.append(args)
            return b""
        return await real_git(args, **kwargs)

    monkeypatch.setattr(publish, "_git", no_push)
    context = dataclasses.replace(
        context, author=("Ada", "ada@example.com"), committer=("app[bot]", "1+app@x")
    )
    (root / "original.txt").write_text("changed")
    await publish.publish_checkpoint(root, context, "by ada")
    # Explicit identities make GitHub skip signing, so none are sent and no Git fallback runs.
    assert not pushed
    body = server.seen_commit_bodies[-1]
    assert "author" not in body and "committer" not in body
    assert "\n\nCo-authored-by: Ada <ada@example.com>\nPioneer-Task: " in body["message"]
    task_view = f"{context.backend_url}/task/{context.task_id}/log"
    assert f"\nPioneer-Task: {context.task_id}\nTask-View: {task_view}\n" in body["message"]


async def test_commit_without_identity_sends_no_author(publisher):
    root, server, context = publisher
    (root / "original.txt").write_text("changed")
    await publish.publish_checkpoint(root, context, "plain")
    assert "author" not in server.seen_commit_bodies[-1]


async def test_user_authored_commit_rejected_when_committer_is_not_the_app(publisher):
    root, server, context = publisher
    context = dataclasses.replace(context, author=("Ada", "ada@example.com"))
    server.commit_committer = "someone-else"
    (root / "original.txt").write_text("changed")
    with pytest.raises(publish.PublishError, match="committer"):
        await publish.publish_checkpoint(root, context, "bad")


async def test_unsigned_fallback_authors_as_user_and_commits_as_bot(
    publisher, monkeypatch, tmp_path_factory
):
    root, server, context = publisher
    remote = tmp_path_factory.mktemp("author-remote") / "repo.git"
    git(root, "init", "--bare", str(remote))
    real_git = publish._git

    async def local_push(args, **kwargs):
        if args[0] == "push":
            return git(kwargs["cwd"], "push", str(remote), args[-1]).encode()
        return await real_git(args, **kwargs)

    monkeypatch.setattr(publish, "_git", local_push)
    server.credentials_status = 503
    context = dataclasses.replace(
        context, author=("Ada", "ada@example.com"), committer=("bot", "bot@example.com")
    )
    (root / "original.txt").write_text("changed")
    await publish.publish_checkpoint(root, context, "unsigned by ada")
    assert git(root, "log", "-1", "--format=%an <%ae>|%cn <%ce>") == (
        "Ada <ada@example.com>|bot <bot@example.com>"
    )


async def test_publishes_to_checked_out_branch_not_only_task_branch(publisher, monkeypatch):
    root, server, context = publisher
    server.credentials_status = 503
    git(root, "checkout", "-b", "feature/other")
    (root / "original.txt").write_text("other branch")
    real_git = publish._git
    pushes = []

    async def git_with_push(args, **kwargs):
        if args[0] == "push":
            pushes.append(args[-1])
            return b""
        return await real_git(args, **kwargs)

    monkeypatch.setattr(publish, "_git", git_with_push)
    assert await publish.publish_checkpoint(root, context, "other") == "pushed"
    assert pushes == ["HEAD:refs/heads/feature/other"]
