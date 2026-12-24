"""Persistent DNSid identity provisioning and OAuth token exchange."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
from pathlib import Path


def _save(path: Path, state: dict) -> None:
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(state, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_issued_identity(directory: Path, server: str) -> str:
    state = json.loads((directory / "identity.json").read_text())
    if state["server"] != server:
        raise ValueError("DNSID_SERVER changed; retain the old identity and use a new work_dir")
    if state["phase"] != "issued":
        raise RuntimeError(
            "DNSid issuance is incomplete; retain identity state and reconcile with the registry"
        )
    return state["domain"]


def provision_identity(directory: Path, server: str, api_key: str) -> str:
    from dnsid import AgentRegistrationInput, LocalKeyProvider, RegistryClient

    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (directory / "enrollment.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = directory / "identity.json"
        state = json.loads(path.read_text()) if path.exists() else None
        if state and state["server"] != server:
            raise ValueError("DNSID_SERVER changed; retain the old identity and use a new work_dir")
        provider = LocalKeyProvider.load(directory / "keys.json", create_if_missing=state is None)
        with RegistryClient(server, api_key=api_key) as registry:
            if state is None:
                # Persist intent first: an uncertain creation must not silently create another identity.
                state = {"server": server, "phase": "registering"}
                _save(path, state)
                agent = registry.register_agent(
                    AgentRegistrationInput(
                        public_key_jwk=provider.signing_key(),
                        managed=True,
                        environment="sandbox",
                        name="Pioneer Square worker",
                    ),
                    idempotency_key="pioneer-" + provider.signing_key().kid,
                )
                state.update(domain=agent.domain, stream_id=agent.id, phase="registered")
                _save(path, state)
            elif state["phase"] in ("registering", "submitting"):
                raise RuntimeError(
                    f"Uncertain DNSid {state['phase']} outcome; retain {directory} and reconcile "
                    "with the registry before retrying"
                )
            agent = registry.get_registration(state["domain"])
            if agent is None or agent.id != state["stream_id"]:
                raise RuntimeError("DNSid registration was removed or replaced")
            if state["phase"] == "registered":
                _issue_identity(registry, agent, provider, path, state)
            status = registry.wait_for_status(agent.domain, timeout=180)
            if not status.published or status.registry_status not in ("READY", "ACTIVE"):
                raise RuntimeError("DNSid identity did not become active")
            return agent.domain


def _issue_identity(registry, agent, provider, path: Path, state: dict) -> None:
    import httpx
    from dnsid import JWK, TransportConfig
    from dnsid.c2sp_tlog import (
        C2spSignerRole,
        C2spVerificationContext,
        entry_bytes,
        parse_c2sp_tlog_lr,
        parse_prepared_issuance,
        sign_prepared_event,
    )
    from dnsid.safe_transport import make_ssrf_safe_transport

    publication = agent.publication_config
    if publication is None or agent.publication_authority != "registry":
        raise ValueError("DNSid registration must provide registry-managed publication")
    if not agent.id or parse_c2sp_tlog_lr(publication.log_ref).stream_id != agent.id:
        raise ValueError("DNSid publication does not match the registration stream")
    # The entity key comes from the selected registry, never from an enrollment caller.
    with httpx.Client(
        transport=make_ssrf_safe_transport(TransportConfig()),
        timeout=15,
        trust_env=False,
        follow_redirects=False,
    ) as http:
        with http.stream("GET", publication.ek_url) as response:
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > 1024 * 1024:
                    raise ValueError("DNSid entity JWKS exceeds size limit")
    keys = json.loads(body)["keys"]
    if len(keys) != 1:
        raise ValueError("DNSid entity JWKS must contain exactly one key")
    context = C2spVerificationContext(
        fqdn=agent.domain,
        gi=publication.governance_id,
        entity_key=JWK.from_dict(keys[0]),
        operational_key=provider.signing_key(),
    )
    issuance_key = "pioneer-issuance-" + provider.signing_key().kid
    raw = registry.prepare_issuance(agent.domain, idempotency_key=issuance_key)
    prepared = parse_prepared_issuance(raw.entry_bytes, context)
    if prepared.reference.lr != publication.log_ref:
        raise ValueError("DNSid issuance names a different identity stream")
    prepared = sign_prepared_event(
        prepared,
        C2spSignerRole.OPERATIONAL_COUNTERSIGNATURE,
        provider,
        context,
    )
    entry = entry_bytes(prepared, context)
    state.update(phase="submitting", issuance=entry.decode())
    _save(path, state)
    deadline = time.monotonic() + 180
    while True:
        result = registry.submit_prepared_event(agent.domain, entry, idempotency_key=issuance_key)
        if result.accepted:
            break
        if result.state != "submitting" or time.monotonic() >= deadline:
            raise RuntimeError(
                "DNSid issuance did not complete; retain identity state for recovery"
            )
        time.sleep(2)
    state["phase"] = "issued"
    _save(path, state)


def mint_enrollment_token(directory: Path, domain: str, config: dict):
    from dnsid import (
        IdentityManager,
        LocalKeyProvider,
        OIDCConfig,
        OIDCProfile,
        OIDCTokenExchangeOptions,
    )

    with IdentityManager.for_verification() as resolver:
        profile = OIDCProfile(
            resolver=resolver,
            key_provider=LocalKeyProvider.load(directory / "keys.json"),
            domain=domain,
            config=OIDCConfig(timeout=15),
        )
        return profile.mint_oidc_token(
            OIDCTokenExchangeOptions(
                issuer=config["issuer"],
                audience=config["audience"],
            )
        )
