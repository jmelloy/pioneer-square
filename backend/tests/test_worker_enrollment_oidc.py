"""Exercise SDK signature and claim validation, not a decoded JWT substitute."""

import base64
import json
import time
from unittest.mock import MagicMock

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from worker_enrollment import _verify_token


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


@pytest.fixture
def issuer(respx_mock, monkeypatch):
    pytest.importorskip("dnsid")
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": "issuer-key",
        "alg": "RS256",
        "use": "sig",
        "n": _b64(public.n.to_bytes(256, "big")),
        "e": _b64(public.e.to_bytes(3, "big")),
    }
    url = "https://issuer.example"
    respx_mock.get(url + "/.well-known/openid-configuration").mock(
        return_value=httpx.Response(
            200,
            json={"issuer": url, "jwks_uri": url + "/jwks", "token_endpoint": url + "/token"},
        )
    )
    respx_mock.get(url + "/jwks").mock(return_value=httpx.Response(200, json={"keys": [jwk]}))
    resolver = MagicMock()
    resolver.__enter__.return_value = resolver
    monkeypatch.setattr("dnsid.IdentityManager.for_verification", lambda: resolver)
    config = {"issuer": url, "audience": "pioneer-square:worker-enrollment:g-test"}

    def token(**changes):
        now = int(time.time())
        claims = {
            "iss": url,
            "sub": "agent.example",
            "aud": config["audience"],
            "iat": now,
            "exp": now + 300,
            **changes,
        }
        content = (
            _b64(json.dumps({"alg": "RS256", "kid": "issuer-key"}).encode())
            + "."
            + _b64(json.dumps(claims).encode())
        )
        signature = private.sign(content.encode(), padding.PKCS1v15(), hashes.SHA256())
        return content + "." + _b64(signature)

    return config, token, resolver


def test_sdk_verifies_signature_and_dnsid_subject(issuer):
    config, token, resolver = issuer
    assert _verify_token(token(), config) == (config["issuer"], "agent.example")
    resolver.verify_domain.assert_called_once_with("agent.example")


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": "https://attacker.example"},
        {"aud": "different-guild"},
        {"exp": 1},
        {"sub": ""},
    ],
)
def test_sdk_rejects_wrong_claims(issuer, changes):
    config, token, resolver = issuer
    with pytest.raises(Exception):
        _verify_token(token(**changes), config)
    resolver.verify_domain.assert_not_called()


def test_sdk_rejects_forged_signature(issuer):
    config, token, resolver = issuer
    parts = token().split(".")
    parts[2] = _b64(bytes(256))
    with pytest.raises(Exception):
        _verify_token(".".join(parts), config)
    resolver.verify_domain.assert_not_called()
