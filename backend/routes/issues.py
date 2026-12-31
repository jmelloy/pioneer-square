"""Cached issue/PR lists and GitHub detail/write proxies.

Lists and counts require guild_id, membership, and a repository in the guild's
shared list (or its primary repo). kind=issues|pulls selects independent cached
pages; totals come only from /counts. Webhooks/reconciliation populate the cache.
Details prefer a guild-bound App token and fall back to the user's OAuth token.
Comments and updates use the backend's stored user OAuth token.

Routes:
  GET  /api/issues/{owner}/{repo}?guild_id=...&kind=issues|pulls
  GET  /api/issues/{owner}/{repo}/counts?guild_id=...
  GET  /api/issues/{owner}/{repo}/{issue_number}
  POST /api/issues/{owner}/{repo}/{issue_number}/comments
  PATCH /api/issues/{owner}/{repo}/{issue_number}
"""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Literal

import httpx
from auth_deps import ensure_membership, require_member, require_user
from database import get_db_dep
from db.github_installations import list_installation_ids
from fastapi import APIRouter, Depends, HTTPException, Query
from github_app_auth import get_app_installation_token
from github_errors import github_http_error
from github_installations import resolve_repo_installation
from github_log import EVENT_HOOKS, register_token
from models import GithubIssue, GithubPullRequest, GithubToken, Guild
from pydantic import BaseModel
from sqlalchemy import func, or_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

logger = logging.getLogger(__name__)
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
        raise HTTPException(
            status_code=401,
            detail={
                "code": "github_reconnect_required",
                "message": "No GitHub token on file. Reconnect GitHub.",
            },
        )
    register_token(token, f"oauth-user:{github_user_id}")
    return token


async def _get_issue_app_token(
    github_user_id: str, guild_id: str | None, repo: str, db: AsyncSession
) -> str | None:
    if guild_id is None:
        return None
    await ensure_membership(db, guild_id, github_user_id)
    guild = (
        await db.exec(select(Guild).where(Guild.slug == guild_id, col(Guild.deleted_at).is_(None)))
    ).one()
    if repo not in {guild.primary_repo, *(guild.browse_repos or [])}:
        return None
    installation_ids = await list_installation_ids(db, guild.id)
    if not installation_ids:
        return None
    try:
        installation_id = await resolve_repo_installation(db, repo, installation_ids)
        await db.commit()
        return await asyncio.to_thread(get_app_installation_token, installation_id)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning(
            "Issue read App token lookup failed guild=%s repo=%s error=%s; trying user OAuth",
            guild_id,
            repo,
            type(exc).__name__,
        )
        return None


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
    assignees: list[dict] = []
    priority: str | None = None
    depends_on: list[dict] = []
    body: str | None = None
    description: str | None = None
    comments: int | None = None


class IssuePageOut(BaseModel):
    issues: list[IssueSummary]
    has_more: bool
    limit: int
    offset: int


class StateCountsOut(BaseModel):
    open: int
    closed: int
    all: int


class IssueCountsOut(StateCountsOut):
    issues: StateCountsOut
    pulls: StateCountsOut


async def _require_repo(db: AsyncSession, guild_id: str, repo: str) -> None:
    result = await db.exec(
        select(col(Guild.primary_repo), col(Guild.browse_repos)).where(col(Guild.slug) == guild_id)
    )
    guild = result.one_or_none()
    if not guild or repo not in {guild.primary_repo, *(guild.browse_repos or [])}:
        raise HTTPException(404, "Repository is not selected for this guild")


async def _issue_count(
    db: AsyncSession, repo_name: str, model: type[GithubIssue] | type[GithubPullRequest]
) -> tuple[int, int, int]:
    closed = col(model.state) == "closed"
    if model is GithubPullRequest:
        closed = or_(
            col(GithubPullRequest.state).in_(("closed", "merged")),
            col(GithubPullRequest.merged).is_(True),
        )
    result = await db.exec(
        select(
            func.count(),
            func.count().filter(col(model.state) == "open"),
            func.count().filter(closed),
        )
        .select_from(model)
        .where(col(model.repo) == repo_name)
    )
    return tuple(result.one())


@router.get("/api/issues/{owner}/{repo}/counts", response_model=IssueCountsOut)
async def issue_counts(
    owner: str,
    repo: str,
    guild_id: str,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Count the same cached rows used by the lists, including an empty cache."""
    await _require_repo(db, guild_id, f"{owner}/{repo}")
    _, issue_open, issue_closed = await _issue_count(db, f"{owner}/{repo}", GithubIssue)
    _, pull_open, pull_closed = await _issue_count(db, f"{owner}/{repo}", GithubPullRequest)
    counts = {"open": issue_open, "closed": issue_closed}
    pulls = {"open": pull_open, "closed": pull_closed}
    counts["all"] = counts["open"] + counts["closed"]
    pulls["all"] = pulls["open"] + pulls["closed"]
    return {**{k: v + pulls[k] for k, v in counts.items()}, "issues": counts, "pulls": pulls}


@router.get(
    "/api/issues/{owner}/{repo}",
    response_model=IssuePageOut,
    response_model_exclude_unset=True,
)
async def list_issues(
    owner: str,
    repo: str,
    guild_id: str,
    state: Literal["open", "closed", "all"] = "open",
    kind: Literal["issues", "pulls"] = "issues",
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    include: str = "",
):
    """Read one kind from the cache; reconciliation/webhooks own GitHub synchronization."""
    fields = {field.strip() for field in include.split(",") if field.strip()}
    if fields - IssueSummary.model_fields.keys():
        raise HTTPException(status_code=400, detail="Unknown include field")
    await _require_repo(db, guild_id, f"{owner}/{repo}")
    model = GithubPullRequest if kind == "pulls" else GithubIssue
    # Extract only summary JSON fields: raw contains bodies that can be megabytes long.
    raw_fields = {
        "id",
        "labels",
        "url",
        "html_url",
        "sub_issues_summary",
        "parent_issue_url",
        "assignees",
        "priority",
        "depends_on",
    }
    if "comments" in fields:
        raw_fields.add("comments")
    columns = [model.id, model.number, model.title, model.state, model.created_at, model.updated_at]
    columns += [model.raw[field].label(f"raw_{field}") for field in sorted(raw_fields)]
    if fields & {"body", "description"}:
        columns.append(model.body)
    if kind == "pulls":
        columns += [GithubPullRequest.draft, GithubPullRequest.merged_at]
    stmt = select(*columns).where(col(model.repo) == f"{owner}/{repo}")
    if state == "closed" and kind == "pulls":
        stmt = stmt.where(
            or_(col(model.state).in_(("closed", "merged")), col(GithubPullRequest.merged).is_(True))
        )
    elif state != "all":
        stmt = stmt.where(col(model.state) == state)
    result = await db.exec(
        stmt.order_by(col(model.created_at).desc(), col(model.number).desc())
        .offset(offset)
        .limit(limit + 1)
    )
    rows = result.all()
    summaries = []
    for row in rows[:limit]:
        values = row._mapping
        data = {
            field: values[f"raw_{field}"]
            for field in raw_fields
            if values[f"raw_{field}"] is not None
        }
        data.update(
            id=data.get("id") or -(2 * values["id"] + int(kind == "pulls")),
            number=values["number"],
            title=values["title"],
            state="closed" if values["state"] == "merged" else values["state"],
            created_at=values["created_at"].isoformat(),
            updated_at=values["updated_at"].isoformat(),
        )
        data["labels"] = [
            {key: label[key] for key in ("id", "name", "color") if key in label}
            for label in data.get("labels", [])
        ]
        for field in fields & {"body", "description"}:
            data[field] = values["body"]
        if kind == "pulls":
            data["draft"] = values["draft"]
            data["pull_request"] = {
                "merged_at": values["merged_at"].isoformat() if values["merged_at"] else None
            }
        summaries.append(IssueSummary.model_validate(data).model_dump(exclude_unset=True))
    return {"issues": summaries, "has_more": len(rows) > limit, "limit": limit, "offset": offset}


@router.get("/api/issues/{owner}/{repo}/{issue_number}")
async def get_issue(
    owner: str,
    repo: str,
    issue_number: int,
    guild_id: str | None = Query(default=None),
    github_user_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db_dep),
):
    """Fetch issue details and comments, preferring authorized guild App access."""
    app_token = await _get_issue_app_token(github_user_id, guild_id, f"{owner}/{repo}", db)
    token = app_token or await _get_github_token(github_user_id, db)
    async with httpx.AsyncClient(timeout=15, event_hooks=EVENT_HOOKS) as client:
        while True:
            headers = _gh_headers(token)
            issue_res = await client.get(
                f"{GH_API}/repos/{owner}/{repo}/issues/{issue_number}", headers=headers
            )
            failed = issue_res
            if issue_res.is_success:
                comments_res = await client.get(
                    f"{GH_API}/repos/{owner}/{repo}/issues/{issue_number}/comments?per_page=100",
                    headers=headers,
                )
                if comments_res.is_success:
                    return {"issue": issue_res.json(), "comments": comments_res.json()}
                failed = comments_res
            if app_token and failed.status_code in {401, 403, 404}:
                app_token = None
                token = await _get_github_token(github_user_id, db)
                continue
            raise github_http_error(failed)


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
    async with httpx.AsyncClient(timeout=15, event_hooks=EVENT_HOOKS) as client:
        res = await client.post(
            f"{GH_API}/repos/{owner}/{repo}/issues/{issue_number}/comments",
            headers=_gh_headers(token),
            json={"body": body.body},
        )
    if not res.is_success:
        raise github_http_error(res)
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
    async with httpx.AsyncClient(timeout=15, event_hooks=EVENT_HOOKS) as client:
        res = await client.patch(
            f"{GH_API}/repos/{owner}/{repo}/issues/{issue_number}",
            headers=_gh_headers(token),
            json=payload,
        )
    if not res.is_success:
        raise github_http_error(res)
    return res.json()
