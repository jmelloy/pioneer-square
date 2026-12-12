"""Optional, issuer-pinned Ed25519 JWT authentication for trusted automation.

A2A_RECEIVER_ENABLED enables this fallback, not the separate DNSid A2A path.
OIDC_ISSUER must be an HTTPS URL; OIDC_AUDIENCE defaults to ``pioneer-square``
but must not be empty. OIDC_GUILD_GRANTS is a JSON list of objects containing
``issuer``, ``subject``, and ``guilds`` (exact guild slugs). It defaults to [].
A grant confers broad worker/member privileges, including guild secret access.

Only the configured issuer's fixed ``/.well-known/jwks.json`` endpoint is used.
This is not full OIDC discovery support; redirects are rejected.
"""

from __future__ import annotations

import base64
import json
import math
import os
import time
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

_MAX_JWKS_BYTES = 1024 * 1024


def is_a2a_receiver_enabled() -> bool:
    """Return True when the optional OIDC fallback is enabled."""
    return os.environ.get("A2A_RECEIVER_ENABLED", "").lower() in ("1", "true", "yes")


def _validate_issuer(issuer: str | None) -> None:
    if not isinstance(issuer, str) or not issuer or any(c.isspace() for c in issuer):
        raise ValueError("OIDC_ISSUER must be a nonempty HTTPS URL")
    try:
        url = urlsplit(issuer)
        port = url.port
    except ValueError as exc:
        raise ValueError("Invalid OIDC_ISSUER URL") from exc
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or "?" in issuer
        or "#" in issuer
        or "\\" in issuer
        or any(ord(c) < 32 or ord(c) == 127 for c in issuer)
        or port == 0
    ):
        raise ValueError("OIDC_ISSUER must be HTTPS with a hostname and no userinfo/query/fragment")


@dataclass
class OIDCConfig:
    """Operator-controlled trust configuration, validated at every auth boundary."""

    issuer: str | None
    audience: str
    guild_grants: list[dict] = field(default_factory=list)

    @classmethod
    def from_env(cls) -> OIDCConfig:
        try:
            grants = json.loads(os.environ.get("OIDC_GUILD_GRANTS", "[]"))
        except (ValueError, RecursionError) as exc:
            raise ValueError("OIDC_GUILD_GRANTS must be a JSON list") from exc
        config = cls(
            issuer=os.environ.get("OIDC_ISSUER") or None,
            audience=os.environ.get("OIDC_AUDIENCE", "pioneer-square"),
            guild_grants=grants,
        )
        if is_a2a_receiver_enabled():
            config.validate()
        return config

    def validate(self) -> None:
        _validate_issuer(self.issuer)
        if not isinstance(self.audience, str) or not self.audience.strip():
            raise ValueError("OIDC_AUDIENCE must be nonempty")
        if not isinstance(self.guild_grants, list):
            raise ValueError("OIDC_GUILD_GRANTS must be a JSON list")
        for grant in self.guild_grants:
            if not isinstance(grant, dict) or set(grant) != {"issuer", "subject", "guilds"}:
                raise ValueError("Each OIDC grant requires issuer, subject, and guilds")
            _validate_issuer(grant["issuer"])
            if not isinstance(grant["subject"], str) or not grant["subject"].strip():
                raise ValueError("OIDC grant subject must be a nonempty string")
            guilds = grant["guilds"]
            if not isinstance(guilds, list) or not all(
                isinstance(g, str) and g.strip() and "*" not in g for g in guilds
            ):
                raise ValueError("OIDC grant guilds must be a list of exact nonempty slugs")

    def permits_guild(self, issuer: str, subject: str, guild: str) -> bool:
        self.validate()
        return any(
            grant["issuer"] == issuer and grant["subject"] == subject and guild in grant["guilds"]
            for grant in self.guild_grants
        )


def _b64url_decode(s: str) -> bytes:
    return base64.b64decode(s + "=" * (-len(s) % 4), altchars=b"-_", validate=True)


def _decode_jwt_parts(token: str) -> tuple[dict, dict, bytes, bytes]:
    """Decode unverified JWT parts; callers must verify before granting access."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Not a valid JWT (expected 3 dot-separated parts)")
    try:
        header = json.loads(_b64url_decode(parts[0]))
        payload = json.loads(_b64url_decode(parts[1]))
        signature = _b64url_decode(parts[2])
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError("Could not decode JWT") from exc
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise ValueError("JWT header and payload must be JSON objects")
    return header, payload, f"{parts[0]}.{parts[1]}".encode(), signature


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_jwks(jwks_url: str) -> list[dict]:
    """Fetch a bounded JWKS with TLS verification, a timeout, and no redirects."""
    req = urllib.request.Request(jwks_url, headers={"Accept": "application/json"})
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(req, timeout=10) as resp:
        raw = resp.read(_MAX_JWKS_BYTES + 1)
    if len(raw) > _MAX_JWKS_BYTES:
        raise ValueError("JWKS exceeds size limit")
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
        raise ValueError("JWKS must contain a keys list")
    if not all(isinstance(key, dict) for key in data["keys"]):
        raise ValueError("JWKS keys must be objects")
    return data["keys"]


def _find_jwk(keys: list[dict], kid: str | None) -> dict | None:
    matches = [key for key in keys if kid is None or key.get("kid") == kid]
    # Without a kid, only a single unambiguous key is safe to select.
    return matches[0] if len(matches) == 1 else None


def _verify_ed25519(jwk: dict, signing_input: bytes, signature: bytes) -> None:
    if (
        jwk.get("kty") != "OKP"
        or jwk.get("crv") != "Ed25519"
        or ("alg" in jwk and jwk["alg"] not in ("EdDSA", "Ed25519"))
        or ("use" in jwk and jwk["use"] != "sig")
        or (
            "key_ops" in jwk
            and (not isinstance(jwk["key_ops"], list) or "verify" not in jwk["key_ops"])
        )
    ):
        raise ValueError("Invalid Ed25519 signing key metadata")
    try:
        pub = Ed25519PublicKey.from_public_bytes(_b64url_decode(jwk["x"]))
        pub.verify(signature, signing_input)
    except InvalidSignature as exc:
        raise ValueError("Token signature is invalid") from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Invalid JWK public key") from exc


def _numeric_date(value: object) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def validate_oidc_token(token: str, config: OIDCConfig) -> dict:
    """Validate required claims and signature using only configured key authority."""
    config.validate()
    header, payload, signing_input, signature = _decode_jwt_parts(token)
    if header.get("alg") not in ("EdDSA", "Ed25519"):
        raise ValueError("Unsupported signing algorithm")
    if "kid" in header and (not isinstance(header["kid"], str) or not header["kid"]):
        raise ValueError("Invalid JWT kid")
    for claim in ("iss", "sub"):
        if not isinstance(payload.get(claim), str) or not payload[claim].strip():
            raise ValueError(f"OIDC token requires a nonempty '{claim}' claim")
    if payload["iss"] != config.issuer:
        raise ValueError("Unexpected issuer")
    exp = payload.get("exp")
    if not _numeric_date(exp):
        raise ValueError("OIDC token requires a finite numeric exp claim")
    now = time.time()
    if now >= exp:
        raise ValueError("OIDC token has expired")
    if "nbf" in payload and (not _numeric_date(payload["nbf"]) or now < payload["nbf"]):
        raise ValueError("Invalid or future nbf claim")
    aud = payload.get("aud")
    if isinstance(aud, str):
        aud = [aud]
    if (
        not isinstance(aud, list)
        or not aud
        or not all(isinstance(a, str) and a for a in aud)
        or config.audience not in aud
    ):
        raise ValueError("Audience must contain the configured OIDC_AUDIENCE")

    # Never derive network authority from unverified token claims or headers.
    jwks_url = f"{config.issuer.rstrip('/')}/.well-known/jwks.json"
    try:
        keys = _fetch_jwks(jwks_url)
    except Exception as exc:
        raise ValueError("Could not fetch JWKS from trusted issuer") from exc
    jwk = _find_jwk(keys, header.get("kid"))
    if jwk is None:
        raise ValueError("No suitable key found in JWKS")
    _verify_ed25519(jwk, signing_input, signature)
    return payload
