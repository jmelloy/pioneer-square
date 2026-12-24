# Optional DNSid agent creation and worker enrollment

This change adds opt-in DNSid identity creation, owner-reviewed DNSid enrollment,
and persistent worker credentials. Legacy `POST /guilds/{guild}/workers`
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
# Optional when saved state or the original DNSid identity can recover the token.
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

After successful registration or DNSid approval, the worker atomically saves its
worker ID, bearer token and display name in `pioneer-worker.state.json` next to the
config file, with mode `0600`. Preserve this private file across restarts. Without
an explicit token, startup reuses the saved pair without re-registering or asking
for approval again. It must match the backend URL, guild and any configured worker
ID and DNSid domain. The state records the domain only after successful verified
enrollment. An older state file without the configured domain, or an explicitly
changed token, requires a fresh signed proof before the pinned mapping is cached.
Owner approval is not repeated for the same approved identity. Corrupt or
mismatched state stops startup rather than silently creating a new
identity. Separate workers need separate config directories. The TOML file is not
rewritten; neither a member login token nor the DNSid API key is saved here.
Docker Compose persists `/config` in `worker-config` while mounting the TOML
read-only. Preserve that volume on container recreation (`down -v` removes it).

If an optional bootstrap token is configured for registration, use it only for
the initial request and unset it on later starts so the saved worker credentials
can be used. This change does not require a token for legacy registration. If a token without
an ID is still explicitly configured alongside existing state, startup refuses to
overwrite the saved identity; supply the worker's full ID/token pair for an
intentional override instead. Bootstrap `DNSID_API_KEY` and ambient
`PIONEER_AUTH_TOKEN` are consumed before tasks start. Shared/per-tool environment
overrides cannot forward them; subprocesses receive only the registered worker's
Pioneer token for worker operations and publication.

If the local worker state is lost, the configured `dnsid_domain` and its original
`.dnsid/keys.json` can prove that identity again and recover the same approved
worker, even without `identity.json`. Without a configured domain, the existing
issued provisioning state can still select the original identity for recovery.
`DNSID_API_KEY` is not required for this recovery. A configured
`worker_id` is sent as an assertion and must match the already approved and
claimed enrollment; a different identity cannot claim it, and an unknown or
unclaimed ID does not create another pending request. If neither saved worker
credentials nor the original DNSid identity is available, supply the worker token;
a bare worker ID cannot recover credentials.

This change does not add token rotation or automatic fallback after token
revocation. Do not delete state to work around an authentication failure. Saved
bearers have the same access as manually configured worker tokens. Cached-token
startup does not recheck DNSid identity status; revoking a DNSid identity does not
invalidate an already issued worker bearer. Invalidate that credential separately.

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
silently falling back to another account's ambient key. Cached startup and
existing-domain proof do not need a registry API key. The configured key is
consumed before tasks start, including its referenced environment source, and is
never stored in worker credential state.

For first enrollment, do not set `PIONEER_AUTH_TOKEN` or a preassigned worker ID.
After approval, you may pin the returned `worker_id` in TOML or
`PIONEER_WORKER_ID`; saved credentials or verified recovery will reuse it.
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
creating duplicates; normal restarts use the locally saved worker credentials. Claims retain the originally reviewed repos/org/hostname,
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
