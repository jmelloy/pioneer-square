"""Refresh destination-scoped PR credentials and App publication credentials per operation."""

import json
import urllib.error
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, call

import httpx
import pytest
from pioneer_worker import github_pr, publish

from .test_publish import git
from .test_publish import publisher as publisher
from .test_publish import workspace as workspace


def response(body):
    result = MagicMock()
    result.read.return_value = json.dumps(body).encode()
    result.__enter__.return_value = result
    return result


async def test_existing_pr_resolves_origin_before_read_credential(monkeypatch):
    run_git = AsyncMock(return_value=(0, "git@github.com:actual/repo.git", ""))
    monkeypatch.setattr(github_pr.git_ops, "run_git", run_git)

    async def credential(repo, operation):
        run_git.assert_awaited_once()
        assert (repo, operation) == ("actual/repo", "read")
        return "fresh-read"

    provider = AsyncMock(side_effect=credential)
    requests = []

    def urlopen(request, **kwargs):
        requests.append(request)
        return response([{"html_url": "existing-pr"}])

    monkeypatch.setattr(github_pr.urllib.request, "urlopen", urlopen)
    assert (
        await github_pr.find_existing_pr(
            branch="task", worktree_path="/wt", token="stale", credential_provider=provider
        )
        == "existing-pr"
    )
    assert requests[0].full_url.startswith("https://api.github.com/repos/actual/repo/pulls?")
    assert requests[0].get_header("Authorization") == "Bearer fresh-read"


@pytest.mark.parametrize("from_origin", [False, True])
async def test_open_pr_resolves_destination_write_credential(monkeypatch, from_origin):
    run_git = AsyncMock(return_value=(0, "https://github.com/origin/repo.git", ""))
    monkeypatch.setattr(github_pr.git_ops, "run_git", run_git)
    provider = AsyncMock(return_value="fresh-write")
    requests = []

    def urlopen(request, **kwargs):
        requests.append(request)
        return response({"html_url": "new-pr"})

    monkeypatch.setattr(github_pr.urllib.request, "urlopen", urlopen)
    task = {} if from_origin else {"issue_repo": "issue/repo"}
    assert (
        await github_pr.open_pr(
            task=task,
            branch="task",
            worktree_path="/wt",
            token=None,
            emit=AsyncMock(),
            credential_provider=provider,
        )
        == "new-pr"
    )
    destination = "origin/repo" if from_origin else "issue/repo"
    provider.assert_awaited_once_with(destination, "write")
    assert requests[0].full_url == f"https://api.github.com/repos/{destination}/pulls"
    assert requests[0].get_header("Authorization") == "Bearer fresh-write"
    assert run_git.await_count == int(from_origin)


async def test_pr_422_refreshes_read_credential_for_creation_destination(monkeypatch):
    provider = AsyncMock(side_effect=["fresh-write", "fresh-read"])
    requests = []
    run_git = AsyncMock()
    monkeypatch.setattr(github_pr.git_ops, "run_git", run_git)

    def urlopen(request, **kwargs):
        requests.append(request)
        if request.get_method() == "POST":
            raise urllib.error.HTTPError(request.full_url, 422, "exists", {}, BytesIO())
        return response([{"html_url": "existing-pr"}])

    monkeypatch.setattr(github_pr.urllib.request, "urlopen", urlopen)
    assert (
        await github_pr.open_pr(
            task={"issue_repo": "destination/repo"},
            branch="task",
            worktree_path="/wt",
            token="stale",
            emit=AsyncMock(),
            credential_provider=provider,
        )
        == "existing-pr"
    )
    assert provider.await_args_list == [
        call("destination/repo", "write"),
        call("destination/repo", "read"),
    ]
    assert [req.get_header("Authorization") for req in requests] == [
        "Bearer fresh-write",
        "Bearer fresh-read",
    ]
    assert all("/repos/destination/repo/pulls" in req.full_url for req in requests)
    run_git.assert_not_awaited()


@pytest.mark.parametrize("operation", ["read", "write", "422-read"])
async def test_pr_backend_denial_propagates_without_static_fallback(monkeypatch, operation):
    denial = urllib.error.HTTPError("https://backend.invalid", 403, "denied", {}, BytesIO())
    provider = AsyncMock(side_effect=["write-token", denial] if operation == "422-read" else denial)
    urlopen = MagicMock(
        side_effect=urllib.error.HTTPError("https://github.com", 422, "exists", {}, BytesIO())
    )
    monkeypatch.setattr(github_pr.urllib.request, "urlopen", urlopen)
    with pytest.raises(urllib.error.HTTPError) as exc:
        if operation == "read":
            await github_pr.find_existing_pr(
                branch="task",
                worktree_path="/wt",
                token="stale",
                credential_provider=provider,
                repo="owner/repo",
            )
        else:
            await github_pr.open_pr(
                task={"issue_repo": "owner/repo"},
                branch="task",
                worktree_path="/wt",
                token="stale",
                emit=AsyncMock(),
                credential_provider=provider,
            )
    assert exc.value is denial
    assert urlopen.call_count == int(operation == "422-read")


async def test_signed_publication_refreshes_same_app_before_every_network_operation(
    publisher, monkeypatch
):
    root, server, context = publisher
    original_request = server.request
    original_git = publish._git
    events = []
    issued = []
    fallback = AsyncMock(side_effect=AssertionError("unsigned credential must stay lazy"))

    def request(req):
        if req.url.path == "/auth/github/publish-token":
            result = original_request(req)
            token = f"fresh-app-{len(issued)}"
            issued.append(token)
            events.append(("credential", token))
            return httpx.Response(200, json={**result.json(), "access_token": token})
        token = req.headers["Authorization"].removeprefix("Bearer ")
        assert token == issued[-1]
        events.append(("github", token))
        req.headers["Authorization"] = "Bearer installation-secret"
        return original_request(req)

    async def network_git(args, **kwargs):
        if args[0] == "fetch":
            assert kwargs["token"] == issued[-1]
            events.append(("fetch", kwargs["token"]))
        return await original_git(args, **kwargs)

    monkeypatch.setattr(server, "request", request)
    monkeypatch.setattr(publish, "_git", network_git)
    for message in ("first", "second"):
        (root / "original.txt").write_text(message)
        assert (
            await publish.publish_checkpoint(root, context, message, fallback_token=fallback)
            == "pushed"
        )
    assert {kind for kind, _ in events} == {"credential", "github", "fetch"}
    assert len(events) == 2 * len(issued)
    for credential, network in zip(events[::2], events[1::2], strict=True):
        assert credential[0] == "credential"
        assert network[0] in ("github", "fetch")
        assert credential[1] == network[1]
    fallback.assert_not_awaited()


@pytest.mark.parametrize("failure", ["denial", "identity-change"])
async def test_signed_refresh_denial_or_identity_change_never_falls_back(
    publisher, monkeypatch, failure
):
    root, server, context = publisher
    original_request = server.request
    credentials_count = 0
    fallback = AsyncMock()

    def request(req):
        nonlocal credentials_count
        if req.url.path == "/auth/github/publish-token":
            credentials_count += 1
            if credentials_count == 2:
                if failure == "denial":
                    return httpx.Response(403, json={"detail": "denied"})
                return httpx.Response(
                    200, json={"access_token": "other-app", "username": "other[bot]"}
                )
        return original_request(req)

    monkeypatch.setattr(server, "request", request)
    monkeypatch.setattr(publish, "_publish_unsigned", fallback)
    (root / "original.txt").write_text("preserve me")
    with pytest.raises(publish.PublishError, match="403|changed GitHub App identity"):
        await publish.publish_checkpoint(root, context, "checkpoint")
    fallback.assert_not_awaited()
    assert not server.commits
    assert git(root, "rev-parse", "HEAD") == server.base
    assert (root / "original.txt").read_text() == "preserve me"


@pytest.mark.parametrize("denied", [False, True])
async def test_unsigned_publication_resolves_provider_only_at_push(publisher, monkeypatch, denied):
    root, server, context = publisher
    server.credentials_status = 503
    monkeypatch.setenv("GH_TOKEN", "ambient-must-not-be-used")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-must-not-be-used")
    original_git = publish._git
    events = []

    async def credential():
        assert git(root, "status", "--porcelain") == ""
        events.append("credential")
        if denied:
            raise PermissionError("backend denied")
        return "fresh-fallback"

    provider = AsyncMock(side_effect=credential)

    async def network_git(args, **kwargs):
        if args[0] == "push":
            events.append("push")
            assert kwargs["token"] == "fresh-fallback"
            return b""
        return await original_git(args, **kwargs)

    monkeypatch.setattr(publish, "_git", network_git)
    (root / "original.txt").write_text("unsigned progress")
    if denied:
        with pytest.raises(PermissionError, match="backend denied"):
            await publish.publish_checkpoint(root, context, "checkpoint", fallback_token=provider)
        assert events == ["credential"]
        assert git(root, "show", "HEAD:original.txt") == "unsigned progress"
    else:
        assert (
            await publish.publish_checkpoint(root, context, "checkpoint", fallback_token=provider)
            == "pushed"
        )
        assert events == ["credential", "push"]
    provider.assert_awaited_once_with()


async def test_unsigned_no_changes_does_not_resolve_provider(publisher):
    root, server, context = publisher
    server.credentials_status = 503
    provider = AsyncMock(side_effect=AssertionError("no push, no credential"))
    assert (
        await publish.publish_checkpoint(root, context, "unchanged", fallback_token=provider)
        == "nothing"
    )
    provider.assert_not_awaited()


async def test_push_branch_passes_fallback_provider_without_resolving(monkeypatch):
    provider = AsyncMock(side_effect=AssertionError("must stay lazy"))
    checkpoint = AsyncMock(return_value="pushed")
    monkeypatch.setattr(publish, "publish_checkpoint", checkpoint)
    context = publish.PublishContext("http://backend", "guild", "task", "worker", "branch")
    assert (
        await github_pr.push_branch(
            worktree_path="/wt", context=context, emit=AsyncMock(), token=provider
        )
        == "pushed"
    )
    assert checkpoint.await_args.kwargs["fallback_token"] is provider
    provider.assert_not_awaited()
