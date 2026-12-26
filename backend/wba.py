"""Optional Web Bot Auth request verification; Bearer authorization remains mandatory.

RFC 9421 parsing/canonicalization and SSRF-safe transport come from the optional
DNSid SDK, but verification uses directly fetched generic JWKS, not DNSid trust.
"""

from __future__ import annotations

import base64
import json
import os
import time
from typing import NoReturn
from urllib.parse import quote, urlsplit

import anyio
import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from starlette.requests import Request
from starlette.responses import JSONResponse

_MAX_BODY = 8 * 1024 * 1024
_MAX_HEADERS = 64 * 1024
_MAX_IN_FLIGHT = 4
_DIRECTORY_TYPE = "application/http-message-signatures-directory+json"
_DIRECTORY_PATH = "/.well-known/http-message-signatures-directory"


def _reject(message: str) -> NoReturn:
    raise ValueError(message)


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _reject("Duplicate JSON member")
        result[key] = value
    return result


def _fetch_directory(url: str) -> dict:
    from dnsid.safe_transport import make_ssrf_safe_transport

    # Pin connections to checked public addresses; preflight DNS checks alone race.
    with httpx.Client(
        transport=make_ssrf_safe_transport(),
        timeout=10,
        trust_env=False,
    ) as client:
        with client.stream(
            "GET",
            url,
            headers={"Accept": _DIRECTORY_TYPE, "Accept-Encoding": "identity"},
        ) as response:
            if sum(len(k) + len(v) for k, v in response.headers.raw) > _MAX_HEADERS:
                _reject("WBA directory headers too large")
            if response.status_code != 200 or "content-encoding" in response.headers:
                _reject("WBA directory fetch failed")
            if urlsplit(url).path == _DIRECTORY_PATH and (
                response.headers.get("content-type", "").split(";", 1)[0].lower() != _DIRECTORY_TYPE
            ):
                _reject("Invalid WBA directory media type")
            body = bytearray()
            for chunk in response.iter_raw():
                if len(body) + len(chunk) > 1024 * 1024:
                    _reject("WBA directory too large")
                body.extend(chunk)
    directory = json.loads(body, object_pairs_hook=_json_object)
    if not isinstance(directory, dict):
        _reject("Invalid JWKS")
    return directory


def _decode(value: str) -> bytes:
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def _verify_key(raw: dict, algorithm: str, signature: bytes, message: bytes) -> None:
    """Verify RFC 9421 asymmetric algorithms using cryptography, never shared HMAC."""
    if raw.get("use", "sig") != "sig" or "verify" not in raw.get("key_ops", ["verify"]):
        _reject("JWK does not permit signature verification")
    kty, curve = raw.get("kty"), raw.get("crv")
    if kty == "OKP" and curve == "Ed25519":
        if algorithm not in ("", "ed25519") or raw.get("alg", "EdDSA") != "EdDSA":
            _reject("Signature algorithm mismatch")
        ed25519.Ed25519PublicKey.from_public_bytes(_decode(raw["x"])).verify(signature, message)
    elif kty == "EC" and curve in ("P-256", "P-384"):
        size, curve_type, digest, http_alg, jose_alg = (
            (32, ec.SECP256R1, hashes.SHA256, "ecdsa-p256-sha256", "ES256")
            if curve == "P-256"
            else (48, ec.SECP384R1, hashes.SHA384, "ecdsa-p384-sha384", "ES384")
        )
        if algorithm not in ("", http_alg) or raw.get("alg", jose_alg) != jose_alg:
            _reject("Signature algorithm mismatch")
        if len(signature) != 2 * size:
            _reject("Invalid ECDSA signature length")
        x, y = _decode(raw["x"]), _decode(raw["y"])
        if len(x) != size or len(y) != size:
            _reject("Invalid EC coordinates")
        key = ec.EllipticCurvePublicNumbers(
            int.from_bytes(x, "big"),
            int.from_bytes(y, "big"),
            curve_type(),
        ).public_key()
        der = encode_dss_signature(
            int.from_bytes(signature[:size], "big"),
            int.from_bytes(signature[size:], "big"),
        )
        key.verify(der, message, ec.ECDSA(digest()))
    elif kty == "RSA":
        algorithms = {
            "rsa-pss-sha512": (
                "PS512",
                hashes.SHA512(),
                padding.PSS(
                    mgf=padding.MGF1(hashes.SHA512()),
                    salt_length=64,
                ),
            ),
            "rsa-v1_5-sha256": ("RS256", hashes.SHA256(), padding.PKCS1v15()),
        }
        if not algorithm:
            algorithm = {"PS512": "rsa-pss-sha512", "RS256": "rsa-v1_5-sha256"}.get(
                raw.get("alg"),
                "",
            )
        if algorithm not in algorithms:
            _reject("RSA requires a supported signature or JWK algorithm")
        jose_alg, digest, scheme = algorithms[algorithm]
        if raw.get("alg", jose_alg) != jose_alg:
            _reject("Signature algorithm mismatch")
        exponent, modulus = _decode(raw["e"]), _decode(raw["n"])
        if len(exponent) > 4 or not 256 <= len(modulus) <= 1024:
            _reject("RSA key outside verification limits")
        key = rsa.RSAPublicNumbers(
            int.from_bytes(exponent, "big"),
            int.from_bytes(modulus, "big"),
        ).public_key()
        if key.key_size < 2048:
            _reject("RSA key too small")
        key.verify(signature, message, scheme, digest)
    else:
        _reject("Unsupported WBA key type")


def verify_wba(method: str, url: str, headers: dict[str, str], body: bytes) -> None:
    """Verify a generic WBA signature; return no guild, user, or worker principal."""
    from dnsid._verification_budget import verification_budget
    from dnsid.http_signatures import (
        _build_signature_base,
        _check_content_digest,
        _parse_signature_dictionary,
    )
    from dnsid.models import JWK, HttpRequest, SignatureParams, _parse_sf_dictionary

    params = SignatureParams.parse_dictionary(headers.get("signature-input", ""))
    signatures = _parse_signature_dictionary(headers.get("signature", ""))
    candidates = [p for p in params.values() if p.tag == "web-bot-auth"]
    if len(candidates) != 1:
        _reject("Expected one WBA request signature")
    param = candidates[0]
    if param.label not in signatures or len(param.components) > 32:
        _reject("Missing WBA signature or excessive components")
    now = time.time()
    if (
        type(param.created) is not int
        or type(param.expires) is not int
        or not 0 < param.expires - param.created <= 86400
        or param.created > now + 5
        or param.expires < now - 5
    ):
        _reject("Invalid WBA signature lifetime")
    required = {"@method", "@target-uri", "authorization"}
    if body:
        required.add("content-digest")
    if "content-type" in headers:
        required.add("content-type")
    required.add(f'signature-agent;key="{param.label}"')
    if not required.issubset(param.components):
        _reject("Missing required WBA request coverage")
    agents = _parse_sf_dictionary(headers.get("signature-agent", ""))
    agent, attributes = agents[param.label]
    if not isinstance(agent, str) or attributes:
        _reject("Invalid Signature-Agent member")
    parsed = urlsplit(agent)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or len(agent) > 4096
    ):
        _reject("Signature-Agent must be a direct HTTPS directory URL")
    request = HttpRequest(
        method=method,
        url=url,
        headers=headers,
        body=body if body or "content-digest" in headers else None,
    )
    _check_content_digest(request, param)
    message = _build_signature_base(request, param)
    with verification_budget(10):
        directory = _fetch_directory(agent)
    keys = directory.get("keys")
    if not isinstance(keys, list) or not 0 < len(keys) <= 32:
        _reject("Invalid JWKS key count")
    matches = []
    for raw in keys:
        if not isinstance(raw, dict):
            _reject("Invalid JWK")
        if raw.get("kty") not in ("RSA", "EC", "OKP"):
            continue
        thumbprint = JWK.from_dict(raw).thumbprint()
        if parsed.path == _DIRECTORY_PATH and raw.get("kid", thumbprint) != thumbprint:
            _reject("Well-known directory kid must be a JWK thumbprint")
        if thumbprint == param.key_id:
            matches.append(raw)
    if len(matches) != 1:
        _reject("WBA key thumbprint not uniquely present at Signature-Agent URL")
    _verify_key(matches[0], param.alg, signatures[param.label], message)
    if param.expires < time.time() - 5:
        _reject("WBA signature expired during verification")


class WebBotAuthMiddleware:
    """Verify opt-in WBA before parsing bodies; leave existing authorization untouched."""

    def __init__(self, app):
        self.app = app
        self._admission = anyio.CapacityLimiter(_MAX_IN_FLIGHT)
        self._verification_threads = anyio.CapacityLimiter(_MAX_IN_FLIGHT)
        self.public_origin = os.environ.get("PIONEER_WBA_PUBLIC_URL", "").rstrip("/")
        if self.public_origin:
            origin = urlsplit(self.public_origin)
            if (
                origin.scheme not in ("http", "https")
                or not origin.netloc
                or origin.path
                or origin.query
                or origin.fragment
                or origin.username is not None
                or origin.password is not None
            ):
                raise ValueError("PIONEER_WBA_PUBLIC_URL must be an HTTP(S) origin")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        if not (
            "signature-agent" in request.headers
            or "web-bot-auth" in request.headers.get("signature-input", "")
        ):
            return await self.app(scope, receive, send)
        try:
            self._admission.acquire_nowait()
        except anyio.WouldBlock:
            return await JSONResponse(
                {"detail": "WBA verification capacity exceeded"},
                503,
                headers={"Retry-After": "1"},
            )(scope, receive, send)
        try:
            # Downstream handlers can retain buffered bodies after verification completes.
            await self._verify_and_dispatch(scope, receive, send, request)
        finally:
            self._admission.release()

    async def _verify_and_dispatch(self, scope, receive, send, request):
        try:
            if sum(len(k) + len(v) for k, v in scope["headers"]) > _MAX_HEADERS:
                return await JSONResponse({"detail": "WBA headers too large"}, 431)(
                    scope, receive, send
                )
            headers = {}
            for key, value in scope["headers"]:
                name, text = key.decode("latin-1").lower(), value.decode("latin-1")
                if name in headers:
                    if name in ("authorization", "host", "content-type", "content-digest"):
                        _reject("Ambiguous WBA request headers")
                    headers[name] += ", " + text
                else:
                    headers[name] = text
            body = bytearray()
            with anyio.fail_after(10):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > _MAX_BODY:
                        return await JSONResponse({"detail": "WBA body too large"}, 413)(
                            scope, receive, send
                        )
                    body.extend(chunk)
            content = bytes(body)
            origin = self.public_origin or f"{request.url.scheme}://{request.url.netloc}"
            path = (
                scope["raw_path"].decode("ascii")
                if "raw_path" in scope
                else quote(scope["path"], safe="/")
            )
            query = scope.get("query_string", b"").decode("ascii")
            url = origin + path + (f"?{query}" if query else "")
            if self.public_origin:
                headers["host"] = urlsplit(origin).netloc
            await anyio.to_thread.run_sync(
                verify_wba,
                request.method,
                url,
                headers,
                content,
                limiter=self._verification_threads,
            )
        except ImportError:
            return await JSONResponse({"detail": "WBA verification unavailable"}, 503)(
                scope, receive, send
            )
        except Exception:
            # Never expose discovery URLs, credentials, or cryptographic exception details.
            return await JSONResponse({"detail": "Invalid Web Bot Auth signature"}, 401)(
                scope, receive, send
            )

        delivered = False

        async def replay():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": content, "more_body": False}

        await self.app(scope, replay, send)
