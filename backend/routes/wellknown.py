"""Serves /.well-known/jwks.json and /.well-known/agent.json for guild
subdomains, and manages guild keys.

Each guild gets one Ed25519 key pair, generated lazily on first request.
The public key is returned as a JWK (OKP / Ed25519) with a kid equal to its
RFC 7638 thumbprint so external consumers can verify guild-issued tokens.

Custom keys can be uploaded via PUT /guilds/{guild_id}/jwks — when set they
replace the auto-generated key in the .well-known response. A private key JWK
can also be stored (never served) for backend signing.

The agent.json endpoint implements the A2A (Agent-to-Agent) protocol AgentCard
(https://google.github.io/A2A/specification/#agent-card), describing the guild's
foreman agent and its worker skills.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import UTC, datetime

from auth_deps import get_guild_pk, require_member
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from database import get_db_dep
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from models import Guild, GuildKey, Worker
from pydantic import BaseModel, ConfigDict
from pydantic import Field as PydanticField
from pydantic.alias_generators import to_camel
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

router = APIRouter()


def _extract_guild_from_host(host: str) -> str | None:
    hostname = host.split(":")[0]
    from foreman.dnsid_identity import get_dnsid_runtime

    runtime = get_dnsid_runtime()
    if runtime is not None and hostname.rstrip(".").lower() == runtime.domain:
        return runtime.guild_slug
    for base in ("pioneer-square.melloy.life", "localhost"):
        suffix = f".{base}"
        if hostname.endswith(suffix):
            return hostname[: -len(suffix)]
    return None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _public_key_to_jwk(guild_key: GuildKey) -> dict:
    pub = serialization.load_pem_public_key(guild_key.public_key_pem.encode())
    raw = pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    x = _b64url(raw)
    # RFC 7638: SHA-256 of canonical JSON of required members in lex order.
    canonical = json.dumps(
        {"crv": "Ed25519", "kty": "OKP", "x": x}, separators=(",", ":"), sort_keys=True
    )
    kid = _b64url(hashlib.sha256(canonical.encode()).digest())
    return {"kty": "OKP", "crv": "Ed25519", "x": x, "kid": kid, "use": "sig"}


def _generate_ed25519_pems() -> tuple[str, str]:
    """Return (public_pem, private_pem) for a fresh Ed25519 key pair."""
    priv = Ed25519PrivateKey.generate()
    pub_pem = (
        priv.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return pub_pem, priv_pem


async def _get_or_create_guild_key(db: AsyncSession, guild_id: str) -> GuildKey | None:
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        return None

    row = (await db.exec(select(GuildKey).where(col(GuildKey.guild_id) == guild_pk))).one_or_none()

    if row:
        # Migrate any existing P-256 key to Ed25519.
        pub = serialization.load_pem_public_key(row.public_key_pem.encode())
        if not isinstance(pub, Ed25519PublicKey):
            row.public_key_pem, row.private_key_pem = _generate_ed25519_pems()
            await db.commit()
            await db.refresh(row)
        return row

    pub_pem, priv_pem = _generate_ed25519_pems()
    row = GuildKey(
        guild_id=guild_pk,
        key_id=secrets.token_urlsafe(16),
        public_key_pem=pub_pem,
        private_key_pem=priv_pem,
        created_at=datetime.now(UTC),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


# ---------------------------------------------------------------------------
# Public .well-known endpoint
# ---------------------------------------------------------------------------


@router.get("/.well-known/jwks.json")
async def jwks(
    request: Request,
    db: AsyncSession = Depends(get_db_dep),
) -> JSONResponse:
    from foreman.dnsid_identity import get_dnsid_runtime

    runtime = get_dnsid_runtime()
    hostname = request.headers.get("host", "").split(":")[0].rstrip(".").lower()
    if runtime is not None and hostname == runtime.domain:
        key_set = runtime.manager.get_key_set()
        return JSONResponse({"keys": [key._raw for key in key_set.keys]})

    guild_id = _extract_guild_from_host(request.headers.get("host", ""))
    if not guild_id:
        return JSONResponse({"keys": []})

    guild_key = await _get_or_create_guild_key(db, guild_id)
    if not guild_key:
        return JSONResponse({"keys": []})

    if guild_key.custom_jwks:
        return JSONResponse(json.loads(guild_key.custom_jwks))

    return JSONResponse({"keys": [_public_key_to_jwk(guild_key)]})


# ---------------------------------------------------------------------------
# Guild key management
# ---------------------------------------------------------------------------


class JWKSConfig(BaseModel):
    public_jwks: dict  # {"keys": [...]}
    private_key_jwk: dict | None = None  # stored for signing, never served


class JWKSConfigOut(BaseModel):
    custom_jwks: dict | None
    has_private_key: bool


class JWKSUpdateOut(BaseModel):
    ok: bool


@router.get("/guilds/{guild_id}/jwks", response_model=JWKSConfigOut)
async def get_jwks_config(
    guild_id: str,
    _: str = Depends(require_member("owner", "member")),
    db: AsyncSession = Depends(get_db_dep),
) -> JSONResponse:
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    row = (await db.exec(select(GuildKey).where(col(GuildKey.guild_id) == guild_pk))).one_or_none()

    if not row or not row.custom_jwks:
        return JSONResponse({"custom_jwks": None, "has_private_key": False})

    return JSONResponse(
        {
            "custom_jwks": json.loads(row.custom_jwks),
            "has_private_key": bool(row.private_key_jwk),
        }
    )


# ---------------------------------------------------------------------------
# A2A AgentCard — /.well-known/agent.json
# ---------------------------------------------------------------------------


class _CamelModel(BaseModel):
    """Base model that serialises to camelCase JSON per the A2A spec."""

    model_config = ConfigDict(populate_by_name=True, alias_generator=to_camel)


class AgentCapabilities(_CamelModel):
    streaming: bool = False
    push_notifications: bool = False
    state_transition_history: bool = False
    extensions: list[dict] = PydanticField(default_factory=list)


class AgentSkill(_CamelModel):
    id: str
    name: str
    description: str
    tags: list[str]
    examples: list[str] = []
    input_modes: list[str] = []
    output_modes: list[str] = []


class AgentProvider(_CamelModel):
    organization: str
    url: str | None = None


class AgentCard(_CamelModel):
    name: str
    description: str
    url: str
    version: str
    capabilities: AgentCapabilities
    default_input_modes: list[str]
    default_output_modes: list[str]
    skills: list[AgentSkill]
    provider: AgentProvider | None = None
    documentation_url: str | None = None
    # Security schemes advertised when the A2A receiver + OIDC are enabled.
    # Excluded from serialisation when None (exclude_none=True in model_dump).
    security_schemes: dict | None = None
    security: list[dict] | None = None
    supported_interfaces: list[dict] | None = None
    security_requirements: list[dict] | None = None


def _oidc_security_schemes() -> tuple[dict | None, list[dict] | None]:
    """Return (securitySchemes, security) when OIDC is enabled, else (None, None)."""
    # Imported lazily to avoid triggering foreman/__init__ circular imports.
    from foreman.oidc import OIDCConfig, is_a2a_receiver_enabled

    if not is_a2a_receiver_enabled():
        return None, None
    try:
        config = OIDCConfig.from_env()
        config.validate()
    except ValueError:
        return None, None
    issuer = config.issuer
    return (
        {
            "oidc": {
                "type": "openIdConnect",
                "openIdConnectUrl": f"{issuer.rstrip('/')}/.well-known/openid-configuration",
            }
        },
        [{"oidc": []}],
    )


def _build_agent_card(
    guild: Guild | None,
    workers: list[Worker],
    base_url: str,
) -> AgentCard:
    guild_name = (guild.name if guild and guild.name else "Pioneer Square") or "Pioneer Square"
    guild_description = (
        guild.description
        if guild and guild.description
        else (
            "A real-time multi-agent workspace where a Foreman AI coordinates "
            "worker agents that autonomously clone repos, run Claude on tasks, "
            "and open GitHub PRs."
        )
    )
    guild_url = (guild.url if guild and guild.url else base_url) or base_url
    guild_version = (guild.version if guild and guild.version else "1.0.0") or "1.0.0"

    # External callers invoke narrow guild capabilities. Workers remain an
    # internal implementation detail under Foreman assignment authority.
    foreman_skill = AgentSkill(
        id="foreman",
        name="Foreman",
        description=(
            "Orchestrates coding tasks: breaks down requests, assigns them to "
            "worker agents, reviews results, and requests follow-ups as needed."
        ),
        tags=["orchestration", "planning", "review"],
        examples=[
            "Add a dark-mode toggle to the settings page",
            "Fix the bug in the authentication flow",
            "Refactor the database layer to use async queries",
        ],
    )
    pr_review_skill = AgentSkill(
        id="pr-review",
        name="Pull request architecture review",
        description=(
            "Review whether a GitHub pull request is necessary, fits its issue/epic, "
            "and avoids duplicate or over-complicated code."
        ),
        tags=["github", "pull-request", "architecture-review"],
        examples=["Review https://github.com/org/repo/pull/42 for unnecessary complexity"],
        input_modes=["text/plain", "application/vnd.pioneer.github-pr+json"],
        output_modes=["text/markdown", "application/vnd.pioneer.review-report+json"],
    )
    skills = [foreman_skill, pr_review_skill]

    from foreman.dnsid_identity import (
        A2A_VERSION,
        DNSID_A2A_EXTENSION_URI,
        DNSID_A2A_SIGNATURE_TAG,
        REQUIRED_SIGNATURE_COMPONENTS,
        get_dnsid_runtime,
    )

    runtime = get_dnsid_runtime()
    extensions: list[dict] = []
    supported_interfaces = None
    if runtime is not None:
        guild_url = runtime.public_origin
        extensions = [
            {
                "uri": DNSID_A2A_EXTENSION_URI,
                "description": "DNSid-bound RFC 9421 HTTP Message Signatures.",
                "required": True,
                "params": {
                    "requiredSignatureTag": DNSID_A2A_SIGNATURE_TAG,
                    "requiredCoveredComponents": REQUIRED_SIGNATURE_COMPONENTS,
                    "keyidSyntax": "<caller-dnsid-subject>#<jwks-kid>",
                },
            }
        ]
        security_schemes = {
            "dnsidHttpSignatures": {
                "type": "apiKey",
                "in": "header",
                "name": "Signature",
                "description": "DNSid-bound RFC 9421 HTTP Message Signature",
            }
        }
        security = [{"dnsidHttpSignatures": []}]
        supported_interfaces = [
            {
                "url": guild_url,
                "protocolBinding": "JSONRPC",
                "protocolVersion": A2A_VERSION,
            }
        ]
    else:
        security_schemes, security = _oidc_security_schemes()

    return AgentCard(
        name=guild_name,
        description=guild_description,
        url=guild_url,
        version=guild_version,
        capabilities=AgentCapabilities(streaming=False, extensions=extensions),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=skills,
        provider=AgentProvider(
            organization="Pioneer Square",
            url="https://github.com/jmelloy/pioneer-square",
        ),
        documentation_url="https://github.com/jmelloy/pioneer-square#readme",
        security_schemes=security_schemes,
        security=security,
        supported_interfaces=supported_interfaces,
        security_requirements=security,
    )


@router.get(
    "/.well-known/agent.json",
    response_model=AgentCard,
    response_model_by_alias=True,
    response_model_exclude_none=True,
)
async def agent_card(
    request: Request,
    db: AsyncSession = Depends(get_db_dep),
) -> JSONResponse:
    guild_id = _extract_guild_from_host(request.headers.get("host", ""))

    guild: Guild | None = None
    workers: list[Worker] = []

    if guild_id:
        guild = (await db.exec(select(Guild).where(col(Guild.slug) == guild_id))).one_or_none()
        if guild:
            rows = await db.exec(select(Worker).where(col(Worker.guild_id) == guild.id))
            workers = list(rows.all())

    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("host", request.url.netloc)
    base_url = f"{scheme}://{host}"

    card = _build_agent_card(guild, workers, base_url)
    return JSONResponse(
        content=card.model_dump(by_alias=True, exclude_none=True),
        headers={"Content-Type": "application/json"},
    )


@router.get(
    "/.well-known/agent-card.json",
    response_model=AgentCard,
    response_model_by_alias=True,
    response_model_exclude_none=True,
)
async def standard_agent_card(
    request: Request,
    db: AsyncSession = Depends(get_db_dep),
) -> JSONResponse:
    """A2A 1.0 standard AgentCard route; the legacy route remains available."""
    return await agent_card(request, db)


@router.get("/.well-known/status.json")
async def dnsid_status(request: Request) -> JSONResponse:
    from foreman.dnsid_identity import get_dnsid_runtime

    runtime = get_dnsid_runtime()
    hostname = request.headers.get("host", "").split(":")[0].rstrip(".").lower()
    if runtime is None or hostname != runtime.domain:
        raise HTTPException(status_code=404, detail="DNSid identity not configured for this host")
    from dnsid import active_status_document

    return JSONResponse(active_status_document())


@router.get(
    "/guilds/{guild_id}/agent-card",
    response_model=AgentCard,
    response_model_by_alias=True,
    response_model_exclude_none=True,
)
async def guild_agent_card(
    guild_id: str,
    request: Request,
    _: str = Depends(require_member("owner", "member", "viewer")),
    db: AsyncSession = Depends(get_db_dep),
) -> JSONResponse:
    """Returns the AgentCard for a specific guild (authenticated)."""
    guild = (await db.exec(select(Guild).where(col(Guild.slug) == guild_id))).one_or_none()
    if not guild:
        raise HTTPException(404, detail="Guild not found")
    rows = await db.exec(select(Worker).where(col(Worker.guild_id) == guild.id))
    workers = list(rows.all())

    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("host", request.url.netloc)
    base_url = f"{scheme}://{host}"

    card = _build_agent_card(guild, workers, base_url)
    return JSONResponse(
        content=card.model_dump(by_alias=True, exclude_none=True),
        headers={"Content-Type": "application/json"},
    )


@router.put("/guilds/{guild_id}/jwks", response_model=JWKSUpdateOut)
async def set_jwks_config(
    guild_id: str,
    body: JWKSConfig,
    _: str = Depends(require_member("owner")),
    db: AsyncSession = Depends(get_db_dep),
) -> JSONResponse:
    if "keys" not in body.public_jwks or not isinstance(body.public_jwks["keys"], list):
        raise HTTPException(400, detail="public_jwks must have a 'keys' array")

    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(404, detail="Guild not found")

    row = (await db.exec(select(GuildKey).where(col(GuildKey.guild_id) == guild_pk))).one_or_none()

    if not row:
        pub_pem, priv_pem = _generate_ed25519_pems()
        row = GuildKey(
            guild_id=guild_pk,
            key_id=secrets.token_urlsafe(16),
            public_key_pem=pub_pem,
            private_key_pem=priv_pem,
            created_at=datetime.now(UTC),
        )
        db.add(row)

    row.custom_jwks = json.dumps(body.public_jwks)
    if body.private_key_jwk is not None:
        row.private_key_jwk = json.dumps(body.private_key_jwk)

    await db.commit()

    return JSONResponse({"ok": True})
