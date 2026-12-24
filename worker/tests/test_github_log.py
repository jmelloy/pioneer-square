"""Worker GitHub API logs never contain the token."""

import io
import logging
import urllib.error
import urllib.request

import httpx
import pytest
from pioneer_worker import github_log

TOKEN = "ghs_SuperSecretWorkerToken123"


async def test_client_hook_logs_github_only(caplog):
    caplog.set_level(logging.INFO)

    def respond(request):
        return httpx.Response(403, json={"message": f"denied {TOKEN}", "x": "private-body"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
        headers={"Authorization": f"Bearer {TOKEN}"},
        event_hooks=github_log.EVENT_HOOKS,
    ) as client:
        await client.get("https://backend.example/auth/github/publish-token")
        await client.get("https://api.github.com/repos/o/r")

    (record,) = [r for r in caplog.records if r.name == github_log.logger.name]
    assert record.github["token"] == github_log.describe_token(TOKEN)
    assert record.github["error"] == "denied [redacted]"
    assert TOKEN not in caplog.text and "private-body" not in caplog.text


def test_urllib_error_is_logged_and_still_readable(caplog):
    body = b'{"message": "Not Found"}'

    def opener(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 404, "no", {}, io.BytesIO(body))

    request = urllib.request.Request(
        "https://api.github.com/repos/o/r/hooks", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    with pytest.raises(urllib.error.HTTPError) as raised:
        github_log.urlopen_logged(opener, request, 1)

    assert raised.value.read() == body
    assert 'error="Not Found"' in caplog.text
    assert TOKEN not in caplog.text


def test_gh_cli_log_omits_arguments_and_secrets(caplog):
    caplog.set_level(logging.INFO)

    github_log.log_gh(["pr", "create", "--body", "private-body"], "/repo", TOKEN, 0, "")
    github_log.log_gh(["pr", "view", "1"], "/repo", TOKEN, 1, f"HTTP 401 {TOKEN}")

    ok, failed = [r for r in caplog.records if r.name == github_log.logger.name]
    assert ok.github["command"] == "pr create" and ok.github["rc"] == 0
    assert failed.levelno == logging.WARNING
    assert failed.github["error"] == "HTTP 401 [redacted]"
    assert TOKEN not in caplog.text and "private-body" not in caplog.text
