"""GitHub issue proxy routes.

Proxies GitHub API calls for issue details, comments, and updates so the
frontend can use the backend's stored OAuth token rather than holding a
raw GitHub token in localStorage indefinitely.

Routes:
  GET  /api/issues/{owner}/{repo}
  GET  /api/issues/{owner}/{repo}/{issue_number}
  POST /api/issues/{owner}/{repo}/{issue_number}/comments
  PATCH /api/issues/{owner}/{repo}/{issue_number}
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Literal
from urllib.parse import parse_qs, urlparse

import httpx
from auth_deps import require_user
from database import get_db_dep
from fastapi import APIRouter, Depends, HTTPException, Query
from models import GithubToken
from pydantic import BaseModel
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from util.github_etag import get_issue_page

router = APIRouter()

GH_API = "https://api.github.com"


async def _get_github_token(github_user_id: str, db: AsyncSession) -> str:
    result = await db.exec(
        select(col(GithubToken.access_token)).where(
            col(GithubToken.github_user_id) == github_user_id
        )
    )
    token = result.one_or_none()
    if not token:
        raise HTTPException(status_code=401, detail="No GitHub token on file — please log in")
    return token


def _gh_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.v3+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


class CommentCreate(BaseModel):
    body: str


class IssueUpdate(BaseModel):
    title: str | None = None
    body: str | None = None


class IssueSummary(BaseModel):
    id: int
    number: int
    title: str
    state: str
    labels: list[dict] = []
    created_at: str
    updated_at: str | None = None
    url: str | None = None
    html_url: str | None = None
    pull_request: dict | None = None
    draft: bool = False
    sub_issues_summary: dict | None = None
    parent_issue_url: str | None = None
    body: str | None = None
    description: str | None = None
    comments: int | None = None


async def _issue_page(client, url, headers, repo_name):
    res = await get_issue_page(client, url, headers)
    if not res.is_success:
        limited = res.status_code == 429 or (
            res.status_code == 403 and res.headers.get("x-ratelimit-remaining") == "0"
        )
        if limited:
            detail = f"GitHub rate limit reached for {repo_name}; retry in a few minutes."
        elif res.status_code == 403:
            detail = f"GitHub denied access to {repo_name} (403)."
        elif res.status_code == 404:
            detail = f"{repo_name} was not found or is not accessible (404)."
        else:
            detail = f"GitHub error: {res.text[:200]}"
        raise HTTPException(status_code=res.status_code, detail=detail)
    return res


async def _issue_count(client, base_url, state, headers, repo_name):
    # Numbered pagination exposes the exact count with one item per page.
    res = await _issue_page(
        client, f"{base_url}?state={state}&per_page=1&page=1", headers, repo_name
    )
    last = res.links.get("last")
    if last:
        return int(parse_qs(urlparse(last["url"]).query)["page"][0])
    if "next" not in res.links:
        return len(res.json())
    # Cursor pagination has no last page; count full pages rather than undercounting as one.
    url = f"{base_url}?state={state}&per_page=100&page=1"
    total = 0
    while url:
        res = await _issue_page(client, url, headers, repo_name)
        total += len(res.json())
        url = res.links.get("next", {}).get("url")
    return total


@router.get("/api/issues/{owner}/{repo}/counts")
async def issue_counts(
    owner: str,
    repo: str,
    github_user_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db_dep),
):
    """Counts include PRs, like the list; separate breakdowns support the UI's kind tabs."""
    token = await _get_github_token(github_user_id, db)
    headers = _gh_headers(token)
    base = f"{GH_API}/repos/{owner}/{repo}"
    async with httpx.AsyncClient(timeout=15) as client:
        results = await asyncio.gather(
            *(
                _issue_count(client, f"{base}/{kind}", state, headers, f"{owner}/{repo}")
                for kind in ("issues", "pulls")
                for state in ("open", "closed")
            ),
            return_exceptions=True,
        )
        # Wait for every request before closing the shared client, even on failure.
        for result in results:
            if isinstance(result, BaseException):
                raise result
    counts = dict(zip(("open", "closed"), results[:2], strict=True))
    pulls = dict(zip(("open", "closed"), results[2:], strict=True))
    counts["all"] = counts["open"] + counts["closed"]
    pulls["all"] = pulls["open"] + pulls["closed"]
    return {**counts, "issues": {k: v - pulls[k] for k, v in counts.items()}, "pulls": pulls}


@router.get("/api/issues/{owner}/{repo}")
async def list_issues(
    owner: str,
    repo: str,
    state: Literal["open", "closed", "all"] = "open",
    github_user_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db_dep),
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    include: str = "",
):
    """Return a bounded page of summaries; opt into large fields explicitly."""
    fields = {field.strip() for field in include.split(",") if field.strip()}
    if fields - IssueSummary.model_fields.keys():
        raise HTTPException(status_code=400, detail="Unknown include field")
    token = await _get_github_token(github_user_id, db)
    headers = _gh_headers(token)
    issues = []
    base = f"{GH_API}/repos/{owner}/{repo}/issues"
    async with httpx.AsyncClient(timeout=15) as client:
        total = await _issue_count(client, base, state, headers, f"{owner}/{repo}")
        end = min(offset + limit, total)
        for page in range(offset // 100 + 1, (end - 1) // 100 + 2) if offset < end else []:
            url = f"{base}?state={state}&per_page=100&sort=created&direction=desc&page={page}"
            res = await _issue_page(client, url, headers, f"{owner}/{repo}")
            start = max(offset - (page - 1) * 100, 0)
            stop = min(end - (page - 1) * 100, 100)
            for issue in res.json()[start:stop]:
                data = {
                    k: v for k, v in issue.items() if k not in {"body", "description", "comments"}
                }
                # 'description' aliases GitHub's 'body' for API compatibility (#1545).
                for field in fields & {"body", "description", "comments"}:
                    data[field] = issue.get("body" if field == "description" else field)
                # Labels' descriptions can also contain large text; the list needs only these keys.
                data["labels"] = [
                    {k: label[k] for k in ("id", "name", "color") if k in label}
                    for label in issue.get("labels", [])
                ]
                issues.append(IssueSummary.model_validate(data).model_dump(exclude_unset=True))
    return {
        "issues": issues,
        "total_count": total,
        "has_more": offset + len(issues) < total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/api/issues/{owner}/{repo}/{issue_number}")
async def get_issue(
    owner: str,
    repo: str,
    issue_number: int,
    github_user_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db_dep),
):
    """Fetch issue details and all comments from GitHub."""
    token = await _get_github_token(github_user_id, db)
    headers = _gh_headers(token)
    async with httpx.AsyncClient(timeout=15) as client:
        issue_res = await client.get(
            f"{GH_API}/repos/{owner}/{repo}/issues/{issue_number}", headers=headers
        )
        if not issue_res.is_success:
            raise HTTPException(
                status_code=issue_res.status_code,
                detail=f"GitHub error: {issue_res.text[:200]}",
            )
        comments_res = await client.get(
            f"{GH_API}/repos/{owner}/{repo}/issues/{issue_number}/comments?per_page=100",
            headers=headers,
        )
        if not comments_res.is_success:
            raise HTTPException(
                status_code=comments_res.status_code,
                detail=f"GitHub error: {comments_res.text[:200]}",
            )
    return {"issue": issue_res.json(), "comments": comments_res.json()}


@router.post("/api/issues/{owner}/{repo}/{issue_number}/comments")
async def post_comment(
    owner: str,
    repo: str,
    issue_number: int,
    body: CommentCreate,
    github_user_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db_dep),
):
    """Post a new comment on the issue."""
    token = await _get_github_token(github_user_id, db)
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.post(
            f"{GH_API}/repos/{owner}/{repo}/issues/{issue_number}/comments",
            headers=_gh_headers(token),
            json={"body": body.body},
        )
    if not res.is_success:
        raise HTTPException(status_code=res.status_code, detail=f"GitHub error: {res.text[:200]}")
    return res.json()


@router.patch("/api/issues/{owner}/{repo}/{issue_number}")
async def update_issue(
    owner: str,
    repo: str,
    issue_number: int,
    update: IssueUpdate,
    github_user_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db_dep),
):
    """Update issue title and/or body."""
    token = await _get_github_token(github_user_id, db)
    payload = {k: v for k, v in update.model_dump().items() if v is not None}
    if not payload:
        raise HTTPException(status_code=400, detail="Nothing to update")
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.patch(
            f"{GH_API}/repos/{owner}/{repo}/issues/{issue_number}",
            headers=_gh_headers(token),
            json=payload,
        )
    if not res.is_success:
        raise HTTPException(status_code=res.status_code, detail=f"GitHub error: {res.text[:200]}")
    return res.json()
