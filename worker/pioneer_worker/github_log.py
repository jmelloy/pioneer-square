"""Token-safe logging for the worker's GitHub API calls.

Sibling of the backend's ``github_log.py`` (the worker package is standalone);
the token fingerprint matches, so the two processes' logs can be correlated.
Tokens, headers, request bodies and response bodies are never logged, apart
from GitHub's short error ``message`` with anything token-like redacted.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import urllib.error
from typing import Any
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

_SECRET_RE = re.compile(
    r"gh[a-z]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_.-]+"
)
_HEADERS = (
    ("x-github-request-id", "request_id"),
    ("x-accepted-github-permissions", "accepted_permissions"),
    ("x-oauth-scopes", "oauth_scopes"),
    ("x-accepted-oauth-scopes", "accepted_oauth_scopes"),
    ("x-ratelimit-remaining", "rate_remaining"),
    ("retry-after", "retry_after"),
)


def describe_token(token: str | None) -> str:
    """Name a credential by type and truncated SHA-256, never by value."""
    if not token:
        return "anonymous"
    kind = "installation" if token.startswith("ghs_") else "user"
    return f"{kind}#{hashlib.sha256(token.encode()).hexdigest()[:10]}"


def redact_secrets(text: str) -> str:
    return _SECRET_RE.sub("[redacted]", text)


def _redact(text: str) -> str:
    return redact_secrets(" ".join(text.split()))[:200]


def log_gh(args: list[str], cwd: str, token: str | None, rc: int, stderr: str) -> None:
    """Log one ``gh`` CLI call: subcommand only, since arguments carry PR and comment text."""
    fields: dict[str, Any] = {
        "command": " ".join(args[:2]),
        "cwd": cwd,
        "token": describe_token(token),
        "rc": rc,
    }
    if rc != 0:
        fields["error"] = _redact(stderr)
    logger.log(
        logging.WARNING if rc != 0 else logging.INFO,
        "github_cli %s",
        " ".join(f"{key}={json.dumps(value)}" for key, value in fields.items()),
        extra={"github": fields},
    )


def log_call(
    method: str,
    url: str,
    authorization: str | None,
    status: int | None,
    headers: Any = None,
    body: bytes | None = None,
    error: str | None = None,
) -> None:
    token = authorization.split(None, 1)[-1] if authorization else None
    fields: dict[str, Any] = {
        "method": method,
        "path": urlsplit(url).path,
        "token": describe_token(token),
        "status": status if status is not None else "no-response",
    }
    if headers is not None:
        for header, name in _HEADERS:
            value = headers.get(header)
            if isinstance(value, str) and value:
                fields[name] = _redact(value)
    if body and status is not None and status >= 400:
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("message"), str):
            error = data["message"]
    if error:
        fields["error"] = _redact(error)
    logger.log(
        logging.WARNING if status is None or status >= 400 else logging.INFO,
        "github_api %s",
        " ".join(f"{key}={json.dumps(value)}" for key, value in fields.items()),
        extra={"github": fields},
    )


async def _on_response(response: httpx.Response) -> None:
    request = response.request
    if request.url.host != "api.github.com":
        return
    if response.status_code >= 400:
        await response.aread()
    log_call(
        request.method,
        str(request.url),
        request.headers.get("authorization"),
        response.status_code,
        response.headers,
        response.content if response.status_code >= 400 else None,
    )


EVENT_HOOKS = {"response": [_on_response]}


def urlopen_logged(opener: Any, req: Any, timeout: float) -> Any:
    """Call *opener* and log the outcome; error bodies stay readable."""
    method, url, auth = req.get_method(), req.full_url, req.get_header("Authorization")
    try:
        response = opener(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp is not None else b""
        exc.read = io.BytesIO(body).read
        log_call(method, url, auth, exc.code, exc.headers, body)
        raise
    except OSError as exc:
        log_call(method, url, auth, None, error=type(exc).__name__)
        raise
    status = getattr(response, "status", None)
    log_call(
        method,
        url,
        auth,
        status if isinstance(status, int) else 200,
        getattr(response, "headers", None),
    )
    return response
