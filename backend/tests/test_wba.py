"""Generic WBA supplements, but never replaces, guild/worker Bearer authorization."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time

import anyio
import httpx
import pytest
import wba
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from fastapi import FastAPI, Request
from helpers import insert_guild, make_auth_token
from starlette.testclient import TestClient


def _b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


@pytest.fixture
def signer(monkeypatch):
    pytest.importorskip("dnsid.http_signatures")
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
        content_type="application/json",
        origin="http://testserver",
    ):
        created = int(time.time()) if created is None else created
        headers = {"Authorization": f"Bearer {token}", "Signature-Agent": f'sig1="{agent}"'}
        values = {
            '"@method"': method,
            '"@target-uri"': origin + path,
            '"authorization"': headers["Authorization"],
            '"signature-agent";key="sig1"': f'"{agent}"',
        }
        if body:
            headers["Content-Type"] = content_type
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

    @app.post("/form")
    async def form(request: Request):
        return dict(await request.form())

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


@pytest.mark.parametrize("principal", ["guild", "worker", "worker-query"])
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
        if principal == "worker-query":
            path = f"/auth/github/token?guild_id={guild}"
            other_path = f"/auth/github/token?guild_id={other}"
        else:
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
    pytest.importorskip("dnsid.safe_transport")
    import dnsid.safe_transport

    urls = []

    def handle(request):
        urls.append(str(request.url))
        assert request.headers["Accept-Encoding"] == "identity"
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
    pytest.importorskip("dnsid.safe_transport")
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
    pytest.importorskip("dnsid.safe_transport")
    with pytest.raises(httpx.ConnectError):
        wba._fetch_directory("https://127.0.0.1/keys")


def test_signed_multipart_body_remains_readable(echo_client, signer):
    sign, _ = signer
    body = b'--test\r\nContent-Disposition: form-data; name="field"\r\n\r\nvalue\r\n--test--\r\n'
    headers = sign(
        "/form", method="POST", body=body, content_type="multipart/form-data; boundary=test"
    )
    response = echo_client.post("/form", content=body, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {"field": "value"}


@pytest.mark.parametrize("curve", [ec.SECP256R1(), ec.SECP384R1()], ids=["p256", "p384"])
def test_generic_ecdsa_keys(curve):
    key = ec.generate_private_key(curve)
    numbers = key.public_key().public_numbers()
    size = (curve.key_size + 7) // 8
    raw = {
        "kty": "EC",
        "crv": "P-256" if size == 32 else "P-384",
        "x": _b64(numbers.x.to_bytes(size, "big")),
        "y": _b64(numbers.y.to_bytes(size, "big")),
    }
    digest = hashes.SHA256() if size == 32 else hashes.SHA384()
    r, s = decode_dss_signature(key.sign(b"request", ec.ECDSA(digest)))
    signature = r.to_bytes(size, "big") + s.to_bytes(size, "big")
    algorithm = "ecdsa-p256-sha256" if size == 32 else "ecdsa-p384-sha384"
    wba._verify_key(raw, algorithm, signature, b"request")
    wba._verify_key(raw, "", signature, b"request")
    with pytest.raises(InvalidSignature):
        wba._verify_key(raw, algorithm, signature, b"tampered")
    with pytest.raises(ValueError):
        wba._verify_key(raw, "hmac-sha256", signature, b"request")


@pytest.mark.parametrize("algorithm", ["rsa-pss-sha512", "rsa-v1_5-sha256"])
def test_generic_rsa_keys(algorithm):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = key.public_key().public_numbers()
    raw = {"kty": "RSA", "n": _b64(numbers.n.to_bytes(256, "big")), "e": _b64(b"\x01\x00\x01")}
    pss = algorithm == "rsa-pss-sha512"
    scheme = (
        padding.PSS(mgf=padding.MGF1(hashes.SHA512()), salt_length=64)
        if pss
        else padding.PKCS1v15()
    )
    digest = hashes.SHA512() if pss else hashes.SHA256()
    signature = key.sign(b"request", scheme, digest)
    wba._verify_key(raw, algorithm, signature, b"request")
    raw["alg"] = "PS512" if pss else "RS256"
    wba._verify_key(raw, "", signature, b"request")
    with pytest.raises(InvalidSignature):
        wba._verify_key(raw, algorithm, signature, b"tampered")
    with pytest.raises(ValueError):
        wba._verify_key(raw, "hmac-sha256", signature, b"request")


def test_wba_missing_sdk_fails_closed(echo_client, monkeypatch):
    def unavailable(*args):
        raise ImportError("optional SDK not installed")

    monkeypatch.setattr(wba, "verify_wba", unavailable)
    assert (
        echo_client.get(
            "/echo", headers={"Signature-Agent": 'sig1="https://bot.example/keys"'}
        ).status_code
        == 503
    )


def test_headers_limit(echo_client, signer, monkeypatch):
    sign, _ = signer
    monkeypatch.setattr(wba, "_MAX_HEADERS", 1)
    assert echo_client.get("/echo", headers=sign("/echo")).status_code == 431


def test_percent_encoded_target(echo_client, signer):
    sign, _ = signer
    path = "/%65cho?value=%2F%2B"
    assert echo_client.get(path, headers=sign(path)).status_code == 200


def test_trusted_public_origin(signer, monkeypatch):
    sign, _ = signer
    monkeypatch.setenv("PIONEER_WBA_PUBLIC_URL", "https://public.example")
    app = FastAPI()
    app.add_middleware(wba.WebBotAuthMiddleware)

    @app.get("/echo")
    async def echo():
        return {"ok": True}

    # Internal HTTP/Host differs from the signed public origin after ALB TLS termination.
    with TestClient(app, base_url="http://internal:8000") as client:
        headers = sign("/echo", origin="https://public.example")
        headers["X-Forwarded-Host"] = "attacker.example"
        headers["X-Forwarded-Proto"] = "http"
        assert client.get("/echo", headers=headers).status_code == 200
        assert (
            client.get("/echo", headers=sign("/echo", origin="http://internal:8000")).status_code
            == 401
        )


def test_forwarded_headers_not_trusted(echo_client, signer):
    sign, _ = signer
    headers = sign("/echo", origin="https://attacker.example")
    headers["X-Forwarded-Host"] = "attacker.example"
    headers["X-Forwarded-Proto"] = "https"
    assert echo_client.get("/echo", headers=headers).status_code == 401


@pytest.mark.parametrize(
    "origin", ["https://user@public.example", "https://public.example/path", "ftp://public.example"]
)
def test_invalid_public_origin(monkeypatch, origin):
    monkeypatch.setenv("PIONEER_WBA_PUBLIC_URL", origin)
    with pytest.raises(ValueError, match="HTTP\\(S\\) origin"):
        wba.WebBotAuthMiddleware(None)


def test_rsa_size_limit():
    raw = {"kty": "RSA", "n": _b64(b"x" * 1025), "e": _b64(b"\x01\x00\x01")}
    with pytest.raises(ValueError, match="verification limits"):
        wba._verify_key(raw, "rsa-v1_5-sha256", b"invalid", b"request")


def test_signature_expiring_during_discovery_is_rejected(echo_client, signer, monkeypatch):
    sign, directory = signer
    now = int(time.time())
    headers = sign("/echo", created=now - 59)
    clock = [now]
    monkeypatch.setattr(wba.time, "time", lambda: clock[0])

    def fetch(url):
        clock[0] += 7
        return directory

    monkeypatch.setattr(wba, "_fetch_directory", fetch)
    assert echo_client.get("/echo", headers=headers).status_code == 401


async def test_saturation_rejects_before_body_and_preserves_unsigned_threads(signer, monkeypatch):
    sign, directory = signer
    monkeypatch.setattr(wba, "_MAX_IN_FLIGHT", 2)
    app = FastAPI()
    app.add_middleware(wba.WebBotAuthMiddleware)

    @app.get("/echo")
    async def echo():
        return {"ok": True}

    @app.get("/unsigned")
    def unsigned():
        return {"ok": True}

    started = anyio.Event()
    release = threading.Event()
    lock = threading.Lock()
    arrivals = 0
    results = []
    body_read = False

    def fetch(url):
        nonlocal arrivals
        with lock:
            arrivals += 1
            if arrivals == 2:
                anyio.from_thread.run_sync(started.set)
        assert release.wait(10), "Test failed to release discovery workers"
        return directory

    async def unread_body():
        nonlocal body_read
        body_read = True
        yield b"must not be buffered"

    monkeypatch.setattr(wba, "_fetch_directory", fetch)
    default_threads = anyio.to_thread.current_default_thread_limiter()
    previous_limit = default_threads.total_tokens
    default_threads.total_tokens = 1
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:

            async def signed_request():
                results.append(await client.get("/echo", headers=sign("/echo", "invalid-bearer")))

            async with anyio.create_task_group() as group:
                group.start_soon(signed_request)
                group.start_soon(signed_request)
                try:
                    with anyio.fail_after(5):
                        await started.wait()
                        for _ in range(3):
                            rejected = await client.post(
                                "/echo",
                                headers=sign("/echo"),
                                content=unread_body(),
                            )
                            assert rejected.status_code == 503
                            assert rejected.headers["Retry-After"] == "1"
                        assert not body_read
                        assert arrivals == 2
                        assert (await client.get("/unsigned")).status_code == 200
                        assert default_threads.borrowed_tokens == 0
                finally:
                    release.set()
            assert [response.status_code for response in results] == [200, 200]
            assert (await client.get("/echo", headers=sign("/echo"))).status_code == 200
    finally:
        release.set()
        default_threads.total_tokens = previous_limit


async def test_admission_releases_on_failure_and_cancellation(monkeypatch):
    monkeypatch.setattr(wba, "_MAX_IN_FLIGHT", 1)
    app = FastAPI()
    app.add_middleware(wba.WebBotAuthMiddleware)
    headers = {"Signature-Agent": 'sig1="https://bot.example/keys"'}

    @app.api_route("/echo", methods=["GET", "POST"])
    async def echo():
        return {"ok": True}

    def reject(*args):
        raise ValueError("invalid signature")

    async def cancelled_body():
        raise anyio.get_cancelled_exc_class()()
        yield b"unreachable"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        monkeypatch.setattr(wba, "verify_wba", reject)
        for _ in range(3):
            assert (await client.get("/echo", headers=headers)).status_code == 401
        with pytest.raises(anyio.get_cancelled_exc_class()):
            await client.post("/echo", headers=headers, content=cancelled_body())
        monkeypatch.setattr(wba, "verify_wba", lambda *args: None)
        assert (await client.get("/echo", headers=headers)).status_code == 200


async def test_cancellation_keeps_admission_until_verification_thread_finishes(monkeypatch):
    monkeypatch.setattr(wba, "_MAX_IN_FLIGHT", 1)
    app = FastAPI()
    app.add_middleware(wba.WebBotAuthMiddleware)
    headers = {"Signature-Agent": 'sig1="https://bot.example/keys"'}
    started, finished = anyio.Event(), anyio.Event()
    release = threading.Event()
    request_scope = anyio.CancelScope()

    @app.get("/echo")
    async def echo():
        return {"ok": True}

    def verify(*args):
        anyio.from_thread.run_sync(started.set)
        assert release.wait(10)

    monkeypatch.setattr(wba, "verify_wba", verify)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:

        async def request():
            with request_scope:
                await client.get("/echo", headers=headers)
            finished.set()

        async with anyio.create_task_group() as group:
            group.start_soon(request)
            try:
                with anyio.fail_after(5):
                    await started.wait()
                    request_scope.cancel()
                    await anyio.sleep(0)
                    assert (await client.get("/echo", headers=headers)).status_code == 503
                    assert not finished.is_set()
            finally:
                release.set()
        assert finished.is_set()
        assert (await client.get("/echo", headers=headers)).status_code == 200


async def test_admission_covers_downstream_body_retention(monkeypatch):
    monkeypatch.setattr(wba, "_MAX_IN_FLIGHT", 1)
    monkeypatch.setattr(wba, "verify_wba", lambda *args: None)
    app = FastAPI()
    app.add_middleware(wba.WebBotAuthMiddleware)
    headers = {"Signature-Agent": 'sig1="https://bot.example/keys"'}
    started, release = anyio.Event(), anyio.Event()

    @app.post("/echo")
    async def echo(request: Request):
        body = await request.body()
        started.set()
        await release.wait()
        return {"body": body.decode()}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:

        async def request():
            response = await client.post("/echo", headers=headers, content=b"retained")
            assert response.status_code == 200
            assert response.json() == {"body": "retained"}

        async with anyio.create_task_group() as group:
            group.start_soon(request)
            try:
                with anyio.fail_after(5):
                    await started.wait()
                    assert (await client.post("/echo", headers=headers)).status_code == 503
            finally:
                release.set()
        assert (await client.post("/echo", headers=headers)).status_code == 200
