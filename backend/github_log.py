"""Token-safe structured logging for GitHub API calls.

Every call logs one ``github_api`` line naming the credential (a label plus a
truncated SHA-256 fingerprint, never the token), the request, and the parts of
the response that explain authorization failures. Request headers, request
bodies, query strings and response bodies are never logged; the only body text
used is GitHub's short error ``message`` (redacted) and GraphQL error types.

The worker has a sibling in ``pioneer_worker/github_log.py`` using the same
fingerprint, so lines from both processes can be correlated.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import urllib.error
from collections import OrderedDict
from typing import Any
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger("github_api")

_LABEL_LIMIT = 1024
# fingerprint -> human-readable origin of the token. Holds no token material.
_labels: OrderedDict[str, str] = OrderedDict()

_SECRET_RE = re.compile(
    r"gh[a-z]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_.-]+"
)
_KINDS = (
    ("ghs_", "installation"),
    ("gho_", "oauth"),
    ("ghu_", "app-user"),
    ("ghp_", "pat"),
    ("github_pat_", "fine-grained-pat"),
    ("eyJ", "app-jwt"),
)
_HEADERS = (
    ("x-github-request-id", "request_id"),
    ("x-accepted-github-permissions", "accepted_permissions"),
    ("x-oauth-scopes", "oauth_scopes"),
    ("x-accepted-oauth-scopes", "accepted_oauth_scopes"),
    ("x-ratelimit-remaining", "rate_remaining"),
    ("x-ratelimit-resource", "rate_resource"),
    ("retry-after", "retry_after"),
)


def fingerprint(token: str) -> str:
    """Short non-reversible identifier for a high-entropy credential."""
    return hashlib.sha256(token.encode()).hexdigest()[:10]


def register_token(token: str, label: str) -> None:
    """Remember where *token* came from so later calls can name it."""
    key = fingerprint(token)
    _labels[key] = label
    _labels.move_to_end(key)
    while len(_labels) > _LABEL_LIMIT:
        _labels.popitem(last=False)


def describe_token(token: str | None) -> str:
    if not token:
        return "anonymous"
    key = fingerprint(token)
    label = _labels.get(key)
    if label is None and token == os.environ.get("GITHUB_TOKEN"):
        label = "env:GITHUB_TOKEN"
    kind = next((name for prefix, name in _KINDS if token.startswith(prefix)), "unknown")
    return f"{label or 'unlabelled'}/{kind}#{key}"


def redact(text: str) -> str:
    return _SECRET_RE.sub("[redacted]", " ".join(text.split()))[:200]


def _result_fields(body: bytes | None, status: int, path: str) -> dict[str, str]:
    """Extract the safe diagnostic parts of a response body."""
    if not body or (status < 400 and path != "/graphql"):
        return {}
    try:
        data = json.loads(body)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    fields = {}
    if status >= 400 and isinstance(data.get("message"), str):
        fields["error"] = redact(data["message"])
    errors = data.get("errors")
    if path == "/graphql" and isinstance(errors, list) and errors:
        types = {str(e.get("type", "UNKNOWN")) for e in errors if isinstance(e, dict)}
        fields["graphql_errors"] = redact(",".join(sorted(types)))
    return fields


def log_call(
    method: str,
    url: str,
    token: str | None,
    status: int | None,
    headers: Any = None,
    body: bytes | None = None,
    error: str | None = None,
) -> None:
    """Emit one line for a finished call. *status* is None for transport failures."""
    path = urlsplit(url).path
    fields: dict[str, Any] = {
        "method": method,
        "path": path,
        "token": describe_token(token),
        "status": status if status is not None else "no-response",
    }
    if headers is not None:
        for header, name in _HEADERS:
            value = headers.get(header)
            if isinstance(value, str) and value:
                fields[name] = redact(value)
        sso = headers.get("x-github-sso")
        if isinstance(sso, str) and sso:
            fields["sso"] = sso.split(";")[0]  # the rest is an authorization URL
    if status is not None:
        fields.update(_result_fields(body, status, path))
    if error:
        fields["error"] = redact(error)
    failed = status is None or status >= 400 or "graphql_errors" in fields
    logger.log(
        logging.WARNING if failed else logging.INFO,
        "github_api %s",
        " ".join(f"{key}={json.dumps(value)}" for key, value in fields.items()),
        extra={"github": fields},
    )


def _bearer(authorization: str | None) -> str | None:
    return authorization.split(None, 1)[-1] if authorization else None


def log_response(response: Any) -> None:
    """Log a completed synchronous ``httpx`` response."""
    request = getattr(response, "request", None)
    if not isinstance(request, httpx.Request):
        return
    log_call(
        request.method,
        str(request.url),
        _bearer(request.headers.get("authorization")),
        response.status_code,
        response.headers,
        response.content,
    )


async def _on_response(response: httpx.Response) -> None:
    if response.status_code >= 400 or response.request.url.path == "/graphql":
        await response.aread()
    log_call(
        response.request.method,
        str(response.request.url),
        _bearer(response.request.headers.get("authorization")),
        response.status_code,
        response.headers,
        response.content if response.is_stream_consumed else None,
    )


# Pass as ``httpx.AsyncClient(event_hooks=EVENT_HOOKS)`` on every GitHub client.
EVENT_HOOKS = {"response": [_on_response]}


def urlopen_logged(opener: Any, req: Any, timeout: float) -> Any:
    """Call *opener* (``urllib.request.urlopen``) and log the outcome.

    On HTTP errors the body stays readable for the caller.
    """
    method, url = req.get_method(), req.full_url
    token = _bearer(req.get_header("Authorization"))
    try:
        response = opener(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        body = exc.read() or b""
        exc.read = io.BytesIO(body).read
        log_call(method, url, token, exc.code, exc.headers, body)
        raise
    except OSError as exc:
        log_call(method, url, token, None, error=type(exc).__name__)
        raise
    status = getattr(response, "status", None)
    log_call(
        method,
        url,
        token,
        status if isinstance(status, int) else 200,
        getattr(response, "headers", None),
    )
    return response
