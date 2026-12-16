"""DNSid authentication for pending enrollment, never direct guild access."""

from __future__ import annotations

import asyncio
import os

from fastapi import HTTPException


def enrollment_config(guild_id: str) -> dict[str, str]:
    if os.environ.get("PIONEER_DNSID_ENROLLMENT_ENABLED", "").lower() not in ("1", "true", "yes"):
        raise HTTPException(status_code=404, detail="DNSid enrollment is disabled")
    return {
        "issuer": os.environ.get("PIONEER_DNSID_ISSUER", "https://oidc-sandbox.dnsid.ai"),
        "audience": os.environ.get("PIONEER_DNSID_AUDIENCE", "pioneer-square")
        + ":worker-enrollment:"
        + guild_id,
    }


async def verify_enrollment_token(guild_id: str, token: str | None) -> tuple[str, str]:
    config = enrollment_config(guild_id)
    if not token or len(token) > 16384:
        raise HTTPException(status_code=401, detail="DNSid OAuth token required")
    try:
        return await asyncio.to_thread(_verify_token, token, config)
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="DNSid SDK is not installed") from exc
    except Exception as exc:
        # SDK errors can include remote response bodies; never return them to callers.
        raise HTTPException(status_code=401, detail="Invalid DNSid OAuth token") from exc


def _verify_token(token: str, config: dict[str, str]) -> tuple[str, str]:
    from dnsid import IdentityManager, OIDCConfig, OIDCProfile, VerifyOIDCTokenOptions

    with IdentityManager.for_verification() as resolver:
        profile = OIDCProfile(
            resolver=resolver,
            key_provider=None,
            domain="",
            config=OIDCConfig(allowed_issuers=[config["issuer"]], timeout=10),
        )
        verified = profile.verify_oidc_token(
            token,
            VerifyOIDCTokenOptions(issuer=config["issuer"], audience=config["audience"]),
        )
        return verified.issuer, verified.subject
