"""GitHub App authentication — installation-token generation and caching.

Lets Pioneer Square comment on GitHub as a GitHub App identity (e.g.
``pioneer-square-melloy[bot]``) instead of a personal access token, so
automated comments/reviews are attributed to the automation rather than
whichever human's PAT happens to be configured.

Enabled by setting all three of ``GITHUB_APP_ID``, ``GITHUB_APP_PRIVATE_KEY``
(or ``GITHUB_APP_PRIVATE_KEY_PATH``), and ``GITHUB_APP_INSTALLATION_ID``. When
any is missing, :func:`get_github_token` falls back to the ``GITHUB_TOKEN``
env var — existing deployments without a GitHub App configured see no change
in behavior.

``GITHUB_APP_SLUG`` is an optional fourth var giving the bot's attributed
username (e.g. ``pioneer-square-melloy[bot]``); see :func:`get_app_slug`. It
defaults to a generic placeholder when unset.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from github_log import describe_token, log_response, redact, register_token

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config (read at call time from environment — see module docstring)
# ---------------------------------------------------------------------------

GITHUB_APP_ID = "GITHUB_APP_ID"
GITHUB_APP_PRIVATE_KEY = "GITHUB_APP_PRIVATE_KEY"
GITHUB_APP_PRIVATE_KEY_PATH = "GITHUB_APP_PRIVATE_KEY_PATH"
GITHUB_APP_INSTALLATION_ID = "GITHUB_APP_INSTALLATION_ID"
GITHUB_APP_SLUG = "GITHUB_APP_SLUG"
DEFAULT_APP_SLUG = "github-app[bot]"

# Cached installation tokens, keyed by installation_id, each refreshed once
# within 5 minutes of expiry. One App (app_id + private key) can have many
# installations — one per guild/account — so tokens must be cached per id.
_token_cache: dict[str, dict[str, Any]] = {}

_publish_token_cache: dict[tuple[str, str], dict[str, Any]] = {}

# Cached (git_name, git_email) for the App's bot, keyed by slug. The bot's
# numeric user id (needed for the commit-attribution noreply email) is fetched
# once from the GitHub API and never changes for a given App.
_bot_identity_cache: dict[str, tuple[str, str]] = {}

# Guards the cache check + refresh in get_app_installation_token(). A plain
# threading.Lock (not asyncio.Lock) because this function is synchronous and
# is called from both sync (utils.build_spawn_worker_env) and async
# (foreman/tools._guild_github_token) call sites — an asyncio.Lock can't be
# used outside a running event loop's coroutine context.
_cache_lock = threading.Lock()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def generate_jwt(app_id: str, private_key_pem: str) -> str:
    """Generate a short-lived (10 min) RS256 JWT for GitHub App authentication.

    Signed with the App's private key; ``iss`` is the App ID, per GitHub's
    JWT-based App authentication scheme.
    """
    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {
        "iat": now - 60,  # allow for clock drift, as GitHub's docs recommend
        "exp": now + 10 * 60,
        "iss": str(app_id),
    }
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode())
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = f"{header_b64}.{payload_b64}".encode()

    private_key = load_pem_private_key(private_key_pem.encode(), password=None)
    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    token = f"{header_b64}.{payload_b64}.{_b64url_encode(signature)}"
    register_token(token, f"app:{app_id}")
    return token


def _request_installation_token(app_id: str, private_key_pem: str, installation_id: str) -> dict:
    """POST to GitHub's installation access-token endpoint and return the parsed JSON body."""
    jwt_token = generate_jwt(app_id, private_key_pem)
    response = httpx.post(
        f"https://api.github.com/app/installations/{installation_id}/access_tokens",
        headers={
            "Authorization": f"Bearer {jwt_token}",
            "Accept": "application/vnd.github+json",
        },
        timeout=15,
    )
    log_response(response)
    response.raise_for_status()
    data = response.json()
    register_token(data["token"], f"app-installation:{installation_id}")
    return data


def get_installation_token(app_id: str, private_key_pem: str, installation_id: str) -> str:
    """Exchange a signed App JWT for a short-lived installation access token."""
    return _request_installation_token(app_id, private_key_pem, installation_id)["token"]


def _app_key_credentials() -> tuple[str, str] | None:
    """Return (app_id, private_key_pem) if the App id + private key are set, else None.

    The installation id is resolved separately (per-guild, falling back to the
    ``GITHUB_APP_INSTALLATION_ID`` env var) since one App has many installations.
    """
    app_id = os.environ.get(GITHUB_APP_ID)
    private_key_pem = os.environ.get(GITHUB_APP_PRIVATE_KEY)
    if not private_key_pem:
        key_path = os.environ.get(GITHUB_APP_PRIVATE_KEY_PATH)
        if key_path:
            try:
                private_key_pem = Path(key_path).read_text()
            except OSError:
                logger.warning(
                    "Failed to read GITHUB_APP_PRIVATE_KEY_PATH %r; falling back to GITHUB_TOKEN",
                    key_path,
                    exc_info=True,
                )
                return None
    if app_id and private_key_pem:
        return app_id, private_key_pem
    return None


class GithubAppNotConfigured(ValueError):
    """Absent App configuration, not an authorization or transport failure."""


def is_app_configured() -> bool:
    return _app_key_credentials() is not None


def invalidate_installation_tokens(installation_id: str) -> None:
    """Discard cached credentials after suspension or repository/permission changes."""
    with _cache_lock:
        _token_cache.pop(installation_id, None)
        for key in list(_publish_token_cache):
            if key[0] == installation_id:
                del _publish_token_cache[key]


def get_app_slug() -> str:
    """Return the bot username to attribute App-authenticated actions to.

    Falls back to a generic default when ``GITHUB_APP_SLUG`` isn't set.
    """
    return os.environ.get(GITHUB_APP_SLUG) or DEFAULT_APP_SLUG


def get_app_installation_token(installation_id: str | None = None) -> str | None:
    """Return a cached GitHub App installation token, or None if the App isn't configured.

    *installation_id* selects which installation (guild/account) to mint for;
    when omitted it falls back to the ``GITHUB_APP_INSTALLATION_ID`` env var so
    single-tenant deploys keep working unchanged. Refreshes when the cached
    token is within 5 minutes of expiry.
    """
    creds = _app_key_credentials()
    if creds is None:
        return None
    app_id, private_key_pem = creds
    installation_id = installation_id or os.environ.get(GITHUB_APP_INSTALLATION_ID)
    if not installation_id:
        return None

    with _cache_lock:
        now = datetime.now(UTC)
        entry = _token_cache.get(installation_id)
        if entry and entry["expires_at"] - now > timedelta(minutes=5):
            logger.debug(
                "Reusing installation token for %s (expires %s)",
                installation_id,
                entry["expires_at"].isoformat(),
            )
            return entry["token"]

        return _mint_locked(app_id, private_key_pem, installation_id)


def _mint_locked(app_id: str, private_key_pem: str, installation_id: str) -> str:
    """Mint and cache an installation token. The caller must hold ``_cache_lock``."""
    data = _request_installation_token(app_id, private_key_pem, installation_id)
    expires_at = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
    _token_cache[installation_id] = {"token": data["token"], "expires_at": expires_at}
    permissions = data.get("permissions") or {}
    logger.info(
        "Minted installation token for %s (%s, permissions %s, expires %s)",
        installation_id,
        describe_token(data["token"]),
        redact(",".join(f"{name}:{level}" for name, level in sorted(permissions.items()))),
        expires_at.isoformat(),
    )
    return data["token"]


def refresh_installation_token(installation_id: str) -> None:
    """Replace cached tokens so current permissions apply, even before expiry.

    A failed mint leaves the previous token cached.
    """
    creds = _app_key_credentials()
    if creds is None:
        return
    with _cache_lock:
        _mint_locked(*creds, installation_id)
        for key in list(_publish_token_cache):
            if key[0] == installation_id:
                del _publish_token_cache[key]


def get_app_installation(installation_id: str) -> httpx.Response:
    """GET the installation's current state, authenticated as the App."""
    creds = _app_key_credentials()
    if creds is None:
        raise ValueError("GitHub App is not configured")
    response = httpx.get(
        f"https://api.github.com/app/installations/{installation_id}",
        headers={
            "Authorization": f"Bearer {generate_jwt(*creds)}",
            "Accept": "application/vnd.github+json",
        },
        timeout=15,
    )
    log_response(response)
    return response


def get_app_publish_credentials(repo: str, installation_id: str) -> dict[str, str]:
    """Mint repository-scoped publication credentials; never fall back to a user token."""
    creds = _app_key_credentials()
    if creds is None:
        raise ValueError("GitHub App is not configured")
    app_id, private_key = creds
    cache_key = (installation_id, repo.casefold())
    with _cache_lock:
        cached = _publish_token_cache.get(cache_key)
        if cached and cached["expires_at"] - datetime.now(UTC) > timedelta(minutes=5):
            logger.info(
                "Reusing publish token for %s via installation %s (expires %s)",
                repo,
                installation_id,
                cached["expires_at"].isoformat(),
            )
            return cached["credentials"].copy()
        jwt = generate_jwt(app_id, private_key)
        logger.info("Generated App JWT (app %s) to mint a publish token for %s", app_id, repo)
        headers = {"Authorization": f"Bearer {jwt}", "Accept": "application/vnd.github+json"}
        response = httpx.get(
            f"https://api.github.com/repos/{repo}/installation", headers=headers, timeout=15
        )
        log_response(response)
        response.raise_for_status()
        installation = response.json()
        if str(installation["id"]) != installation_id:
            logger.warning(
                "Repo %s is on installation %s, guild expects %s",
                repo,
                installation["id"],
                installation_id,
            )
            raise ValueError("Repository belongs to a different GitHub App installation")
        permissions = {"contents": "write"}
        if installation.get("permissions", {}).get("workflows") == "write":
            permissions["workflows"] = "write"
        response = httpx.post(
            f"https://api.github.com/app/installations/{installation_id}/access_tokens",
            headers=headers,
            json={"repositories": [repo.split("/")[1]], "permissions": permissions},
            timeout=15,
        )
        log_response(response)
        response.raise_for_status()
        data = response.json()
        register_token(data["token"], f"app-publish:{installation_id}:{repo}")
        credentials = {
            "access_token": data["token"],
            "username": f"{installation['app_slug']}[bot]",
            "expires_at": data["expires_at"],
        }
        logger.info(
            "Minted publish token for %s as %s (permissions %s, expires %s)",
            repo,
            credentials["username"],
            sorted(permissions),
            data["expires_at"],
        )
        _publish_token_cache[cache_key] = {
            "credentials": credentials,
            "expires_at": datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")),
        }
        return credentials.copy()


def get_app_bot_identity() -> tuple[str, str] | None:
    """Return (git_name, git_email) to author commits as the App's bot, or None.

    GitHub attributes a commit to the bot when the author email is the bot's
    ``<user_id>+<slug>@users.noreply.github.com`` noreply address. The numeric
    user id is fetched once from ``GET /users/<slug>`` and cached. Returns None
    when ``GITHUB_APP_SLUG`` isn't configured or the lookup fails.
    """
    slug = get_app_slug()
    if slug == DEFAULT_APP_SLUG:
        return None
    cached = _bot_identity_cache.get(slug)
    if cached:
        return cached
    try:
        resp = httpx.get(
            f"https://api.github.com/users/{quote(slug, safe='')}",
            headers={"Accept": "application/vnd.github+json"},
            timeout=15,
        )
        log_response(resp)
        resp.raise_for_status()
        user_id = resp.json()["id"]
    except (httpx.HTTPError, KeyError):
        logger.warning("Failed to fetch bot user id for %r", slug, exc_info=True)
        return None
    identity = (slug, f"{user_id}+{slug}@users.noreply.github.com")
    _bot_identity_cache[slug] = identity
    logger.info("Resolved App bot identity %s <%s>", *identity)
    return identity


def get_github_token(fallback: str | None = None, installation_id: str | None = None) -> str | None:
    """Return the GitHub token to use for API/``gh`` CLI calls, or None if unconfigured.

    Prefers a GitHub App installation token when the App env vars are set;
    otherwise returns *fallback* if given, else the ``GITHUB_TOKEN`` env var
    (or None if neither the App nor ``GITHUB_TOKEN`` is configured).
    """
    token = get_app_installation_token(installation_id)
    if token:
        return token
    if fallback is not None:
        return fallback
    return os.environ.get("GITHUB_TOKEN") or None
