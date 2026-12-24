import httpx
import pytest
from github_errors import github_http_error


@pytest.mark.parametrize(
    ("status", "headers", "code"),
    [
        (401, {}, "github_reconnect_required"),
        (
            403,
            {"X-GitHub-SSO": "required; url=https://github.com/orgs/example/sso?request=abc"},
            "github_sso_required",
        ),
        (403, {}, None),
        (403, {"X-RateLimit-Remaining": "0"}, None),
        (403, {"X-GitHub-SSO": "partial-results; organizations=123"}, None),
        (404, {}, None),
    ],
)
def test_github_error_classification(status, headers, code):
    error = github_http_error(httpx.Response(status, headers=headers, text="denied"))
    assert error.status_code == status
    if code:
        assert error.detail["code"] == code
        if code == "github_sso_required":
            assert error.detail["authorization_url"] == (
                "https://github.com/orgs/example/sso?request=abc"
            )
    else:
        assert error.detail == "GitHub error: denied"
