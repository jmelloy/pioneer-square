"""Public issues API contracts, using a fake GitHub transport (no live credentials)."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from routes import issues


@pytest.fixture
async def api_client(monkeypatch):
    requests = []
    items = [
        {
            "id": n,
            "number": n,
            "title": f"Issue {n}",
            "state": "open",
            "created_at": "2026-01-01",
            "body": "large description " * 1000,
            "comments": 20,
            "user": {"login": "person", "lots_of_metadata": "x" * 1000},
            "labels": [{"id": 1, "name": "bug", "color": "ffffff", "description": "x" * 500}],
        }
        for n in range(1, 133)
    ]

    def handler(request):
        requests.append(request)
        params = request.url.params
        state = params["state"]
        count = (
            {"open": 125, "closed": 7, "all": 132}[state]
            if request.url.path.endswith("issues")
            else 3
        )
        per_page = int(params["per_page"])
        page = int(params["page"])
        data = items[:count][(page - 1) * per_page : page * per_page]
        headers = {}
        last = (count + per_page - 1) // per_page
        if page < last:
            headers["Link"] = f'<https://api.github.com/items?page={last}>; rel="last"'
        return httpx.Response(200, json=data, headers=headers)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        issues.httpx, "AsyncClient", lambda **_: real_client(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(issues, "_get_github_token", AsyncMock(return_value="token"))
    app = FastAPI()
    app.include_router(issues.router)
    app.dependency_overrides[issues.require_user] = lambda: "user"
    app.dependency_overrides[issues.get_db_dep] = lambda: None
    async with real_client(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, requests, items


async def test_defaults_are_bounded_open_summaries(api_client):
    client, requests, items = api_client
    res = await client.get("/api/issues/jmelloy/pioneer-square")
    assert res.status_code == 200
    data = res.json()
    assert (data["total_count"], data["limit"], data["offset"], data["has_more"]) == (
        125,
        50,
        0,
        True,
    )
    assert len(data["issues"]) == 50
    assert all(r.url.params["state"] == "open" for r in requests)
    assert len(requests) == 2
    assert all(not {"body", "description", "comments", "user"} & i.keys() for i in data["issues"])
    assert "description" not in data["issues"][0]["labels"][0]
    assert len(res.content) < len(json.dumps(items).encode()) * 0.2


async def test_include_and_all_state(api_client):
    client, requests, items = api_client
    res = await client.get(
        "/api/issues/jmelloy/pioneer-square?state=all&include=description,body,comments"
    )
    assert res.json()["total_count"] == 132
    assert len(res.json()["issues"]) == 50
    issue = res.json()["issues"][0]
    assert issue["description"] == issue["body"] == items[0]["body"]
    assert issue["comments"] == 20
    assert all(r.url.params["state"] == "all" for r in requests)


async def test_description_alone_does_not_include_body_or_comments(api_client):
    client, _, items = api_client
    data = (await client.get("/api/issues/o/r?include=description&limit=1")).json()
    assert len(data["issues"]) == 1
    assert data["issues"][0]["description"] == items[0]["body"]
    assert not {"body", "comments"} & data["issues"][0].keys()


@pytest.mark.parametrize(
    "offset,expected,more", [(95, list(range(96, 126)), False), (125, [], False), (1000, [], False)]
)
async def test_offset_across_pages_and_past_end(api_client, offset, expected, more):
    client, requests, _ = api_client
    data = (await client.get(f"/api/issues/o/r?offset={offset}")).json()
    assert [i["number"] for i in data["issues"]] == expected
    assert data["has_more"] == more
    assert len(requests) <= 3


@pytest.mark.parametrize(
    "query,status",
    [
        ("limit=0", 422),
        ("limit=101", 422),
        ("offset=-1", 422),
        ("state=bad", 422),
        ("include=unknown", 400),
    ],
)
async def test_invalid_queries(api_client, query, status):
    client, requests, _ = api_client
    assert (await client.get(f"/api/issues/o/r?{query}")).status_code == status
    assert not requests


@pytest.mark.parametrize("failed_request", [None, 0, 1, 2, 3])
async def test_counts_run_concurrently_and_propagate_failures(
    api_client, monkeypatch, failed_request
):
    client, _, _ = api_client
    started = []
    completed = []
    all_started = asyncio.Event()

    async def get_page(client, url, headers):
        index = len(started)
        started.append(url)
        if len(started) == 4:
            all_started.set()
        await asyncio.wait_for(all_started.wait(), timeout=1)
        if index == failed_request:
            completed.append(url)
            return httpx.Response(429, text="rate limited")
        await asyncio.sleep(0)
        completed.append(url)
        return httpx.Response(200, json=[{}])

    monkeypatch.setattr(issues, "get_issue_page", get_page)
    res = await client.get("/api/issues/o/r/counts")
    assert len(set(started)) == len(completed) == 4
    if failed_request is None:
        assert res.status_code == 200
        assert res.json() == {
            "open": 1,
            "closed": 1,
            "all": 2,
            "issues": {"open": 0, "closed": 0, "all": 0},
            "pulls": {"open": 1, "closed": 1, "all": 2},
        }
    else:
        assert res.status_code == 429
        assert res.json() == {
            "detail": "GitHub rate limit reached for o/r; retry in a few minutes."
        }


async def test_counts_with_cursor_pagination(api_client, monkeypatch):
    client, requests, _ = api_client
    cursor_requests = []

    async def get_page(client, url, headers):
        parsed = httpx.URL(url)
        if parsed.path.endswith("/issues"):
            count = 5 if parsed.params["state"] == "open" else 1195
            per_page = int(parsed.params["per_page"])
            start = int(parsed.params.get("after", "0"))
            end = min(start + per_page, count)
            links = {}
            if end < count:
                next_url = parsed.copy_set_param("after", str(end))
                links["Link"] = f'<{next_url}>; rel="next"'
            if per_page == 100:
                cursor_requests.append(url)
            return httpx.Response(200, json=[{}] * (end - start), headers=links)
        if parsed.params["state"] == "open":
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json=[{}],
            headers={"Link": f'<{url.replace("page=1", "page=994")}>; rel="last"'},
        )

    monkeypatch.setattr(issues, "get_issue_page", get_page)
    response = await client.get("/api/issues/o/r/counts")
    assert response.status_code == 200
    data = response.json()
    assert data == {
        "open": 5,
        "closed": 1195,
        "all": 1200,
        "issues": {"open": 5, "closed": 201, "all": 206},
        "pulls": {"open": 0, "closed": 994, "all": 994},
    }
    for counts in (data, data["issues"], data["pulls"]):
        assert counts["all"] == counts["open"] + counts["closed"]
        assert all(counts[state] >= 0 for state in ("open", "closed", "all"))
    assert len(cursor_requests) == 13
    assert not requests


async def test_cursor_count_propagates_later_page_failure(api_client, monkeypatch):
    client, _, _ = api_client

    async def get_page(client, url, headers):
        parsed = httpx.URL(url)
        if "after" in parsed.params:
            return httpx.Response(429, text="rate limited")
        if parsed.path.endswith("/issues"):
            return httpx.Response(
                200,
                json=[{}],
                headers={"Link": f'<{url}&after=cursor>; rel="next"'},
            )
        return httpx.Response(200, json=[])

    monkeypatch.setattr(issues, "get_issue_page", get_page)
    response = await client.get("/api/issues/o/r/counts")
    assert response.status_code == 429
    assert "rate limit" in response.json()["detail"]


async def test_counts_are_small_and_separate_prs(api_client):
    client, requests, _ = api_client
    res = await client.get("/api/issues/o/r/counts")
    assert res.json() == {
        "open": 125,
        "closed": 7,
        "all": 132,
        "issues": {"open": 122, "closed": 4, "all": 126},
        "pulls": {"open": 3, "closed": 3, "all": 6},
    }
    assert len(res.content) < 250
    assert len(requests) == 4
    assert all(r.url.params["per_page"] == "1" for r in requests)
