"""Authentication and identity routes.

Covers GitHub OAuth (login/exchange/callback/token), the ``/auth/me`` +
``/api/me`` profile endpoints, and logout.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import urllib.parse
from datetime import UTC, datetime
from typing import Literal

import httpx
import sentry_sdk
from auth_deps import (
    http_bearer,
    require_user,
    require_worker_or_member,
)
from database import get_db_dep
from db.github_installations import list_installation_ids
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials
from github_app_auth import (
    get_app_bot_identity,
    get_app_installation_token,
    get_app_publish_credentials,
    get_app_slug,
)
from github_installations import resolve_repo_installation
from github_log import describe_token, register_token
from models import (
    GithubToken,
    Guild,
    GuildMember,
    Task,
    User,
    UserSession,
)
from oauth import (
    FRONTEND_URL,
    GITHUB_CLIENT_ID,
    create_session,
    exchange_native_login,
    get_return_to,
    make_authorize_url,
    native_callback,
    start_native_login,
)
from pydantic import BaseModel, Field
from sentry_sdk import logger as sentry_logger
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from utils import generate_guild_id

logger = logging.getLogger(__name__)
router = APIRouter()


class CodeExchangeRequest(BaseModel):
    code: str
    state: str


class NativeCodeExchangeRequest(CodeExchangeRequest):
    code_verifier: str = Field(pattern=r"^[A-Za-z0-9._~-]{43,128}$")


class GithubLoginOut(BaseModel):
    url: str


class NativeLoginOut(GithubLoginOut):
    state: str


class NativeExchangeOut(BaseModel):
    login_token: str


class GithubExchangeOut(BaseModel):
    login_token: str
    gh_token: str
    gh_user_id: str
    gh_login: str
    gh_name: str
    gh_avatar: str


class GuestLoginOut(BaseModel):
    login_token: str
    slug: str
    gh_user_id: str
    gh_login: str
    gh_name: str
    gh_avatar: str


class GithubTokenOut(BaseModel):
    access_token: str
    username: str | None
    git_author_name: str | None = None
    git_author_email: str | None = None


class GithubPublishTokenOut(BaseModel):
    access_token: str
    username: str
    expires_at: str


class GitIdentityOut(BaseModel):
    name: str
    email: str


class TaskIdentityOut(BaseModel):
    author: GitIdentityOut | None
    committer: GitIdentityOut | None


class AuthMeOut(BaseModel):
    github_user_id: str
    github_username: str | None
    scope: str | None


class UserProfileOut(BaseModel):
    id: str
    github_id: str
    github_login: str | None
    email: str | None
    display_name: str | None
    avatar_url: str | None


class UserMembershipOut(BaseModel):
    guild_id: str
    guild_name: str | None
    role: str


class ApiMeOut(BaseModel):
    user: UserProfileOut
    memberships: list[UserMembershipOut]


class LogoutOut(BaseModel):
    status: Literal["logged_out"]


@router.get("/auth/github/native/login", response_model=NativeLoginOut)
async def github_native_login(
    response: Response, code_challenge: str = Query(pattern=r"^[A-Za-z0-9_-]{43}$")
):
    if not GITHUB_CLIENT_ID:
        raise HTTPException(
            status_code=500, detail="GitHub OAuth not configured (missing GITHUB_CLIENT_ID)"
        )
    response.headers["Cache-Control"] = "no-store"
    return start_native_login(code_challenge)


@router.post("/auth/github/native/exchange", response_model=NativeExchangeOut)
async def github_native_exchange(body: NativeCodeExchangeRequest, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await exchange_native_login(body.code, body.state, body.code_verifier)


@router.get("/auth/github/login", response_model=GithubLoginOut)
async def github_login(return_to: str | None = Query(None)):
    """Start the GitHub OAuth flow. Returns the authorization URL.

    ``return_to`` is an optional origin URL (e.g. a guild subdomain) to redirect
    back to after the OAuth callback, instead of the default FRONTEND_URL.
    """
    if not GITHUB_CLIENT_ID:
        raise HTTPException(
            status_code=500, detail="GitHub OAuth not configured (missing GITHUB_CLIENT_ID)"
        )
    return {"url": make_authorize_url(return_to)}


@router.post("/auth/github/exchange", response_model=GithubExchangeOut)
async def github_exchange(body: CodeExchangeRequest):
    """Exchange a GitHub OAuth code+state for a login session. Called by the frontend."""
    return await create_session(body.code, body.state)


@router.get("/auth/github/callback")
async def github_callback(state: str, code: str | None = None, error: str | None = None):
    """Route native handoffs separately from the legacy frontend redirect."""
    redirect = native_callback(state, code, error)
    if redirect:
        return RedirectResponse(url=redirect, headers={"Cache-Control": "no-store"})
    if code is None:
        raise HTTPException(status_code=422, detail="Missing OAuth code")
    return_to = get_return_to(state)  # peek before create_session pops the state
    payload = await create_session(code, state)
    qs = urllib.parse.urlencode(payload)
    base = (return_to or FRONTEND_URL).rstrip("/")
    return RedirectResponse(url=f"{base}/?{qs}")


@router.get("/auth/github/token", response_model=GithubTokenOut, response_model_exclude_unset=True)
async def get_github_token(
    guild_id: str = Query(...),
    task_id: str | None = Query(None),
    _principal: str = Depends(require_worker_or_member),
    db: AsyncSession = Depends(get_db_dep),
):
    """Return a GitHub token for the guild, for workers to use.

    Review tasks prefer the repository's guild-bound App installation token, falling back to the
    triggering human's OAuth token (then the guild owner's) if the App is
    unavailable. Other task-scoped requests (push / PR creation) prefer the
    triggering human so branches and PRs remain attributed to them.
    Without ``task_id`` (guild-level reads: clone / fetch / webhook),
    prefers the GitHub App installation token so automation is attributed to the
    App identity; otherwise falls back to the guild owner's OAuth token.

    Requires a worker auth_token (from registration) or a member login_token.
    Without auth, anyone knowing a guild_id could exfiltrate the GitHub token."""
    guild_res = await db.exec(select(Guild).where(col(Guild.slug) == guild_id))
    guild = guild_res.one_or_none()
    installation_ids = await list_installation_ids(db, guild.id) if guild else []
    installation_id = next(iter(installation_ids), None)

    is_review = False
    review_repo = None
    user_token = None
    if task_id and guild is not None:
        task = (
            await db.exec(
                select(
                    col(Task.user_id), col(Task.phase), col(Task.pr_repo), col(Task.issue_repo)
                ).where(col(Task.id) == task_id, col(Task.guild_id) == guild.id)
            )
        ).one_or_none()
        is_review = task is not None and task.phase == "review"
        if is_review:
            review_repo = task.pr_repo or task.issue_repo
        logger.info(
            "GitHub credential selection guild=%s task=%s phase=%s review=%s",
            guild_id,
            task_id,
            task.phase if task is not None else None,
            is_review,
        )
        if task is not None and task.user_id:
            row = (
                await db.exec(
                    select(col(GithubToken.access_token), col(GithubToken.github_username)).where(
                        col(GithubToken.github_user_id) == task.user_id
                    )
                )
            ).first()
            if row:
                register_token(row.access_token, f"oauth-user:{row.github_username}")
                user_token = {"access_token": row.access_token, "username": row.github_username}
                if not is_review:
                    logger.info(
                        "GitHub credentials returned guild=%s task=%s source=task-user username=%s",
                        guild_id,
                        task_id,
                        row.github_username,
                    )
                    return user_token

    try:
        if review_repo:
            installation_id = await resolve_repo_installation(db, review_repo, installation_ids)
            await db.commit()
        app_token = await asyncio.to_thread(get_app_installation_token, installation_id)
    except Exception as exc:
        if not is_review:
            raise
        logger.warning(
            "Review task %s: App token lookup failed (%s)",
            task_id,
            type(exc).__name__,
        )
        app_token = None
    if app_token:
        logger.info(
            "GitHub credentials returned guild=%s task=%s source=%s username=%s",
            guild_id,
            task_id,
            "app-review" if is_review else "app-guild",
            get_app_slug(),
        )
        logger.info("GitHub App credential handed out token=%s", describe_token(app_token))
        resp = {"access_token": app_token, "username": get_app_slug()}
        # Author name/email so the worker can `git config` commits as the bot.
        identity = get_app_bot_identity()
        if identity:
            resp["git_author_name"], resp["git_author_email"] = identity
        return resp

    if is_review:
        logger.warning("Review task %s: no App token; falling back to human credentials", task_id)
        if user_token:
            logger.info(
                "GitHub credentials returned guild=%s task=%s source=task-user username=%s",
                guild_id,
                task_id,
                user_token["username"],
            )
            return user_token

    if guild is None:
        raise HTTPException(status_code=404, detail="No GitHub account linked to this guild")
    guild_pk = guild.id
    owner_res = await db.exec(
        select(col(GuildMember.user_id))
        .where(col(GuildMember.guild_id) == guild_pk, col(GuildMember.role) == "owner")
        .limit(1)
    )
    owner_user_id = owner_res.one_or_none()
    if not owner_user_id:
        raise HTTPException(status_code=404, detail="No GitHub account linked to this guild")
    result = await db.exec(
        select(col(GithubToken.access_token), col(GithubToken.github_username)).where(
            col(GithubToken.github_user_id) == owner_user_id
        )
    )
    token_row = result.first()
    if not token_row:
        raise HTTPException(status_code=404, detail="GitHub token not found")
    register_token(token_row.access_token, f"oauth-guild-owner:{token_row.github_username}")
    logger.info(
        "GitHub credentials returned guild=%s task=%s source=guild-owner username=%s token=%s",
        guild_id,
        task_id,
        token_row.github_username,
        describe_token(token_row.access_token),
    )
    return {"access_token": token_row.access_token, "username": token_row.github_username}


@router.get("/auth/github/publish-token", response_model=GithubPublishTokenOut)
async def get_publish_token(
    response: Response,
    guild_id: str = Query(...),
    repo: str = Query(..., pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+$"),
    _principal: str = Depends(require_worker_or_member),
    db: AsyncSession = Depends(get_db_dep),
):
    """Give a guild principal an App token scoped to one installed repository.

    Task lifecycle does not govern repository access: final checkpoints can run
    after a task is finalized. Legacy task_id query parameters are ignored.
    """
    response.headers["Cache-Control"] = "no-store"
    guild = (await db.exec(select(Guild).where(col(Guild.slug) == guild_id))).one_or_none()
    if guild is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    if repo.split("/")[1] in (".", ".."):
        raise HTTPException(status_code=422, detail="Invalid repository")
    installation_ids = await list_installation_ids(db, guild.id)
    if not installation_ids:
        raise HTTPException(
            status_code=503, detail="Configure this guild's GitHub App installation"
        )
    installation_id = None
    try:
        installation_id = await resolve_repo_installation(db, repo, installation_ids)
        await db.commit()
        return await asyncio.to_thread(get_app_publish_credentials, repo, installation_id)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        span = sentry_sdk.get_current_span()
        context = {
            "guild": guild_id,
            "repo": repo,
            "installation_id": installation_id or "unresolved",
            "bound_installation_ids": ",".join(installation_ids),
            "github_method": exc.request.method,
            "github_path": exc.request.url.path,
            "github_status": exc.response.status_code,
            "github_request_id": exc.response.headers.get("X-GitHub-Request-Id", "unknown"),
            "trace_id": span.trace_id if span else "none",
        }
        logger.warning("GitHub App credential request failed %s", context)
        sentry_logger.warning("GitHub App credential request failed", attributes=context)
        raise HTTPException(
            status_code=502,
            detail=f"GitHub rejected the App credential request (HTTP {exc.response.status_code})",
        ) from exc
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=503, detail="Cannot reach GitHub to obtain App credentials; retry later"
        ) from exc


def _user_git_identity(user: User) -> tuple[str, str] | None:
    """Return (name, email) to author a user's commits, or None if unknown.

    Prefers the user's stored email; otherwise GitHub's noreply address
    (``<id>+<login>@users.noreply.github.com``) so GitHub still links the
    commit to the account without exposing a private address.
    """
    name = user.display_name or user.github_login
    if not name:
        return None
    if user.email:
        return name, user.email
    if user.github_login and user.github_id.isdigit():
        return name, f"{user.github_id}+{user.github_login}@users.noreply.github.com"
    return None


@router.get("/auth/github/task-identity", response_model=TaskIdentityOut)
async def get_task_identity(
    response: Response,
    guild_id: str = Query(...),
    task_id: str = Query(...),
    principal: str = Depends(require_worker_or_member),
    db: AsyncSession = Depends(get_db_dep),
):
    """Return the author/committer pair for commits made by *task_id*.

    ``author`` is the human who triggered the task (null when unknown, e.g.
    system tasks or users without a usable name); ``committer`` is the GitHub
    App bot (null when the App is not configured). Only the assigned worker may
    read it.
    """
    response.headers["Cache-Control"] = "no-store"
    guild = (await db.exec(select(Guild).where(col(Guild.slug) == guild_id))).one_or_none()
    task = await db.get(Task, task_id)
    if not guild or not task or task.guild_id != guild.id or task.finished_at is not None:
        raise HTTPException(status_code=404, detail="Task not found in this guild")
    if not task.worker_id or principal != f"worker:{task.worker_id}":
        raise HTTPException(status_code=403, detail="Only the assigned worker may read this")
    author = None
    user = await db.get(User, task.user_id) if task.user_id else None
    # Discord bot accounts are provisioned under a real human; author as them.
    if user and user.is_bot and user.parent_user_id:
        user = await db.get(User, user.parent_user_id) or user
    if user and not user.is_bot:
        author = _user_git_identity(user)
    committer = get_app_bot_identity()
    logger.info(
        "Task %s commit identity: author=%s committer=%s (user=%s is_bot=%s)",
        task_id,
        author,
        committer,
        task.user_id,
        user.is_bot if user else None,
    )
    return {
        "author": {"name": author[0], "email": author[1]} if author else None,
        "committer": {"name": committer[0], "email": committer[1]} if committer else None,
    }


class AccountError(BaseModel):
    detail: str


@router.get(
    "/auth/me",
    operation_id="getAccount",
    response_model=AuthMeOut,
    responses={401: {"model": AccountError}, 404: {"model": AccountError}},
)
async def get_me(
    github_user_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db_dep),
):
    """Return the currently authenticated user's info."""
    result = await db.exec(
        select(
            col(GithubToken.github_user_id),
            col(GithubToken.github_username),
            col(GithubToken.scope),
        ).where(col(GithubToken.github_user_id) == github_user_id)
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    return {
        "github_user_id": row.github_user_id,
        "github_username": row.github_username,
        "scope": row.scope,
    }


@router.get("/api/me", response_model=ApiMeOut)
async def api_me(
    github_user_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db_dep),
):
    """Return the current user's profile + their guild memberships."""
    u_res = await db.exec(select(User).where(col(User.id) == github_user_id))
    user = u_res.one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    members_res = await db.exec(
        select(col(Guild.slug), col(GuildMember.role), col(Guild.name))
        .join(Guild, col(Guild.id) == col(GuildMember.guild_id))
        .where(col(GuildMember.user_id) == github_user_id)
    )
    memberships = [
        {"guild_id": row.slug, "guild_name": row.name, "role": row.role}
        for row in members_res.all()
    ]
    return {
        "user": {
            "id": user.id,
            "github_id": user.github_id,
            "github_login": user.github_login,
            "email": user.email,
            "display_name": user.display_name,
            "avatar_url": user.avatar_url,
        },
        "memberships": memberships,
    }


@router.post("/auth/guest", response_model=GuestLoginOut)
async def guest_login(db: AsyncSession = Depends(get_db_dep)):
    """Create a dev session without GitHub OAuth.

    Only available when TEST_MODE=1 is set. Idempotent: always creates a new
    session token but reuses the same dev-guest user and guild across calls.
    """
    if not os.environ.get("TEST_MODE"):
        raise HTTPException(status_code=403, detail="Test mode not enabled (set TEST_MODE=1)")

    now = datetime.now(UTC)
    guest_user_id = "dev-guest"
    login_token = secrets.token_urlsafe(32)

    # Upsert github_tokens (required FK target for user_sessions)
    gh_stmt = pg_insert(GithubToken).values(
        github_user_id=guest_user_id,
        github_username="dev-guest",
        access_token="dev-no-token",
        token_type="bearer",
        scope="",
        created_at=now,
        updated_at=now,
    )
    gh_stmt = gh_stmt.on_conflict_do_update(
        index_elements=["github_user_id"],
        set_={"updated_at": gh_stmt.excluded.updated_at},
    )
    await db.exec(gh_stmt)

    # Upsert user
    user_stmt = pg_insert(User).values(
        id=guest_user_id,
        github_id=guest_user_id,
        github_login="dev-guest",
        email=None,
        display_name="Dev Guest",
        avatar_url=None,
        created_at=now,
        updated_at=now,
    )
    user_stmt = user_stmt.on_conflict_do_update(
        index_elements=["id"],
        set_={"updated_at": user_stmt.excluded.updated_at},
    )
    await db.exec(user_stmt)

    # Fresh session each call (so re-login after logout works)
    db.add(UserSession(token=login_token, github_user_id=guest_user_id, created_at=now))

    # Find or create the persistent dev guild
    _not_deleted = col(Guild.deleted_at).is_(None)
    guild_res = await db.exec(
        select(col(Guild.slug))
        .where(col(Guild.github_user_id) == guest_user_id, _not_deleted)
        .limit(1)
    )
    guild_id = guild_res.one_or_none()

    if not guild_id:
        existing_res = await db.exec(select(col(Guild.slug)).where(_not_deleted))
        existing_ids = set(existing_res.all())
        guild_id = generate_guild_id(name="dev", existing_ids=existing_ids)
        new_guild = Guild(
            slug=guild_id,
            created_at=now,
            name="Dev Workshop",
            github_user_id=guest_user_id,
        )
        db.add(new_guild)
        await db.flush()
        db.add(
            GuildMember(
                guild_id=new_guild.id or 0,
                user_id=guest_user_id,
                role="owner",
                created_at=now,
            )
        )

    await db.commit()

    return {
        "login_token": login_token,
        "slug": guild_id,
        "gh_user_id": guest_user_id,
        "gh_login": "dev-guest",
        "gh_name": "Dev Guest",
        "gh_avatar": "",
    }


@router.delete("/auth/logout", response_model=LogoutOut)
async def logout(
    credentials: HTTPAuthorizationCredentials = Depends(http_bearer),
    db: AsyncSession = Depends(get_db_dep),
):
    """Invalidate the current login_token."""
    if credentials:
        await db.exec(delete(UserSession).where(col(UserSession.token) == credentials.credentials))
        await db.commit()
    return {"status": "logged_out"}
