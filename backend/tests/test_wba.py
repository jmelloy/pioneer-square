"""Generic WBA supplements, but never replaces, guild/worker Bearer authorization."""

from __future__ import annotations

import base64
import hashlib
import json
import time

import httpx
import pytest
import wba
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from fastapi import FastAPI, Request
from helpers import insert_guild, make_auth_token
from starlette.testclient import TestClient

pytest.importorskip("dnsid.http_signatures")


def _b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


@pytest.fixture
def signer(monkeypatch):
    key = ed25519.Ed25519PrivateKey.generate()
    raw = {
        "kty": "OKP",
        "crv": "Ed25519",
        "x": _b64(
            key.public_key().public_bytes(
                serialization.Encoding.Raw,
                serialization.PublicFormat.Raw,
            )
        ),
    }
    thumbprint = _b64(
        hashlib.sha256(
            json.dumps(
                raw,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).digest()
    )
    # A normal HTTPS JWKS, with no DNSid, directory signature, or thumbprint kid.
    directory = {"keys": [{**raw, "kid": "ordinary-key-id"}]}
    monkeypatch.setattr(wba, "_fetch_directory", lambda url: directory)

    def sign(
        path,
        token="bearer",
        method="GET",
        body=b"",
        *,
        created=None,
        components=None,
        agent="https://bot.example/keys",
        algorithm="",
    ):
        created = int(time.time()) if created is None else created
        headers = {"Authorization": f"Bearer {token}", "Signature-Agent": f'sig1="{agent}"'}
        values = {
            '"@method"': method,
            '"@target-uri"': "http://testserver" + path,
            '"authorization"': headers["Authorization"],
            '"signature-agent";key="sig1"': f'"{agent}"',
        }
        if body:
            headers["Content-Type"] = "application/json"
            headers["Content-Digest"] = (
                "sha-256=:"
                + base64.b64encode(
                    hashlib.sha256(body).digest(),
                ).decode()
                + ":"
            )
            values['"content-type"'] = headers["Content-Type"]
            values['"content-digest"'] = headers["Content-Digest"]
        names = list(values) if components is None else components
        params = (
            "("
            + " ".join(names)
            + ")"
            + f';created={created};expires={created + 60};keyid="{thumbprint}";tag="web-bot-auth"'
        )
        if algorithm:
            params += f';alg="{algorithm}"'
        # Independently assemble the RFC 9421 signature base, not the verifier's helper.
        message = "\n".join(f"{name}: {values[name]}" for name in names)
        message += '\n"@signature-params": ' + params
        headers["Signature-Input"] = "sig1=" + params
        headers["Signature"] = (
            "sig1=:" + base64.b64encode(key.sign(message.encode())).decode() + ":"
        )
        return headers

    return sign, directory


@pytest.fixture
def echo_client():
    app = FastAPI()
    app.add_middleware(wba.WebBotAuthMiddleware)

    @app.api_route("/echo", methods=["GET", "POST"])
    async def echo(request: Request):
        return {"body": (await request.body()).decode()}

    with TestClient(app) as client:
        yield client


def test_generic_wba_preserves_body(echo_client, signer):
    sign, _ = signer
    body = b'{"hello":"world"}'
    response = echo_client.post(
        "/echo", content=body, headers=sign("/echo", method="POST", body=body)
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"body": body.decode()}


@pytest.mark.parametrize(
    "failure",
    [
        "signature",
        "expired",
        "future",
        "method",
        "query",
        "bearer",
        "body",
        "coverage",
        "agent",
        "missing-signature",
        "algorithm",
        "key",
        "ambiguous-key",
        "missing-agent",
    ],
)
def test_invalid_wba_is_rejected(echo_client, signer, failure):
    sign, directory = signer
    body = b'{"ok":true}'
    kwargs = {}
    if failure == "expired":
        kwargs["created"] = int(time.time()) - 120
    elif failure == "future":
        kwargs["created"] = int(time.time()) + 120
    elif failure == "coverage":
        kwargs["components"] = ['"@method"', '"@target-uri"', '"signature-agent";key="sig1"']
    elif failure == "algorithm":
        kwargs["algorithm"] = "hmac-sha256"
    headers = sign("/echo", method="POST", body=body, **kwargs)
    path, method = "/echo", "POST"
    if failure == "signature":
        headers["Signature"] = "sig1=:AAAA:"
    elif failure == "method":
        method = "GET"
    elif failure == "query":
        path += "?guild_id=other"
    elif failure == "bearer":
        headers["Authorization"] = "Bearer stolen"
    elif failure == "body":
        body = b'{"ok":false}'
    elif failure == "agent":
        headers["Signature-Agent"] = 'sig1="https://other.example/keys"'
    elif failure == "missing-signature":
        del headers["Signature"]
    elif failure == "missing-agent":
        del headers["Signature-Agent"]
    elif failure == "key":
        directory["keys"][0]["x"] = _b64(bytes(32))
    elif failure == "ambiguous-key":
        directory["keys"] *= 2
    response = echo_client.request(method, path, content=body, headers=headers)
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid Web Bot Auth signature"}


def test_unsigned_requests_unchanged(echo_client, monkeypatch):
    def unexpected(*args):
        pytest.fail("Unsigned request must not use WBA or optional DNSid SDK")

    monkeypatch.setattr(wba, "verify_wba", unexpected)
    assert echo_client.post("/echo", content=b"unsigned").json() == {"body": "unsigned"}


@pytest.mark.parametrize("principal", ["guild", "worker"])
def test_wba_keeps_bearer_authorization(client, signer, principal):
    test_client, db_url = client
    sign, _ = signer
    guild = f"g-wba-{principal}"
    other = f"g-wba-other-{principal}"
    insert_guild(db_url, guild)
    insert_guild(db_url, other, owner_user_id=None)
    if principal == "guild":
        token = make_auth_token(db_url)
        path = f"/guilds/{guild}"
        other_path = f"/guilds/{other}"
        expected_denied = 403
    else:
        worker = test_client.post(f"/guilds/{guild}/workers", json={"repos": []})
        assert worker.status_code == 200, worker.text
        token = worker.json()["auth_token"]
        path = f"/guilds/{guild}/foreman/env-vars"
        other_path = f"/guilds/{other}/foreman/env-vars"
        expected_denied = 401
    assert test_client.get(path, headers=sign(path, token)).status_code == 200
    # The same verified generic signer cannot grant access to another guild.
    assert (
        test_client.get(other_path, headers=sign(other_path, token)).status_code == expected_denied
    )
    assert test_client.get(path, headers=sign(path, "invalid")).status_code == 401
    assert test_client.get(path, headers={"Authorization": f"Bearer {token}"}).status_code == 200
    missing = sign(path, token)
    del missing["Authorization"]
    assert test_client.get(path, headers=missing).status_code == 401
    invalid = sign(path, token)
    invalid["Signature"] = "sig1=:AAAA:"
    assert test_client.get(path, headers=invalid).status_code == 401


@pytest.mark.parametrize("url", ["http://bot.example/keys", "https://user@bot.example/keys"])
def test_unsafe_agent_rejected_before_fetch(echo_client, signer, monkeypatch, url):
    sign, _ = signer
    monkeypatch.setattr(wba, "_fetch_directory", lambda url: pytest.fail("Unsafe discovery URL"))
    assert echo_client.get("/echo", headers=sign("/echo", agent=url)).status_code == 401


def test_body_limit(echo_client, signer, monkeypatch):
    sign, _ = signer
    monkeypatch.setattr(wba, "_MAX_BODY", 2)
    response = echo_client.post(
        "/echo", content=b"abc", headers=sign("/echo", method="POST", body=b"abc")
    )
    assert response.status_code == 413


def test_directory_fetch(monkeypatch):
    import dnsid.safe_transport

    urls = []

    def handle(request):
        urls.append(str(request.url))
        return httpx.Response(200, stream=httpx.ByteStream(b'{"keys":[]}'))

    monkeypatch.setattr(
        dnsid.safe_transport, "make_ssrf_safe_transport", lambda: httpx.MockTransport(handle)
    )
    assert wba._fetch_directory("https://bot.example/keys?version=1") == {"keys": []}
    assert urls == ["https://bot.example/keys?version=1"]


@pytest.mark.parametrize(
    "failure", ["redirect", "status", "encoding", "size", "duplicates", "media"]
)
def test_directory_failures(monkeypatch, failure):
    import dnsid.safe_transport

    def handle(request):
        if failure == "redirect":
            return httpx.Response(302, headers={"location": "https://other.example/keys"})
        if failure == "status":
            return httpx.Response(404)
        if failure == "encoding":
            return httpx.Response(200, headers={"content-encoding": "identity"})
        if failure == "size":
            return httpx.Response(200, stream=httpx.ByteStream(b"x" * (1024 * 1024 + 1)))
        if failure == "duplicates":
            return httpx.Response(200, stream=httpx.ByteStream(b'{"keys":[],"keys":[]}'))
        return httpx.Response(200, json={"keys": []})

    monkeypatch.setattr(
        dnsid.safe_transport, "make_ssrf_safe_transport", lambda: httpx.MockTransport(handle)
    )
    path = wba._DIRECTORY_PATH if failure == "media" else "/keys"
    with pytest.raises(ValueError):
        wba._fetch_directory("https://bot.example" + path)


def test_directory_blocks_private_addresses():
    with pytest.raises(httpx.ConnectError):
        wba._fetch_directory("https://127.0.0.1/keys")
