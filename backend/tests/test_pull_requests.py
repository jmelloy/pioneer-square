"""Read-only pull request review for a task, with a stubbed GitHub."""

from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException, Response
from helpers import insert_guild, insert_task, make_auth_token
from models import Task
from routes import pull_requests
from sqlmodel.ext.asyncio.session import AsyncSession

SHA, NEW_SHA = "a" * 40, "b" * 40


def _file(name, *, patch="@@ -1 +1 @@\n-old\n+new", additions=1, deletions=1, status="modified"):
    row = {"filename": name, "status": status, "additions": additions, "deletions": deletions}
    if patch is not None:
        row["patch"] = patch
    return row


class FakeGitHub:
    def __init__(self):
        self.shas = [SHA]
        self.files = [[_file("app.py")]]
        self.comments = [[]]
        self.checks = httpx.Response(200, json={"check_runs": []})
        self.statuses = httpx.Response(200, json={"statuses": []})
        self.failure = None
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if self.failure:
            return self.failure
        path = request.url.path
        page = int(request.url.params.get("page", 1))
        if path == "/repos/team/repo/pulls/7":
            sha = self.shas.pop(0) if len(self.shas) > 1 else self.shas[0]
            return httpx.Response(
                200,
                json={
                    "title": "Change",
                    "state": "open",
                    "draft": False,
                    "merged": False,
                    "base": {"ref": "main"},
                    "head": {"ref": "feature", "sha": sha},
                    "changed_files": sum(map(len, self.files)),
                },
            )
        for suffix, pages in (("/files", self.files), ("/comments", self.comments)):
            if path == f"/repos/team/repo/pulls/7{suffix}":
                # The next link's host must never receive the token.
                link = '<https://evil.example/next>; rel="next"' if page < len(pages) else ""
                return httpx.Response(200, json=pages[page - 1], headers={"Link": link})
        if path.endswith("/check-runs"):
            return self.checks
        if path.endswith("/status"):
            return self.statuses
        raise AssertionError(f"Unexpected GitHub request {request.url}")


@pytest.fixture
def review(client, monkeypatch):
    http, db_url = client
    insert_guild(db_url, "pr-review")
    insert_task(
        db_url, "pr-review", "t-pr", pr_url="https://github.com/team/repo/pull/7", state="done"
    )
    insert_task(db_url, "pr-review", "t-none", issue_repo="team/repo", issue_number=7)
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    github = FakeGitHub()
    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        "routes.pull_requests.httpx.AsyncClient",
        lambda **kwargs: client_class(transport=httpx.MockTransport(github), **kwargs),
    )
    return http, db_url, headers, github


@pytest.mark.parametrize("file_view", [False, True])
async def test_pull_request_releases_reads_before_http(monkeypatch, file_view):
    github = FakeGitHub()
    github.files = [[_file("other.py")], [_file("app.py")]]
    github.comments = [[], []]
    client_class = httpx.AsyncClient
    async with AsyncSession(expire_on_commit=False) as db:
        rows = iter([Task(pr_url="https://github.com/team/repo/pull/7"), "viewer-token"])

        async def read(statement):
            if not db.in_transaction():
                await db.begin()
            return Mock(one_or_none=Mock(return_value=next(rows)))

        def fetch(request):
            assert not db.in_transaction()
            return github(request)

        monkeypatch.setattr(db, "exec", read)
        monkeypatch.setattr(
            pull_requests.httpx,
            "AsyncClient",
            lambda **kwargs: client_class(transport=httpx.MockTransport(fetch), **kwargs),
        )
        kwargs = dict(
            guild_id="pr-review",
            task_id="t-pr",
            response=Response(),
            github_user_id="viewer",
            db=db,
        )
        if file_view:
            result = await pull_requests.get_pull_request_file(
                **kwargs, path="app.py", head_sha=SHA
            )
            assert result["path"] == "app.py"
        else:
            result = await pull_requests.get_pull_request(**kwargs)
            assert len(result["files"]) == 2
        assert any(request.url.params.get("page") == "2" for request in github.requests)
        assert {request.headers["authorization"] for request in github.requests} == {
            "Bearer viewer-token"
        }


BASE = "/guilds/pr-review/tasks/t-pr/pull-request"


def _get(review, suffix="", **params):
    http, _, headers, _ = review
    return http.get(BASE + suffix, headers=headers, params=params)


def test_summary_uses_viewer_token_and_never_returns_it(review):
    github = review[3]
    github.checks = httpx.Response(
        200,
        json={
            "check_runs": [
                {"name": "tests", "status": "completed", "conclusion": "failure", "html_url": "u"},
                {"name": "lint", "status": "in_progress", "conclusion": None},
            ]
        },
    )
    github.statuses = httpx.Response(
        200, json={"statuses": [{"context": "ci/deploy", "state": "success", "target_url": "v"}]}
    )
    response = _get(review)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert (body["repo"], body["number"], body["state"]) == ("team/repo", 7, "open")
    assert (body["base"], body["head"], body["head_sha"]) == ("main", "feature", SHA)
    assert body["files"][0]["path"] == "app.py" and "patch" not in body["files"][0]
    assert [(c["name"], c["state"]) for c in body["checks"]["items"]] == [
        ("tests", "failure"),
        ("lint", "in_progress"),
        ("ci/deploy", "success"),
    ]
    assert body["checks"]["unavailable"] == [] and not body["files_truncated"]
    assert "gh_tok_fake" not in response.text
    assert {r.headers["authorization"] for r in github.requests} == {"Bearer gh_tok_fake"}
    assert {r.url.host for r in github.requests} == {"api.github.com"}


def test_unreadable_checks_are_named_not_empty(review):
    review[3].checks = httpx.Response(403, json={"message": "Resource not accessible"})
    checks = _get(review).json()["checks"]
    assert checks == {"items": [], "unavailable": ["check runs"], "truncated": False}


def test_head_change_during_summary_is_retried_once(review):
    github = review[3]
    github.shas = [SHA, NEW_SHA]
    assert _get(review).json()["head_sha"] == NEW_SHA
    github.shas = [SHA, NEW_SHA, SHA, NEW_SHA]
    response = _get(review)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "pull_head_changed"


@pytest.mark.parametrize("shas", [[NEW_SHA], [SHA, NEW_SHA]])
def test_changed_head_never_returns_a_diff(review, shas):
    review[3].shas = shas
    response = _get(review, "/file", path="app.py", head_sha=SHA)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "pull_head_changed"
    assert "patch" not in response.text


def test_file_and_paginated_comments(review):
    github = review[3]
    comment = {
        "path": "app.py",
        "body": "first",
        "user": {"login": "a"},
        "line": 1,
        "side": "RIGHT",
    }
    github.files = [[_file("other.py")], [_file("app.py")]]
    github.comments = [
        [{**comment, "id": 1}, {**comment, "id": 2, "path": "other.py"}],
        [{**comment, "id": 3, "body": "second", "line": None, "original_line": 4, "user": None}],
    ]
    body = _get(review, "/file", path="app.py", head_sha=SHA).json()
    assert body["diff_state"] == "text" and body["patch"].endswith("+new")
    assert [c["id"] for c in body["comments"]] == [1, 3]
    assert body["comments"][1]["original_line"] == 4 and body["comments"][1]["line"] is None
    assert not body["comments_truncated"]
    assert len(_get(review).json()["files"]) == 2


@pytest.mark.parametrize(
    "row,state",
    [
        (_file("f", patch=None, additions=0, deletions=0), "binary"),
        (_file("f", patch=None, additions=0, deletions=0, status="renamed"), "unchanged"),
        (_file("f", patch=None, additions=9000, deletions=0), "too_large"),
        (_file("f", additions=50), "truncated"),
    ],
)
def test_missing_and_partial_diffs_are_labelled(review, row, state):
    review[3].files = [[row]]
    body = _get(review, "/file", path="f", head_sha=SHA).json()
    assert body["diff_state"] == state


def test_large_patch_is_cut_at_a_line(review):
    count = pull_requests.MAX_PATCH_CHARS // 10
    patch = "@@ -0,0 +1 @@\n" + "\n".join(["+123456789012"] * count)
    review[3].files = [[_file("big", patch=patch, additions=count, deletions=0)]]
    body = _get(review, "/file", path="big", head_sha=SHA).json()
    assert body["diff_state"] == "truncated"
    assert len(body["patch"]) <= pull_requests.MAX_PATCH_CHARS
    assert body["patch"].endswith("\n+123456789012")


def test_file_no_longer_in_pull_request(review):
    response = _get(review, "/file", path="gone.py", head_sha=SHA)
    assert response.json()["detail"]["code"] == "pull_file_missing"


@pytest.mark.parametrize(
    "failure,status,code",
    [
        (httpx.Response(401), 424, "pull_github_reconnect"),
        (httpx.Response(403), 424, "pull_access_lost"),
        (httpx.Response(404), 424, "pull_access_lost"),
        (
            httpx.Response(403, headers={"X-GitHub-SSO": "required; url=https://x"}),
            424,
            "pull_sso_required",
        ),
        (httpx.Response(403, headers={"X-RateLimit-Remaining": "0"}), 429, "pull_rate_limited"),
        (httpx.Response(429), 429, "pull_rate_limited"),
        (httpx.Response(500, text="secret"), 502, "pull_github_unavailable"),
    ],
)
def test_github_failures_return_no_content(review, failure, status, code):
    assert _get(review).status_code == 200
    review[3].failure = failure
    for response in (_get(review), _get(review, "/file", path="app.py", head_sha=SHA)):
        assert response.status_code == status
        assert response.json()["detail"]["code"] == code
        assert set(response.json()) == {"detail"} and "secret" not in response.text


def test_rate_limited_checks_fail_the_snapshot(review):
    review[3].checks = httpx.Response(429)
    assert _get(review).status_code == 429


def test_task_without_pull_request(review):
    http, _, headers, github = review
    response = http.get("/guilds/pr-review/tasks/t-none/pull-request", headers=headers)
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "pull_not_linked"
    assert not github.requests


def test_guild_membership_and_task_scope(review):
    http, db_url, headers, github = review
    assert http.get(BASE).status_code == 401
    stranger = {"Authorization": f"Bearer {make_auth_token(db_url, 'stranger', 'stranger')}"}
    for suffix in ("", "/file?path=app.py&head_sha=x"):
        assert http.get(BASE + suffix, headers=stranger).status_code == 403
    insert_guild(db_url, "pr-other", owner_user_id="stranger")
    other = "/guilds/pr-other/tasks/t-pr/pull-request"
    assert http.get(other, headers=stranger).status_code == 404
    assert not github.requests


def test_missing_github_token_is_not_replaced_by_another_credential(review, monkeypatch):
    missing = AsyncMock(side_effect=HTTPException(401, "No GitHub token on file."))
    monkeypatch.setattr("routes.pull_requests._get_github_token", missing)
    response = _get(review)
    # Not 401: the app would treat that as its own session expiring.
    assert response.status_code == 424
    assert response.json()["detail"]["code"] == "pull_github_reconnect"
    assert not review[3].requests
