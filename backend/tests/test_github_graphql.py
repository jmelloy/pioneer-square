"""Pagination and failure semantics of the GraphQL fallback reader."""

import httpx
import pytest
from github_graphql import (
    GraphQLError,
    GraphQLRateLimited,
    cache_payload,
    connection,
    fetch_observation,
    query,
)


def base_node(**extra):
    return {
        "id": "PR1",
        "number": 7,
        "url": "https://github.com/org/repo/pull/7",
        "title": "Example",
        "body": "body",
        "state": "OPEN",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
        "closedAt": None,
        "author": {"login": "octocat"},
        "milestone": None,
        **extra,
    }


@pytest.mark.parametrize(
    "result", [{"errors": [{"message": "denied"}], "data": {"node": {}}}, {"data": None}]
)
async def test_partial_error_is_failure(result):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=result))
    ) as client:
        with pytest.raises(GraphQLError):
            await query(client, "query { viewer { login } }")


async def test_connection_pages_beyond_100():
    calls = []

    def respond(request):
        import json

        variables = json.loads(request.content)["variables"]
        calls.append(variables["after"])
        first = variables["after"] is None
        return httpx.Response(
            200,
            json={
                "data": {
                    "node": {
                        "comments": {
                            "nodes": [{"id": str(i)} for i in range(100)]
                            if first
                            else [{"id": "100"}],
                            "pageInfo": {
                                "hasNextPage": first,
                                "endCursor": "cursor" if first else None,
                            },
                        }
                    }
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert len(await connection(client, "PR1", "PullRequest", "comments", "id")) == 101
    assert calls == [None, "cursor"]


async def test_exhausted_budget_defers_even_with_http_200():
    result = {
        "data": {"node": {}, "rateLimit": {"remaining": 0, "resetAt": "2026-12-01T12:00:00Z"}}
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=result))
    ) as client:
        with pytest.raises(GraphQLRateLimited) as caught:
            await query(client, "query { viewer { login } }")
    assert caught.value.retry_at.isoformat() == "2026-12-01T12:00:00+00:00"


async def test_nonadvancing_cursor_rejected():
    result = {
        "data": {
            "node": {
                "comments": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": None}}
            }
        }
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=result))
    ) as client:
        with pytest.raises(GraphQLError, match="cursor"):
            await connection(client, "PR1", "PullRequest", "comments", "id")


async def test_hydrates_threads_and_both_ci_types_without_parent_update():
    import json

    calls = []
    node = base_node(
        merged=False,
        mergedAt=None,
        isDraft=False,
        headRefOid="sha",
        headRefName="branch",
        baseRefName="main",
        reviewDecision="CHANGES_REQUESTED",
        commits={
            "nodes": [
                {
                    "commit": {
                        "id": "COMMIT",
                        "oid": "sha",
                        "statusCheckRollup": {"state": "FAILURE"},
                    }
                }
            ]
        },
    )

    def respond(request):
        document = json.loads(request.content)["query"]
        calls.append(document)
        if "repository(owner:" in document:
            data = {"repository": {"pullRequest": node}}
        elif "... on Commit" in document:
            data = {
                "node": {
                    "oid": "sha",
                    "statusCheckRollup": {
                        "state": "FAILURE",
                        "contexts": {
                            "nodes": [
                                {"__typename": "CheckRun", "id": "C1", "conclusion": "FAILURE"},
                                {"__typename": "StatusContext", "id": "S1", "state": "ERROR"},
                            ],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        },
                    },
                }
            }
        else:
            field = next(
                name
                for name in (
                    "labels",
                    "assignees",
                    "comments",
                    "reviews",
                    "reviewRequests",
                    "reviewThreads",
                )
                if f"{name}(" in document
            )
            nodes = [{"id": "THREAD", "isResolved": False}] if field == "reviewThreads" else []
            if "PullRequestReviewThread" in document:
                nodes = [{"id": "INLINE", "body": "Fix it"}]
            data = {
                "node": {
                    field: {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}
                }
            }
        return httpx.Response(200, json={"data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await fetch_observation(client, "org/repo", 7, "pullRequest")
    assert [context["__typename"] for context in result["checks"]] == ["CheckRun", "StatusContext"]
    assert result["reviewThreads"][0]["comments"][0]["id"] == "INLINE"
    assert len(calls) == 9
    payload = cache_payload(result)
    assert payload["head"]["sha"] == "sha"
    assert payload["state"] == "open"
    assert payload["graphql"]["reviewDecision"] == "CHANGES_REQUESTED"


def test_merged_and_closed_issue_conversion():
    assert (
        cache_payload(base_node(state="MERGED", labels=[], assignees=[], merged=True))["state"]
        == "closed"
    )
    assert cache_payload(base_node(state="CLOSED", labels=[], assignees=[]))["state"] == "closed"


async def test_missing_repository_is_not_deletion():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"data": {"repository": None}})
        )
    ) as client:
        with pytest.raises(GraphQLError, match="inaccessible"):
            await fetch_observation(client, "org/repo", 7, "issue")
