"""Projected PR wire contracts, using GitHub stubs without a database."""

from unittest.mock import AsyncMock

import httpx
import pytest
from database import get_db_dep
from fastapi import FastAPI
from pydantic import ValidationError
from routes import pull_requests
from starlette.testclient import TestClient
from test_pull_requests import SHA, FakeGitHub, _file

BASE = "/guilds/pr-review/tasks/t-pr/pull-request"
ROUTE = "/guilds/{guild_id}/tasks/{task_id}/pull-request"
FILE_FIELDS = {"path", "previous_path", "status", "additions", "deletions"}
COMMENT_FIELDS = {
    "id",
    "author",
    "body",
    "line",
    "original_line",
    "side",
    "file_level",
    "in_reply_to_id",
    "created_at",
}


@pytest.fixture
def pr_client(monkeypatch):
    app = FastAPI()
    app.include_router(pull_requests.router)
    app.dependency_overrides[get_db_dep] = lambda: None
    for route in pull_requests.router.routes:
        for dependency in route.dependant.dependencies:
            if dependency.name == "github_user_id":
                app.dependency_overrides[dependency.call] = lambda: "viewer"
    monkeypatch.setattr(pull_requests, "_linked_pull", AsyncMock(return_value=("team/repo", 7)))
    github = FakeGitHub()
    client_class = httpx.AsyncClient

    async def client_for(db, user_id):
        return client_class(transport=httpx.MockTransport(github))

    monkeypatch.setattr(pull_requests, "_client_for", client_for)
    with TestClient(app) as client:
        yield client, github


def test_summary_response_preserves_projection_and_open_states(pr_client):
    client, github = pr_client
    github.files = [[_file("app.py", status="future-file-status")]]
    github.checks = httpx.Response(
        200, json={"check_runs": [{"name": "ci", "status": "future-check-state"}]}
    )

    response = client.get(BASE)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "repo": "team/repo",
        "number": 7,
        "title": "Change",
        "state": "open",
        "url": "https://github.com/team/repo/pull/7",
        "base": "main",
        "head": "feature",
        "head_sha": SHA,
        "files": [
            {
                "path": "app.py",
                "previous_path": None,
                "status": "future-file-status",
                "additions": 1,
                "deletions": 1,
            }
        ],
        "changed_files": 1,
        "files_truncated": False,
        "checks": {
            "items": [{"name": "ci", "state": "future-check-state", "url": None}],
            "unavailable": [],
            "truncated": False,
        },
    }


@pytest.mark.parametrize("timestamp", [None, "2026-01-02T03:04:05Z", "2026-01-02T03:04:05+00:00"])
def test_file_response_preserves_nulls_and_timestamp_strings(pr_client, timestamp):
    client, github = pr_client
    github.files = [[_file("app.py", patch=None, additions=0, deletions=0, status="copied")]]
    github.comments = [[{"id": 1, "path": "app.py", "created_at": timestamp}]]

    response = client.get(BASE + "/file", params={"path": "app.py", "head_sha": SHA})

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "path": "app.py",
        "previous_path": None,
        "status": "copied",
        "additions": 0,
        "deletions": 0,
        "head_sha": SHA,
        "diff_state": "unchanged",
        "patch": None,
        "comments": [
            {
                "id": 1,
                "author": None,
                "body": "",
                "line": None,
                "original_line": None,
                "side": None,
                "file_level": False,
                "in_reply_to_id": None,
                "created_at": timestamp,
            }
        ],
        "comments_truncated": False,
    }


def test_summary_filters_unprojected_fields_at_each_level(pr_client, monkeypatch):
    client, github = pr_client
    github.checks = httpx.Response(200, json={"check_runs": [{"name": "ci", "status": "queued"}]})
    expected = client.get(BASE).json()
    payload = {
        **expected,
        "internal": "private",
        "files": [{**expected["files"][0], "internal": "private"}],
        "checks": {
            **expected["checks"],
            "internal": "private",
            "items": [{**expected["checks"]["items"][0], "internal": "private"}],
        },
    }
    monkeypatch.setattr(pull_requests, "_snapshot", AsyncMock(return_value=payload))

    assert client.get(BASE).json() == expected


def test_file_filters_unprojected_file_and_comment_fields(pr_client, monkeypatch):
    client, github = pr_client
    github.comments = [[{"id": 1, "path": "app.py"}]]
    params = {"path": "app.py", "head_sha": SHA}
    expected = client.get(BASE + "/file", params=params).json()
    project_file, project_comment = pull_requests._file, pull_requests._comment
    monkeypatch.setattr(
        pull_requests, "_file", lambda row: {**project_file(row), "internal": "private"}
    )
    monkeypatch.setattr(
        pull_requests, "_comment", lambda row: {**project_comment(row), "internal": "private"}
    )

    assert client.get(BASE + "/file", params=params).json() == expected


@pytest.mark.parametrize("suffix", ["", "/file"])
@pytest.mark.parametrize(
    "failure,status,code",
    [
        (401, 424, "pull_github_reconnect"),
        (403, 424, "pull_access_lost"),
        (404, 424, "pull_access_lost"),
        (429, 429, "pull_rate_limited"),
        (500, 502, "pull_github_unavailable"),
    ],
)
def test_failure_responses_are_not_validated_as_success(pr_client, suffix, failure, status, code):
    client, github = pr_client
    github.failure = httpx.Response(failure, text="private upstream body")

    response = client.get(BASE + suffix, params={"path": "app.py", "head_sha": SHA})

    assert response.status_code == status
    assert set(response.json()) == {"detail"}
    assert response.json()["detail"]["code"] == code
    assert "private upstream body" not in response.text


@pytest.mark.parametrize("suffix", ["", "/file"])
def test_changed_head_keeps_conflict_response(pr_client, suffix):
    client, github = pr_client
    github.shas = [SHA, "b" * 40, SHA, "b" * 40]

    response = client.get(BASE + suffix, params={"path": "app.py", "head_sha": SHA})

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "pull_head_changed"


@pytest.mark.parametrize(
    "suffix,model,fields",
    [
        (
            "",
            "PullRequestOut",
            {
                "repo",
                "number",
                "title",
                "state",
                "url",
                "base",
                "head",
                "head_sha",
                "files",
                "changed_files",
                "files_truncated",
                "checks",
            },
        ),
        (
            "/file",
            "PullRequestFileOut",
            FILE_FIELDS
            | {
                "head_sha",
                "diff_state",
                "patch",
                "comments",
                "comments_truncated",
            },
        ),
    ],
)
def test_openapi_exposes_only_required_projected_fields(pr_client, suffix, model, fields):
    client, _ = pr_client
    document = client.get("/openapi.json").json()
    schema = document["paths"][ROUTE + suffix]["get"]["responses"]["200"]
    assert schema["content"]["application/json"]["schema"] == {
        "$ref": f"#/components/schemas/{model}"
    }
    models = document["components"]["schemas"]
    for name, expected in [
        (model, fields),
        ("PullRequestFileSummaryOut", FILE_FIELDS),
        ("PullRequestCommentOut", COMMENT_FIELDS),
        ("PullRequestCheckOut", {"name", "state", "url"}),
        ("PullRequestChecksOut", {"items", "unavailable", "truncated"}),
    ]:
        assert set(models[name]["properties"]) == expected
        assert set(models[name]["required"]) == expected
    for name, field in [("PullRequestFileSummaryOut", "status"), ("PullRequestCheckOut", "state")]:
        assert models[name]["properties"][field] == {"type": "string", "title": field.title()}
    assert models["PullRequestCommentOut"]["properties"]["created_at"]["anyOf"] == [
        {"type": "string"},
        {"type": "null"},
    ]


@pytest.mark.parametrize(
    "model,payload,nullable",
    [
        (
            pull_requests.PullRequestFileSummaryOut,
            {
                "path": "app.py",
                "previous_path": None,
                "status": "modified",
                "additions": 1,
                "deletions": 0,
            },
            {"previous_path"},
        ),
        (
            pull_requests.PullRequestCheckOut,
            {"name": "ci", "state": "queued", "url": None},
            {"url"},
        ),
        (
            pull_requests.PullRequestCommentOut,
            {
                "id": 1,
                "author": None,
                "body": "",
                "line": None,
                "original_line": None,
                "side": None,
                "file_level": False,
                "in_reply_to_id": None,
                "created_at": None,
            },
            {"author", "line", "original_line", "side", "in_reply_to_id", "created_at"},
        ),
        (
            pull_requests.PullRequestFileOut,
            {
                "path": "app.py",
                "previous_path": None,
                "status": "modified",
                "additions": 0,
                "deletions": 0,
                "head_sha": SHA,
                "diff_state": "binary",
                "patch": None,
                "comments": [],
                "comments_truncated": False,
            },
            {"previous_path", "patch"},
        ),
    ],
)
def test_nullable_fields_remain_required(model, payload, nullable):
    assert model.model_validate(payload).model_dump() == payload
    for missing in nullable:
        with pytest.raises(ValidationError) as exc:
            model.model_validate({key: value for key, value in payload.items() if key != missing})
        assert exc.value.errors()[0]["loc"] == (missing,)
        assert exc.value.errors()[0]["type"] == "missing"
