"""Preserve actionable user OAuth failures from GitHub proxies."""

import httpx
from fastapi import HTTPException


def github_http_error(response: httpx.Response) -> HTTPException:
    detail = {"message": f"GitHub error: {response.text[:200]}"}
    if response.status_code == 401:
        detail = {
            "code": "github_reconnect_required",
            "message": "GitHub authorization is no longer valid. Reconnect GitHub.",
        }
    elif response.status_code == 403 and response.headers.get("x-github-sso", "").startswith(
        "required;"
    ):
        sso = response.headers["x-github-sso"]
        url = next(
            (part.strip()[4:] for part in sso.split(";") if part.strip().startswith("url=")),
            "",
        )
        detail = {
            "code": "github_sso_required",
            "message": "GitHub requires organization SSO authorization.",
            "authorization_url": url,
        }
    return HTTPException(
        status_code=response.status_code,
        detail=detail if "code" in detail else detail["message"],
    )
