"""GitHub API call logs identify the credential without ever containing it."""

import io
import logging
import urllib.error
import urllib.request

import github_log
import httpx
import pytest

TOKEN = "ghs_SuperSecretInstallationToken123"
OTHER = "gho_AnotherSecretUserToken456"
SECRET_BODY = "private-response-content"


@pytest.fixture(autouse=True)
def _info(caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="github_api")
    monkeypatch.setattr(github_log, "_labels", type(github_log._labels)())


def assert_clean(caplog):
    dump = caplog.text + repr([r.__dict__ for r in caplog.records])
    for secret in (TOKEN, OTHER, SECRET_BODY, "query-secret"):
        assert secret not in dump


async def test_httpx_failure_logs_identity_and_permission_diagnostics(caplog):
    github_log.register_token(TOKEN, "app-installation:42")

    def respond(request):
        return httpx.Response(
            403,
            json={"message": f"Resource not accessible {OTHER}", "documentation": SECRET_BODY},
            headers={
                "x-accepted-github-permissions": "checks=read",
                "x-github-request-id": "REQ1",
                "x-github-sso": "required; url=https://github.com/query-secret",
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
        headers={"Authorization": f"Bearer {TOKEN}"},
        event_hooks=github_log.EVENT_HOOKS,
    ) as client:
        response = await client.get("https://api.github.com/repos/o/r?q=query-secret")

    assert response.json()["documentation"] == SECRET_BODY  # body still readable
    (record,) = [r for r in caplog.records if r.name == "github_api"]
    assert record.levelno == logging.WARNING
    assert record.github == {
        "method": "GET",
        "path": "/repos/o/r",
        "token": f"app-installation:42/installation#{github_log.fingerprint(TOKEN)}",
        "status": 403,
        "request_id": "REQ1",
        "accepted_permissions": "checks=read",
        "sso": "required",
        "error": "Resource not accessible [redacted]",
    }
    assert_clean(caplog)


async def test_success_and_graphql_errors_never_log_bodies(caplog):
    def respond(request):
        if request.url.path == "/graphql":
            return httpx.Response(
                200, json={"errors": [{"type": "FORBIDDEN", "message": SECRET_BODY}]}
            )
        return httpx.Response(200, json={"secret": SECRET_BODY})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), event_hooks=github_log.EVENT_HOOKS
    ) as client:
        headers = {"Authorization": f"Bearer {OTHER}"}
        await client.get("https://api.github.com/user", headers=headers)
        await client.post("https://api.github.com/graphql", headers=headers, json={})

    ok, graphql = [r.github for r in caplog.records if r.name == "github_api"]
    assert ok["status"] == 200 and ok["token"].startswith("unlabelled/oauth#")
    assert graphql["graphql_errors"] == "FORBIDDEN"
    assert_clean(caplog)


def test_urllib_error_keeps_body_readable(caplog, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    body = f'{{"message": "Bad credentials", "detail": "{SECRET_BODY}"}}'.encode()

    def opener(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "no", {}, io.BytesIO(body))

    request = urllib.request.Request(
        "https://api.github.com/user", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    with pytest.raises(urllib.error.HTTPError) as raised:
        github_log.urlopen_logged(opener, request, 1)

    assert raised.value.read() == body
    (record,) = [r for r in caplog.records if r.name == "github_api"]
    assert record.github["token"].startswith("env:GITHUB_TOKEN/installation#")
    assert record.github["error"] == "Bad credentials"
    assert_clean(caplog)


def test_urllib_transport_failure_is_logged_without_its_message(caplog):
    def opener(req, timeout):
        raise urllib.error.URLError(f"proxy said {TOKEN}")

    with pytest.raises(urllib.error.URLError):
        github_log.urlopen_logged(opener, urllib.request.Request("https://api.github.com/x"), 1)

    assert 'status="no-response" error="URLError"' in caplog.text
    assert_clean(caplog)
