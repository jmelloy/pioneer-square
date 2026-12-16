"""Issuer/key authority and guild authorization regression tests; no live HTTP."""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from foreman.oidc import (
    _MAX_JWKS_BYTES,
    OIDCConfig,
    _decode_jwt_parts,
    _fetch_jwks,
    _NoRedirect,
    is_a2a_receiver_enabled,
    validate_oidc_token,
)
from helpers import insert_guild, make_auth_token

ISSUER = "https://auth.example.com/tenant"
AUDIENCE = "pioneer-square"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _make_jwt(payload, priv, header=None):
    header = {"alg": "EdDSA", "kid": "test-key"} if header is None else header
    h = _b64url(json.dumps(header).encode())
    p = _b64url(json.dumps(payload).encode())
    signing_input = f"{h}.{p}".encode()
    return f"{h}.{p}.{_b64url(priv.sign(signing_input))}"


@pytest.fixture
def identity(monkeypatch):
    monkeypatch.setenv("A2A_RECEIVER_ENABLED", "true")
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("OIDC_GUILD_GRANTS", "[]")
    priv = Ed25519PrivateKey.generate()
    raw = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    jwk = {"kty": "OKP", "crv": "Ed25519", "kid": "test-key", "x": _b64url(raw)}
    claims = {"iss": ISSUER, "sub": "external-agent", "aud": AUDIENCE, "exp": time.time() + 300}
    with patch("foreman.oidc._fetch_jwks", return_value=[jwk]) as fetch:
        yield priv, claims, jwk, fetch


def _grant(monkeypatch, **overrides):
    grant = {"issuer": ISSUER, "subject": "external-agent", "guilds": ["g-oidc-a"]}
    grant.update(overrides)
    monkeypatch.setenv("OIDC_GUILD_GRANTS", json.dumps([grant]))


@pytest.mark.parametrize(
    "value,expected",
    [("true", True), ("TRUE", True), ("1", True), ("yes", True), ("false", False), ("", False)],
)
def test_receiver_flag(monkeypatch, value, expected):
    monkeypatch.setenv("A2A_RECEIVER_ENABLED", value)
    assert is_a2a_receiver_enabled() is expected


def test_config_defaults_when_disabled(monkeypatch):
    for key in ("A2A_RECEIVER_ENABLED", "OIDC_ISSUER", "OIDC_AUDIENCE", "OIDC_GUILD_GRANTS"):
        monkeypatch.delenv(key, raising=False)
    config = OIDCConfig.from_env()
    assert config.audience == AUDIENCE
    assert config.guild_grants == []
    with pytest.raises(ValueError, match="OIDC_ISSUER"):
        config.validate()


@pytest.mark.parametrize(
    "issuer",
    [
        None,
        "",
        " ",
        "http://auth.example.com",
        "https:///path",
        "https://user:pass@auth.example.com",
        "https://auth.example.com?",
        "https://auth.example.com#",
        "https://auth.example.com:bad",
        "https://auth.example.com/\npath",
        "https://auth.example.com\\evil",
    ],
)
def test_bad_issuer_configuration(identity, monkeypatch, issuer):
    priv, claims, _, fetch = identity
    if issuer is None:
        monkeypatch.delenv("OIDC_ISSUER")
    else:
        monkeypatch.setenv("OIDC_ISSUER", issuer)
    with pytest.raises(ValueError):
        OIDCConfig.from_env()
    with pytest.raises(ValueError):
        validate_oidc_token(_make_jwt(claims, priv), OIDCConfig(issuer, AUDIENCE))
    fetch.assert_not_called()


@pytest.mark.parametrize("audience", ["", "  ", None])
def test_bad_audience_configuration(identity, monkeypatch, audience):
    priv, claims, _, fetch = identity
    with pytest.raises(ValueError, match="OIDC_AUDIENCE"):
        validate_oidc_token(_make_jwt(claims, priv), OIDCConfig(ISSUER, audience))
    monkeypatch.setenv("OIDC_AUDIENCE", audience or "")
    with pytest.raises(ValueError):
        OIDCConfig.from_env()
    fetch.assert_not_called()


@pytest.mark.parametrize("aud", [AUDIENCE, ["other", AUDIENCE]])
def test_valid_token_uses_only_trusted_key_url(identity, aud):
    priv, claims, _, fetch = identity
    claims["aud"] = aud
    header = {"alg": "EdDSA", "kid": "test-key", "jku": "http://127.0.0.1/keys"}
    assert validate_oidc_token(_make_jwt(claims, priv, header), OIDCConfig.from_env()) == claims
    fetch.assert_called_once_with(f"{ISSUER}/.well-known/jwks.json")


@pytest.mark.parametrize(
    "issuer",
    [
        "https://attacker.example.com",
        "http://127.0.0.1",
        "http://169.254.169.254",
        ISSUER + "/",
        ISSUER.upper(),
    ],
)
def test_untrusted_issuer_never_fetches(identity, issuer):
    priv, claims, _, fetch = identity
    claims["iss"] = issuer
    with pytest.raises(ValueError, match="Unexpected issuer"):
        validate_oidc_token(_make_jwt(claims, priv), OIDCConfig.from_env())
    fetch.assert_not_called()


@pytest.mark.parametrize("claim", ["iss", "sub", "exp", "aud"])
def test_missing_required_claim(identity, claim):
    priv, claims, _, fetch = identity
    del claims[claim]
    with pytest.raises(ValueError):
        validate_oidc_token(_make_jwt(claims, priv), OIDCConfig.from_env())
    fetch.assert_not_called()


@pytest.mark.parametrize(
    "claim,value",
    [
        ("iss", None),
        ("iss", []),
        ("sub", None),
        ("sub", ""),
        ("sub", {}),
        ("sub", " "),
        ("exp", None),
        ("exp", True),
        ("exp", "9999999999"),
        ("exp", []),
        ("exp", float("nan")),
        ("exp", float("inf")),
        ("exp", 0),
        ("aud", None),
        ("aud", []),
        ("aud", {}),
        ("aud", ""),
        ("aud", "other"),
        ("aud", [AUDIENCE, 42]),
        ("aud", [AUDIENCE, ""]),
        ("nbf", None),
        ("nbf", True),
        ("nbf", "0"),
        ("nbf", float("nan")),
        ("nbf", 9999999999),
    ],
)
def test_malformed_claims_fail_before_fetch(identity, claim, value):
    priv, claims, _, fetch = identity
    claims[claim] = value
    with pytest.raises(ValueError):
        validate_oidc_token(_make_jwt(claims, priv), OIDCConfig.from_env())
    fetch.assert_not_called()


def test_expiry_boundary(identity):
    priv, claims, _, fetch = identity
    claims["exp"] = 1000
    with (
        patch("foreman.oidc.time.time", return_value=1000),
        pytest.raises(ValueError, match="expired"),
    ):
        validate_oidc_token(_make_jwt(claims, priv), OIDCConfig.from_env())
    fetch.assert_not_called()


@pytest.mark.parametrize("header,payload", [([], {}), ({}, []), (None, {}), ({}, None)])
def test_json_parts_must_be_objects(header, payload):
    token = f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(payload).encode())}.AA"
    with pytest.raises(ValueError):
        _decode_jwt_parts(token)


@pytest.mark.parametrize("token", ["", "not.a.jwt.token", "!!!!.!!!!.!!!!", "a.b.c"])
def test_malformed_tokens(identity, token):
    with pytest.raises(ValueError):
        validate_oidc_token(token, OIDCConfig.from_env())
    identity[3].assert_not_called()


@pytest.mark.parametrize(
    "header",
    [
        {"alg": "none"},
        {"alg": "RS256"},
        {"alg": []},
        {"alg": "EdDSA", "kid": []},
        {"alg": "EdDSA", "kid": ""},
    ],
)
def test_invalid_header(identity, header):
    priv, claims, _, fetch = identity
    with pytest.raises(ValueError):
        validate_oidc_token(_make_jwt(claims, priv, header), OIDCConfig.from_env())
    fetch.assert_not_called()


def test_unknown_kid_does_not_fall_back(identity):
    priv, claims, _, _ = identity
    with pytest.raises(ValueError, match="No suitable key"):
        validate_oidc_token(
            _make_jwt(claims, priv, {"alg": "EdDSA", "kid": "unknown"}), OIDCConfig.from_env()
        )


def test_missing_kid_requires_unambiguous_key(identity):
    priv, claims, jwk, fetch = identity
    claims["nbf"] = time.time() - 1
    token = _make_jwt(claims, priv, {"alg": "EdDSA"})
    assert validate_oidc_token(token, OIDCConfig.from_env()) == claims
    fetch.return_value = [jwk, {**jwk, "kid": "another-key"}]
    with pytest.raises(ValueError, match="No suitable key"):
        validate_oidc_token(token, OIDCConfig.from_env())


def test_invalid_signature(identity):
    _, claims, _, _ = identity
    with pytest.raises(ValueError, match="signature is invalid"):
        validate_oidc_token(_make_jwt(claims, Ed25519PrivateKey.generate()), OIDCConfig.from_env())


@pytest.mark.parametrize(
    "field,value",
    [
        ("kty", "RSA"),
        ("crv", "X25519"),
        ("alg", "RS256"),
        ("use", "enc"),
        ("key_ops", ["sign"]),
        ("key_ops", "verify"),
        ("x", None),
        ("x", "bad"),
    ],
)
def test_incompatible_key(identity, field, value):
    priv, claims, jwk, _ = identity
    jwk[field] = value
    with pytest.raises(ValueError, match="Invalid"):
        validate_oidc_token(_make_jwt(claims, priv), OIDCConfig.from_env())


def test_fetch_failure_is_auth_failure(identity):
    priv, claims, _, fetch = identity
    fetch.side_effect = OSError("connection refused")
    with pytest.raises(ValueError, match="Could not fetch JWKS"):
        validate_oidc_token(_make_jwt(claims, priv), OIDCConfig.from_env())


@pytest.mark.parametrize(
    "raw",
    [b"not json", b"[]", b"{}", b'{"keys": {}}', b'{"keys": [null]}', b" " * (_MAX_JWKS_BYTES + 1)],
)
def test_bad_jwks_response(raw):
    opener = MagicMock()
    opener.open.return_value.__enter__.return_value.read.return_value = raw
    with patch("urllib.request.build_opener", return_value=opener), pytest.raises(ValueError):
        _fetch_jwks(ISSUER + "/.well-known/jwks.json")


def test_valid_jwks_response_is_bounded():
    opener = MagicMock()
    response = opener.open.return_value.__enter__.return_value
    response.read.return_value = b'{"keys": []}'
    with patch("urllib.request.build_opener", return_value=opener):
        assert _fetch_jwks(ISSUER) == []
    response.read.assert_called_once_with(_MAX_JWKS_BYTES + 1)


def test_jwks_redirects_disabled():
    # Exercise urllib's real redirect handler, without making a network request.
    opener = urllib.request.build_opener(_NoRedirect())
    req = urllib.request.Request(ISSUER)
    headers = {"Location": "http://127.0.0.1/keys"}
    with pytest.raises(urllib.error.HTTPError):
        opener.error("http", req, MagicMock(), 302, "Found", headers)
    with patch("urllib.request.build_opener", return_value=opener) as build:
        with patch.object(
            opener, "open", side_effect=urllib.error.HTTPError(ISSUER, 302, "Found", headers, None)
        ) as open_mock:
            with pytest.raises(urllib.error.HTTPError):
                _fetch_jwks(ISSUER)
            open_mock.assert_called_once()
            assert open_mock.call_args.kwargs == {"timeout": 10}
        assert isinstance(build.call_args.args[0], _NoRedirect)


@pytest.mark.parametrize(
    "grants",
    [
        "not-json",
        "null",
        "{}",
        "[null]",
        "[{}]",
        '[{"issuer":"http://bad", "subject":"agent", "guilds":[]}]',
        '[{"issuer":"https://auth.example.com", "subject":"", "guilds":[]}]',
        '[{"issuer":"https://auth.example.com", "subject":"agent", "guilds":"*"}]',
        '[{"issuer":"https://auth.example.com", "subject":"agent", "guilds":["*"]}]',
    ],
)
def test_invalid_grants_configuration(identity, monkeypatch, grants):
    monkeypatch.setenv("OIDC_GUILD_GRANTS", grants)
    with pytest.raises(ValueError):
        OIDCConfig.from_env()


@pytest.mark.parametrize(
    "overrides", [{}, {"subject": "different"}, {"issuer": "https://other.example.com"}]
)
def test_grants_match_entire_identity(identity, monkeypatch, overrides):
    _grant(monkeypatch, **overrides)
    config = OIDCConfig.from_env()
    assert config.permits_guild(ISSUER, "external-agent", "g-oidc-a") == (not overrides)
    assert not config.permits_guild(ISSUER, "external-agent", "g-oidc-b")


@pytest.mark.parametrize(
    "config_change", ["disabled", "missing-issuer", "empty-audience", "bad-grants", "valid"]
)
def test_discovery_only_advertises_usable_trust(client, identity, monkeypatch, config_change):
    from routes.wellknown import _oidc_security_schemes

    if config_change == "disabled":
        monkeypatch.delenv("A2A_RECEIVER_ENABLED")
    elif config_change == "missing-issuer":
        monkeypatch.delenv("OIDC_ISSUER")
    elif config_change == "empty-audience":
        monkeypatch.setenv("OIDC_AUDIENCE", "")
    elif config_change == "bad-grants":
        monkeypatch.setenv("OIDC_GUILD_GRANTS", "null")
    schemes, security = _oidc_security_schemes()
    response = client[0].get("/.well-known/agent.json")
    assert response.status_code == 200
    assert ("oidc" in response.json().get("securitySchemes", {})) == (config_change == "valid")
    if config_change == "valid":
        assert schemes["oidc"]["openIdConnectUrl"] == ISSUER + "/.well-known/openid-configuration"
        assert security == [{"oidc": []}]
    else:
        assert (schemes, security) == (None, None)


@pytest.mark.parametrize("route", ["query", "path", "mcp"])
def test_real_token_cannot_cross_guild_boundary(client, identity, monkeypatch, route):
    test_client, db_url = client
    insert_guild(db_url, "g-oidc-a")
    insert_guild(db_url, "g-oidc-b")
    make_auth_token(db_url)
    _grant(monkeypatch)
    priv, claims, _, _ = identity
    claims["guild"] = "g-oidc-b"  # A caller's guild claim cannot provision membership.
    token = _make_jwt(claims, priv)
    headers = {"Authorization": f"Bearer {token}"}
    if route == "query":
        url = "/auth/github/token?guild_id={}"
    elif route == "path":
        url = "/guilds/{}/webhook-secret"
    if route == "mcp":
        for guild, status in [("g-oidc-a", 200), ("g-oidc-b", 403), ("g-unknown", 404)]:
            response = test_client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "list_tasks", "arguments": {"guild_id": guild}},
                },
            )
            assert response.status_code == status
    else:
        assert test_client.get(url.format("g-oidc-a"), headers=headers).status_code == 200
        assert test_client.get(url.format("g-oidc-b"), headers=headers).status_code == 403
        assert test_client.get(url.format("g-unknown"), headers=headers).status_code == 404


@pytest.mark.parametrize("part", ["header", "payload", "grants"])
def test_nested_json_is_controlled_failure(identity, monkeypatch, part):
    nested = "[" * 2000 + "0" + "]" * 2000
    if part == "grants":
        monkeypatch.setenv("OIDC_GUILD_GRANTS", nested)
        with pytest.raises(ValueError):
            OIDCConfig.from_env()
    else:
        parts = [_b64url(b"{}"), _b64url(b"{}"), "AA"]
        parts[0 if part == "header" else 1] = _b64url(nested.encode())
        with pytest.raises(ValueError):
            validate_oidc_token(".".join(parts), OIDCConfig.from_env())
    identity[3].assert_not_called()


def test_native_auth_ignores_unusable_optional_oidc(client, identity, monkeypatch):
    test_client, db_url = client
    insert_guild(db_url, "g-oidc-native")
    member_token = make_auth_token(db_url)
    worker = test_client.post(
        "/guilds/g-oidc-native/workers",
        headers={"Authorization": f"Bearer {member_token}"},
        json={"repos": ["owner/repo"]},
    ).json()
    monkeypatch.setenv("OIDC_ISSUER", "http://not-trusted")
    monkeypatch.setenv("OIDC_GUILD_GRANTS", "invalid-json")
    for token in (member_token, worker["auth_token"]):
        response = test_client.get(
            "/guilds/g-oidc-native/webhook-secret", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 200
    identity[3].assert_not_called()


def test_attribution_and_denial_statuses(client, identity, monkeypatch):
    import asyncio

    from auth_deps import authorize_worker_or_member
    from fastapi import HTTPException

    _, db_url = client
    insert_guild(db_url, "g-oidc-a")
    priv, claims, _, fetch = identity
    token = _make_jwt(claims, priv)
    _grant(monkeypatch)
    principal = asyncio.run(authorize_worker_or_member("g-oidc-a", token))
    assert json.loads(principal.removeprefix("oidc:")) == [ISSUER, claims["sub"]]
    for config, expected in [("[]", 403), ("null", 401)]:
        monkeypatch.setenv("OIDC_GUILD_GRANTS", config)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(authorize_worker_or_member("g-oidc-a", token))
        assert exc.value.status_code == expected
    monkeypatch.setenv("A2A_RECEIVER_ENABLED", "false")
    fetch.reset_mock()
    for credential in (token, None, "malformed"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(authorize_worker_or_member("g-oidc-a", credential))
        assert exc.value.status_code == 401
    fetch.assert_not_called()
