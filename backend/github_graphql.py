"""Fully paginated, read-only observations; never fabricate webhook deliveries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx

PAGE_INFO = "pageInfo { hasNextPage endCursor }"
COMMON = """
    id number url title body state createdAt updatedAt closedAt
    author { login } milestone { title }
"""
COMMENT = "id body createdAt updatedAt url author { login }"
CI_CONTEXT = """
    __typename
    ... on CheckRun { id name status conclusion startedAt completedAt detailsUrl }
    ... on StatusContext { id context state createdAt targetUrl }
"""


class GraphQLError(RuntimeError):
    """Incomplete/unauthorized observations must not advance reconciliation state."""


class GraphQLRateLimited(GraphQLError):
    def __init__(self, retry_at: datetime):
        super().__init__("GitHub GraphQL rate limit exhausted")
        self.retry_at = retry_at


async def query(client: httpx.AsyncClient, document: str, **variables) -> dict:
    # Ask for the installation budget on every page, not just the initial object.
    document = document.rsplit("}", 1)[0] + " rateLimit { remaining resetAt cost } }"
    response = await client.post(
        "https://api.github.com/graphql",
        json={
            "query": document,
            "variables": variables,
        },
    )
    response.raise_for_status()
    result = response.json()
    data = result.get("data") or {}
    budget = data.get("rateLimit") or {}
    if budget.get("remaining") == 0:
        raise GraphQLRateLimited(datetime.fromisoformat(budget["resetAt"].replace("Z", "+00:00")))
    if any(error.get("type") == "RATE_LIMITED" for error in result.get("errors", [])):
        raise GraphQLRateLimited(datetime.now(UTC) + timedelta(hours=1))
    if result.get("errors") or not isinstance(result.get("data"), dict):
        # Do not log bodies, tokens or partial private data from GitHub errors.
        raise GraphQLError("GitHub returned an incomplete GraphQL response")
    return result["data"]


async def connection(client, node_id: str, typename: str, field: str, fields: str) -> list[dict]:
    """Page each connection independently, including nested thread comments/CI."""
    document = f"""query($id: ID!, $after: String) {{
      node(id: $id) {{ ... on {typename} {{
        {field}(first: 100, after: $after) {{ nodes {{ {fields} }} {PAGE_INFO} }}
      }} }}
    }}"""
    nodes = []
    cursor = None
    while True:
        data = await query(client, document, id=node_id, after=cursor)
        node = data.get("node")
        if node is None or node.get(field) is None:
            raise GraphQLError(f"Inaccessible {typename}.{field}")
        page = node[field]
        if any(item is None for item in page["nodes"]):
            raise GraphQLError("Null connection node")
        nodes.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            return nodes
        next_cursor = page["pageInfo"]["endCursor"]
        if not next_cursor or next_cursor == cursor:
            raise GraphQLError("Non-advancing GraphQL cursor")
        cursor = next_cursor


async def fetch_observation(client: httpx.AsyncClient, repo: str, number: int, kind: str) -> dict:
    """Read one watched object, including child edits/CI independent of updatedAt."""
    owner, name = repo.split("/", 1)
    if kind not in {"issue", "pullRequest"}:
        raise ValueError("Invalid GitHub object kind")
    extra = (
        """
        merged mergedAt isDraft headRefOid headRefName baseRefName reviewDecision
        commits(last: 1) { nodes { commit { id oid statusCheckRollup { state } } } }
    """
        if kind == "pullRequest"
        else ""
    )
    data = await query(
        client,
        f"""query($owner: String!, $name: String!, $number: Int!) {{
      repository(owner: $owner, name: $name) {{
        {kind}(number: $number) {{ {COMMON} {extra} }}
      }}
    }}""",
        owner=owner,
        name=name,
        number=number,
    )
    repository = data.get("repository")
    node = repository.get(kind) if repository else None
    if node is None:
        raise GraphQLError("Watched object is inaccessible")
    typename = "PullRequest" if kind == "pullRequest" else "Issue"
    for field, fields in (("labels", "name"), ("assignees", "login"), ("comments", COMMENT)):
        node[field] = await connection(client, node["id"], typename, field, fields)
    if kind == "pullRequest":
        node["reviews"] = await connection(
            client,
            node["id"],
            typename,
            "reviews",
            "id state body submittedAt updatedAt author { login }",
        )
        node["reviewRequests"] = await connection(
            client,
            node["id"],
            typename,
            "reviewRequests",
            "requestedReviewer { __typename ... on User { login } ... on Team { slug } }",
        )
        threads = await connection(client, node["id"], typename, "reviewThreads", "id isResolved")
        for thread in threads:
            thread["comments"] = await connection(
                client, thread["id"], "PullRequestReviewThread", "comments", COMMENT
            )
        node["reviewThreads"] = threads
        node["checks"] = []
        commits = node["commits"]["nodes"]
        if commits:
            commit = commits[0]["commit"]
            rollup = commit.get("statusCheckRollup")
            if rollup is not None:
                # StatusCheckRollup isn't a Node: page its contexts through the current commit.
                cursor = None
                while True:
                    data = await query(
                        client,
                        f"""query($id: ID!, $after: String) {{
                      node(id: $id) {{ ... on Commit {{ oid statusCheckRollup {{
                        state contexts(first: 100, after: $after) {{ nodes {{ {CI_CONTEXT} }} {PAGE_INFO} }}
                      }} }} }}
                    }}""",
                        id=commit["id"],
                        after=cursor,
                    )
                    current = data.get("node")
                    if (
                        not current
                        or current["oid"] != node["headRefOid"]
                        or current.get("statusCheckRollup") is None
                    ):
                        raise GraphQLError("Current-head CI became inaccessible")
                    page = current["statusCheckRollup"]["contexts"]
                    if any(item is None for item in page["nodes"]):
                        raise GraphQLError("Null CI context")
                    node["checks"].extend(page["nodes"])
                    if not page["pageInfo"]["hasNextPage"]:
                        break
                    next_cursor = page["pageInfo"]["endCursor"]
                    if not next_cursor or cursor == next_cursor:
                        raise GraphQLError("Non-advancing CI cursor")
                    cursor = next_cursor
    return node


def cache_payload(node: dict) -> dict:
    """Translate GraphQL explicitly; cache upserts consume REST-shaped values."""
    return {
        "number": node["number"],
        "html_url": node["url"],
        "title": node["title"],
        "body": node.get("body"),
        "state": "open" if node["state"] == "OPEN" else "closed",
        "user": node.get("author"),
        "labels": node["labels"],
        "assignees": node["assignees"],
        "milestone": node.get("milestone"),
        "created_at": node["createdAt"],
        "updated_at": node["updatedAt"],
        "closed_at": node.get("closedAt"),
        "merged": node.get("merged", False),
        "merged_at": node.get("mergedAt"),
        "draft": node.get("isDraft", False),
        "head": {"sha": node.get("headRefOid"), "ref": node.get("headRefName")},
        "base": {"ref": node.get("baseRefName")},
        "graphql": node,
    }
