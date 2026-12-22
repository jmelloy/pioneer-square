"""GitHub's HTTPS callback must never deliver a browser session to the native app."""

from io import BytesIO
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import oauth
import pytest
from routes import auth

# RFC 7636 Appendix B
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
LOGIN = "/auth/github/native/login"
CALLBACK = "/auth/github/callback"
EXCHANGE = "/auth/github/native/exchange"
REDIRECT = f"https://pioneer.example{CALLBACK}"


@pytest.fixture
def github(monkeypatch):
    monkeypatch.setattr(auth, "GITHUB_CLIENT_ID", "client")
    monkeypatch.setattr(oauth, "GITHUB_CLIENT_ID", "client")
    monkeypatch.setattr(oauth, "GITHUB_REDIRECT_URI", REDIRECT)
    monkeypatch.setattr(oauth, "_native_attempts", {})
    monkeypatch.setattr(oauth, "oauth_states", {})
    provider = Mock(
        side_effect=[
            BytesIO(b'{"access_token":"gh-secret"}'),
            BytesIO(b'{"id":1703001,"login":"native-user"}'),
        ]
    )
    monkeypatch.setattr(oauth.urllib.request, "urlopen", provider)
    return provider


def start(c):
    response = c.get(LOGIN, params={"code_challenge": CHALLENGE})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body.keys() == {"url", "state"}
    url = urlsplit(body["url"])
    assert (url.scheme, url.netloc, url.path) == ("https", "github.com", "/login/oauth/authorize")
    params = parse_qs(url.query)
    assert params["redirect_uri"] == [REDIRECT]
    assert params["state"] == [body["state"]]
    assert params["code_challenge"] == [CHALLENGE]
    assert params["code_challenge_method"] == ["S256"]
    return body["state"]


def callback(c, state, **params):
    return c.get(CALLBACK, params={"state": state, **params}, follow_redirects=False)


def handoff(c, state):
    response = callback(c, state, code="github-code", return_to="https://example.org")
    assert response.status_code == 307
    url = urlsplit(response.headers["location"])
    assert (url.scheme, url.netloc, url.path, url.fragment) == (
        "pioneersquare",
        "oauth",
        "/callback",
        "",
    )
    query = parse_qs(url.query)
    assert query.keys() == {"state", "code"}
    assert query["state"] == [state]
    (code,) = query["code"]
    assert code != "github-code"
    return {"state": state, "code": code, "code_verifier": VERIFIER}


def test_native_exchange_and_replay(client, github):
    c, _ = client
    state = start(c)
    body = handoff(c, state)
    assert callback(c, state, code="other").status_code == 400
    github.assert_not_called()

    response = c.post(EXCHANGE, json=body)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json().keys() == {"login_token"}
    token = response.json()["login_token"]
    assert token not in body.values() and token != "gh-secret"
    assert (
        c.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).json()["github_username"]
        == "native-user"
    )
    request = github.call_args_list[0].args[0]
    fields = parse_qs(request.data.decode())
    assert fields["code"] == ["github-code"]
    assert fields["code_verifier"] == [VERIFIER]
    assert fields["redirect_uri"] == [REDIRECT]
    assert c.post(EXCHANGE, json=body).status_code == 400
    assert callback(c, state, code="github-code").status_code == 400
    assert github.call_count == 2


def test_native_provider_failure_is_private_and_consumes_handoff(client, github):
    c, _ = client
    body = handoff(c, start(c))
    github.side_effect = [BytesIO(b'{"error":"bad_verification_code","private":"gh-secret"}')]
    response = c.post(EXCHANGE, json=body)
    assert response.status_code == 502
    assert "gh-secret" not in response.text
    assert c.post(EXCHANGE, json=body).status_code == 400
    assert github.call_count == 1


def test_native_login_requires_matching_attempt_and_verifier(client, github):
    c, _ = client
    state = start(c)
    assert (
        c.post(EXCHANGE, json={"state": state, "code": "", "code_verifier": VERIFIER}).status_code
        == 400
    )
    body = handoff(c, state)
    other = handoff(c, start(c))
    for bad in ({"state": other["state"]}, {"code": other["code"]}, {"code_verifier": "x" * 43}):
        assert c.post(EXCHANGE, json=body | bad).status_code == 400
    for verifier in ("x" * 42, "x" * 129, "+" * 43):
        assert c.post(EXCHANGE, json=body | {"code_verifier": verifier}).status_code == 422
    github.assert_not_called()


def test_native_login_limits_pending_attempts_without_evicting_active_users(
    client, github, monkeypatch
):
    c, _ = client
    monkeypatch.setattr(oauth, "_MAX_NATIVE_ATTEMPTS", 1)
    state = start(c)
    assert c.get(LOGIN, params={"code_challenge": CHALLENGE}).status_code == 429
    assert c.post(EXCHANGE, json=handoff(c, state)).status_code == 200
    assert start(c) != state


def test_native_login_expiry(client, github, monkeypatch):
    c, _ = client
    now = 1000
    monkeypatch.setattr(oauth, "monotonic", lambda: now)
    pending = start(c)
    body = handoff(c, start(c))
    now += 61
    assert c.post(EXCHANGE, json=body).status_code == 400
    now += 240
    assert callback(c, pending, code="github-code").status_code == 400
    github.assert_not_called()


def test_native_denial_consumes_state_and_does_not_reflect_input(client, github):
    c, _ = client
    state = start(c)
    denial = callback(c, state, error="untrusted", error_description="private")
    assert (
        denial.headers["location"]
        == f"pioneersquare://oauth/callback?state={state}&error=access_denied"
    )
    assert callback(c, state, code="github-code").status_code == 400
    github.assert_not_called()


def test_native_login_requires_s256_and_backend_callback(client, github, monkeypatch):
    c, _ = client
    for challenge in ("", "a" * 42, "a" * 44, "=" * 43):
        assert c.get(LOGIN, params={"code_challenge": challenge}).status_code == 422
    for uri in ("https://pioneer.example/", f"http://pioneer.example{CALLBACK}"):
        monkeypatch.setattr(oauth, "GITHUB_REDIRECT_URI", uri)
        response = c.get(LOGIN, params={"code_challenge": CHALLENGE})
        assert response.status_code == 503
        assert "GITHUB_REDIRECT_URI" in response.json()["detail"]
    github.assert_not_called()


@pytest.mark.parametrize("web_callback", [False, True])
def test_web_login_cannot_redeem_native_state_and_still_works(client, github, web_callback):
    c, _ = client
    native = start(c)
    assert (
        c.post("/auth/github/exchange", json={"state": native, "code": "github-code"}).status_code
        == 400
    )
    body = handoff(c, native)
    assert c.post("/auth/github/exchange", json=body).status_code == 400
    url = c.get("/auth/github/login", params={"return_to": "https://team.localhost"}).json()["url"]
    params = parse_qs(urlsplit(url).query)
    assert "code_challenge" not in params
    state = params["state"][0]
    assert c.post(EXCHANGE, json=body | {"state": state}).status_code == 400
    assert c.post("/auth/github/exchange", json=body | {"state": state}).status_code == 400
    assert callback(c, state, code="github-code").status_code == 400
    github.assert_not_called()

    if web_callback:
        response = callback(c, state, code="web-code")
        target = urlsplit(response.headers["location"])
        assert target.netloc == "team.localhost"
        assert parse_qs(target.query)["gh_token"] == ["gh-secret"]
    else:
        response = c.post("/auth/github/exchange", json={"state": state, "code": "web-code"})
        assert response.json()["gh_token"] == "gh-secret"
    assert "code_verifier" not in parse_qs(github.call_args_list[0].args[0].data.decode())
