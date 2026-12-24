"""GitHub OAuth helpers — code-exchange + user-info fetch + session creation.

The HTTP-level routes that call into here live in ``routes/auth.py``; this
module owns the side-effects (DB writes for github_tokens, users, and
user_sessions) plus the in-memory CSRF state set used to validate callbacks.

Foreman GitHub *tools* (commenting on PRs, etc.) live in ``foreman/tools.py``
and are unrelated to this OAuth flow.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic

from database import get_db
from fastapi import HTTPException
from github_log import urlopen_logged
from models import GithubToken, GuildInvite, GuildMember, User, UserSession
from sqlalchemy import or_, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import col, select

# ---------------------------------------------------------------------------
# Config (read at import time from environment)
# ---------------------------------------------------------------------------

GITHUB_CLIENT_ID = os.environ.get("GITHUB_CLIENT_ID", "")
GITHUB_CLIENT_SECRET = os.environ.get("GITHUB_CLIENT_SECRET", "")
GITHUB_REDIRECT_URI = os.environ.get("GITHUB_REDIRECT_URI", "http://localhost:5173/")
FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:5173")

# Short-lived state tokens for OAuth CSRF protection. In-memory only; will be
# lost on backend restart. See CODE_REVIEW.md H2 for the planned DB persistence.
# Maps state token → return_to origin (None = default FRONTEND_URL).
oauth_states: dict[str, str | None] = {}


@dataclass
class _NativeAttempt:
    challenge: str
    expires_at: float
    github_code: str = ""
    handoff: str = ""


# Native states must never be redeemable by the browser's create_session().
_native_attempts: dict[str, _NativeAttempt] = {}
_MAX_NATIVE_ATTEMPTS = 1024


def _is_allowed_return_to(url: str) -> bool:
    """Validate that return_to is one of our own origins."""
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = parsed.hostname or ""
        if not hostname:
            return False
        frontend_parsed = urllib.parse.urlparse(FRONTEND_URL)
        frontend_host = frontend_parsed.hostname or ""
        if hostname == frontend_host:
            return True
        if frontend_host and hostname.endswith("." + frontend_host):
            return True
        # Always allow localhost and its subdomains (local dev).
        if hostname == "localhost" or hostname.endswith(".localhost"):
            return True
        return False
    except Exception:
        return False


def get_return_to(state: str) -> str | None:
    """Peek at the return_to origin stored with a state token (without removing it)."""
    return oauth_states.get(state)


# ---------------------------------------------------------------------------
# GitHub HTTP calls (sync, run via asyncio.to_thread by callers)
# ---------------------------------------------------------------------------


def _gh_exchange_code(code: str, code_verifier: str | None = None) -> dict:
    fields = {
        "client_id": GITHUB_CLIENT_ID,
        "client_secret": GITHUB_CLIENT_SECRET,
        "code": code,
        "redirect_uri": GITHUB_REDIRECT_URI,
    }
    if code_verifier:
        fields["code_verifier"] = code_verifier
    payload = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(
        "https://github.com/login/oauth/access_token",
        data=payload,
        headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urlopen_logged(urllib.request.urlopen, req, 15) as resp:
        return json.loads(resp.read())


def _gh_get_user(token: str) -> dict:
    req = urllib.request.Request(
        "https://api.github.com/user",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3+json",
        },
    )
    with urlopen_logged(urllib.request.urlopen, req, 15) as resp:
        return json.loads(resp.read())


# ---------------------------------------------------------------------------
# Session creation
# ---------------------------------------------------------------------------


def make_authorize_url(return_to: str | None = None) -> str:
    """Return the GitHub authorize URL with a fresh state token registered."""
    state = secrets.token_urlsafe(16)
    oauth_states[state] = return_to if return_to and _is_allowed_return_to(return_to) else None
    return _authorize_url(state)


def _authorize_url(state: str, challenge: str | None = None) -> str:
    params = {
        "client_id": GITHUB_CLIENT_ID,
        "redirect_uri": GITHUB_REDIRECT_URI,
        "scope": "repo read:org project",
        "state": state,
    }
    if challenge:
        params.update(code_challenge=challenge, code_challenge_method="S256")
    return f"https://github.com/login/oauth/authorize?{urllib.parse.urlencode(params)}"


def start_native_login(challenge: str) -> dict[str, str]:
    redirect = urllib.parse.urlsplit(GITHUB_REDIRECT_URI)
    if (
        redirect.scheme != "https"
        or not redirect.hostname
        or redirect.path != "/auth/github/callback"
        or redirect.query
        or redirect.fragment
    ):
        raise HTTPException(
            status_code=503,
            detail="Native login requires an HTTPS backend /auth/github/callback GITHUB_REDIRECT_URI",
        )

    now = monotonic()
    for state, attempt in list(_native_attempts.items()):
        if attempt.expires_at <= now:
            del _native_attempts[state]
    if len(_native_attempts) >= _MAX_NATIVE_ATTEMPTS:
        raise HTTPException(status_code=429, detail="Too many pending sign-ins; retry later")
    state = secrets.token_urlsafe(32)
    _native_attempts[state] = _NativeAttempt(challenge, now + 300)
    return {"url": _authorize_url(state, challenge), "state": state}


def native_callback(state: str, code: str | None, error: str | None) -> str | None:
    """Return a fixed app redirect for native states, or None for the web flow."""
    attempt = _native_attempts.get(state)
    if attempt is None:
        return None
    now = monotonic()
    if attempt.expires_at <= now or attempt.handoff:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")
    if error is not None or not code:
        del _native_attempts[state]
        params = {"state": state, "error": "access_denied"}
    else:
        attempt.github_code = code
        attempt.handoff = secrets.token_urlsafe(32)
        attempt.expires_at = min(attempt.expires_at, now + 60)
        params = {"state": state, "code": attempt.handoff}
    return f"pioneersquare://oauth/callback?{urllib.parse.urlencode(params)}"


async def exchange_native_login(code: str, state: str, verifier: str) -> dict[str, str]:
    attempt = _native_attempts.get(state)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    if (
        not attempt
        or attempt.expires_at <= monotonic()
        or not attempt.handoff
        or not secrets.compare_digest(attempt.handoff.encode(), code.encode())
        or not secrets.compare_digest(attempt.challenge, challenge)
    ):
        raise HTTPException(status_code=400, detail="Invalid or expired native login")
    # Consume before awaiting GitHub so concurrent exchanges cannot both succeed.
    del _native_attempts[state]
    try:
        session = await _create_session(attempt.github_code, verifier)
    except HTTPException as exc:
        # Browser errors can include raw provider responses; never forward them to the app.
        raise HTTPException(status_code=exc.status_code, detail="GitHub login failed") from None
    return {"login_token": session["login_token"]}


async def create_session(code: str, state: str) -> dict:
    """Exchange an OAuth code+state for a login session.

    Returns the session payload dict the frontend uses to populate
    localStorage.  Persists/refreshes the ``github_tokens``, ``users``, and
    ``user_sessions`` rows.
    """
    # A valid browser state must not turn a pending native code into a web session.
    if state not in oauth_states or any(
        attempt.handoff and code in (attempt.handoff, attempt.github_code)
        for attempt in _native_attempts.values()
    ):
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")
    oauth_states.pop(state)
    return await _create_session(code)


async def _create_session(code: str, verifier: str | None = None) -> dict:
    try:
        token_data = await asyncio.to_thread(_gh_exchange_code, code, verifier)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"GitHub token exchange failed: {exc}")

    access_token = token_data.get("access_token")
    if not access_token:
        raise HTTPException(
            status_code=502, detail=f"No access_token in GitHub response: {token_data}"
        )

    try:
        user_data = await asyncio.to_thread(_gh_get_user, access_token)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"GitHub user fetch failed: {exc}")

    github_user_id = str(user_data["id"])
    github_username = user_data.get("login", "")
    display_name = user_data.get("name") or ""
    avatar_url = user_data.get("avatar_url") or ""
    email = user_data.get("email") or None
    login_token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)

    db = await get_db()
    try:
        stmt = pg_insert(GithubToken).values(
            github_user_id=github_user_id,
            github_username=github_username,
            access_token=access_token,
            token_type=token_data.get("token_type", "bearer"),
            scope=token_data.get("scope", ""),
            created_at=now,
            updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["github_user_id"],
            set_={
                "github_username": stmt.excluded.github_username,
                "access_token": stmt.excluded.access_token,
                "token_type": stmt.excluded.token_type,
                "scope": stmt.excluded.scope,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        await db.exec(stmt)

        user_stmt = pg_insert(User).values(
            id=github_user_id,
            github_id=github_user_id,
            github_login=github_username,
            email=email,
            display_name=display_name or None,
            avatar_url=avatar_url or None,
            created_at=now,
            updated_at=now,
        )
        user_stmt = user_stmt.on_conflict_do_update(
            index_elements=["id"],
            set_={
                "github_login": user_stmt.excluded.github_login,
                "email": user_stmt.excluded.email,
                "display_name": user_stmt.excluded.display_name,
                "avatar_url": user_stmt.excluded.avatar_url,
                "updated_at": user_stmt.excluded.updated_at,
            },
        )
        await db.exec(user_stmt)
        db.add(UserSession(token=login_token, github_user_id=github_user_id, created_at=now))

        # Auto-accept any pending invites addressed to this user's login or numeric ID.
        # with_for_update() locks matching rows so two concurrent logins for the same
        # user can't both read status='pending' and double-process the same invite.
        pending_res = await db.exec(
            select(GuildInvite)
            .where(
                col(GuildInvite.status) == "pending",
                or_(
                    col(GuildInvite.github_login) == github_username.lower(),
                    col(GuildInvite.github_id) == github_user_id,
                ),
            )
            .with_for_update()
        )
        for invite in pending_res.all():
            member_stmt = pg_insert(GuildMember).values(
                guild_id=invite.guild_id,
                user_id=github_user_id,
                role=invite.role,
                created_at=now,
            )
            member_stmt = member_stmt.on_conflict_do_update(
                index_elements=["guild_id", "user_id"],
                index_where=text("deleted_at IS NULL"),
                set_={"role": member_stmt.excluded.role},
            )
            await db.exec(member_stmt)
            invite.status = "accepted"

        await db.commit()
    finally:
        await db.close()

    return {
        "login_token": login_token,
        "gh_token": access_token,
        "gh_user_id": github_user_id,
        "gh_login": github_username,
        "gh_name": user_data.get("name") or "",
        "gh_avatar": user_data.get("avatar_url") or "",
    }
