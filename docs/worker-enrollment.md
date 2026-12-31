# Optional DNSid agent creation and worker enrollment

This change adds opt-in DNSid identity creation, owner-reviewed DNSid enrollment,
and in-memory worker credentials. Legacy `POST /guilds/{guild}/workers`
registration is unchanged, including its existing anonymous access and user-hint
attribution. Requiring authentication on that legacy route is a separate,
dependent change. This additive change does not close the legacy credential-access
exposure in #1610; do not treat optional DNSid enrollment as enforcement.

## Existing workers

Backend-spawned workers still receive `PIONEER_WORKER_ID` and
`PIONEER_AUTH_TOKEN` and skip enrollment. No DNSid identity is created for them.

Manually started workers can still use legacy registration without a login
token, as on main. Configured bootstrap tokens are forwarded when present for
compatibility with the dependent authentication change, but are not required or
validated by this legacy route yet. DNSid enrollment uses a separate verified,
owner-approved path and never takes attribution from an untrusted user hint.

## Persistent worker identity

The backend's `w-…` worker ID is persistent; the runtime `a-…` agent-slot IDs are not.
Configure an existing worker at the top level of `pioneer-worker.toml`:

```toml
dnsid_domain = "your-agent.example"
# Optional assertion: reject a mapping to a different Pioneer worker.
# worker_id = "w-yourworker"
# Optional when the original DNSid identity can recover the token.
# auth_token = "env:PIONEER_AUTH_TOKEN"
```

These fields also read `PIONEER_WORKER_ID`, `PIONEER_DNSID_DOMAIN` and
`PIONEER_AUTH_TOKEN`. Precedence is explicit overrides, then TOML, then environment.
A configured ID/token pair without a DNSid pin retains the existing startup path,
including backend-spawned workers. The worker ID and DNSid domain are identifiers,
not authorization by themselves.

`dnsid_domain` explicitly selects the identity used for the signed OAuth proof.
Its private signing keys must be available at `{work_dir}/.dnsid/keys.json`; the
configured-domain path does not read `identity.json` to choose a domain and does
not register another managed identity. The OAuth issuer validates the key's proof;
Pioneer checks that the verified token subject matches the requested domain and
that its approved enrollment maps to the requested worker ID. The name in TOML
cannot bind an unrelated worker or key to itself. With only `dnsid_domain` set,
the backend finds that identity's enrollment and returns its existing `w-…` ID;
the domain is not sent in the `worker_id` field. A new identity still needs owner
approval before its first worker can be created.

`WorkerEnrollment` is the backend approval table: `(guild, issuer, subject)`
uniquely identifies an enrollment, where `subject` is the verified DNSid domain.
After owner approval and the first claim, its `worker_id` points to the persistent
worker. `.dnsid/identity.json` is only local automatic-provisioning/recovery state,
not the authority for this mapping. First-time automatic signup can discover its
domain there; you can pin that domain in TOML afterward.

After successful registration or DNSid approval, the worker holds its ID, bearer
token and display name only in process memory. A new process loads credentials
from explicit configuration or requests them from the backend. DNSid workers
prove their identity on each process start; the same approved identity recovers
the same worker without repeating owner approval. Within a process, the verified
mapping is reused only while backend, guild, worker ID, token and domain match.
The TOML file is never rewritten.

**Upgrade from persisted registration:** `pioneer-worker.state.json` is no longer
read or written, even if it exists or is corrupt. Before restarting an older
worker, ensure its original DNSid identity is available or configure its full
worker ID/token pair through a secret reference. Remove the obsolete sidecar
securely after migrating; it contains a bearer token. No compatibility writes or
automatic credential migration are performed. Legacy registration without either
identity source creates a new worker on each process start.

An optional bootstrap token is forwarded for legacy registration; this change
does not require one. Bootstrap `DNSID_API_KEY` and ambient `PIONEER_AUTH_TOKEN`
are consumed before tasks start. Shared/per-tool environment overrides cannot
forward them; subprocesses receive only the registered worker's Pioneer token
for worker operations and publication.

The configured `dnsid_domain` and its original `.dnsid/keys.json` prove the same
approved worker on restart, even without `identity.json`. Without a configured
domain, the existing issued provisioning record selects the original identity.
`DNSID_API_KEY` is not required for this recovery. A configured `worker_id` is
sent as an assertion and must match the already approved and claimed enrollment;
a different identity cannot claim it, and an unknown or unclaimed ID does not
create another pending request. Without the original DNSid identity, supply the
worker ID/token pair; a bare worker ID cannot recover credentials.

This change does not add token rotation or automatic fallback after token
revocation. Explicit-token startup without a DNSid pin does not recheck DNSid
identity status; revoking a DNSid identity does not invalidate an already issued
worker bearer. Invalidate that credential separately.

## Optional DNSid self-service path

Install the published Python SDK on **both** the backend and worker:

```bash
uv pip install -e 'cli[dnsid]'
```

The extra requires `dnsid>=0.39.1,<0.40` (the `dnsid-py` library's distribution name
is `dnsid`). Stock Docker images do not install this extra; install it in your
backend and worker images before enabling the feature.

The older `DNSID_CONFIG_DIR`-based A2A identity loader still uses removed SDK
configuration APIs. Do not combine that loader with this SDK extra until it is
migrated; this change does not update that separate integration.

Apply migrations (`alembic upgrade head` from `backend/`) before starting the
backend. The enrollment migration is `20261224_000003`, following main's worker-avatar
migration. It replaces the old PR-only revision that collided with main's
log-pagination migration; any preview database that applied the old revision
needs reconciliation before upgrade. Enable pending enrollment on the backend:

```bash
export PIONEER_DNSID_ENROLLMENT_ENABLED=true
# Defaults; set the issuer to your DNSid deployment's exact issuer if different.
export PIONEER_DNSID_ISSUER=https://oidc-sandbox.dnsid.ai
export PIONEER_DNSID_AUDIENCE=pioneer-square
```

Use a deployment-specific `PIONEER_DNSID_AUDIENCE` when operating multiple Pioneer
Square instances. The backend appends `:worker-enrollment:{guild}` to bind tokens
to the enrollment purpose and guild. This authentication path is independent of
`A2A_RECEIVER_ENABLED` and does not add broad OIDC guild grants.

For first managed-identity signup, add these top-level keys to the worker's TOML:

```toml
dnsid_server = "https://app.dnsid.ai" # default; optional
dnsid_api_key = "env:DNSID_API_KEY"
```

Then supply the organization key through the environment and start the worker:

```bash
export DNSID_API_KEY='<organization API key>'
pioneer worker --config worker/pioneer-worker.toml
```

Precedence is explicit overrides, top-level TOML, legacy TOML `[env]` settings,
then `DNSID_SERVER` / `DNSID_API_KEY`. The key accepts a literal string or an
`env:VAR` reference; prefer a reference and never commit a literal secret. A
missing or empty explicit key reference means no registry key, rather than
silently falling back to another account's ambient key. Explicit-token startup and
existing-domain proof do not need a registry API key. The configured key is
consumed before tasks start, including its referenced environment source, and is
never persisted by the worker.

For first enrollment, do not set `PIONEER_AUTH_TOKEN` or a preassigned worker ID.
After approval, you may pin the returned `worker_id` in TOML or
`PIONEER_WORKER_ID`; verified DNSid enrollment will reuse it.
Only the worker receives the DNSid API key. It registers a managed sandbox DNSid identity,
countersigns issuance with its local key, waits for publication, and exchanges a
signed assertion for an OAuth access token using the pinned issuer's discovery
and token endpoint (the sandbox issuer by default, not the bare app server's
Live token endpoint). It sends that OAuth token, **not** the
API key, to Pioneer Square. The backend uses the SDK to verify the issuer,
signature, audience, expiration, and DNSid subject before recording a pending
request. Token-supplied issuer/JWKS URLs do not select the backend's trust authority.

An enrollment token is not accepted as a worker credential. Pending requests have
no Worker row, worker token, agent slots, or task access. The worker waits and
refreshes its OAuth token as needed; it does not start task processing first.

### Owner review

Use a guild owner's Pioneer login token for these calls:

```bash
# Inspect identities and the requested repos/org/hostname before approving.
curl -H "Authorization: Bearer $OWNER_LOGIN_TOKEN" \
  "$PIONEER_URL/guilds/$GUILD/worker-enrollments"

# Replace en-... with the enrollment ID from the list or worker log.
curl -X POST -H "Authorization: Bearer $OWNER_LOGIN_TOKEN" \
  -H 'Content-Type: application/json' -d '{"approve":true}' \
  "$PIONEER_URL/guilds/$GUILD/worker-enrollments/en-.../decision"
```

Send `{"approve":false}` to reject a pending request. Decisions are final; this
endpoint is not worker revocation. Owner review is API-only; no approval UI is
included. Approval trusts the worker with the same guild credentials and tasks as
other workers. A verified identity does not mean its code is safe.

After approval, the same verified issuer/subject can claim one worker and its
credentials. Concurrent polls and verified recovery return that same worker rather than
creating duplicates, including on process restarts. Claims retain the originally reviewed repos/org/hostname,
not replacement values sent after approval. A different identity or guild needs
its own approval. Worker attribution records the approving owner.

### Identity state and recovery

The worker stores private keys and registration/issuance recovery state under
`{work_dir}/.dnsid/`. Keep this directory private, persistent, and backed up. Each
independent worker needs its own `work_dir`. Do not delete this state to retry a
failed registration: that can create and bill another identity. Changing
`DNSID_SERVER` requires a separate work directory.

If creation or issuance has an uncertain outcome, startup stops with a recovery
message and retains the state and exact submitted bytes. Reconcile the saved
registration/issuance with the selected registry before retrying; this change does
not implement automatic uncertain-outcome recovery or identity retirement.

Backend-controlled ephemeral DNSid identities are deferred. No production DNSid
registration or live token exchange is required by the automated tests.
