# Worker enrollment

Worker enrollment issues credentials that can read guild secrets. Knowing a guild
slug is not authorization. Anonymous `POST /guilds/{guild}/workers` now returns 401.

## Existing workers

Backend-spawned workers still receive `PIONEER_WORKER_ID` and
`PIONEER_AUTH_TOKEN` and skip enrollment. No DNSid identity is created for them.

For a manually configured worker, supply a guild member's Pioneer Square login
token as `PIONEER_AUTH_TOKEN`, without a worker ID, to authorize registration.
This is the Pioneer login token, not a GitHub personal access token. Registration
attributes the worker to the authenticated member; the request's `user` field
cannot impersonate another user. Existing worker tokens cannot enroll more workers.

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
backend. Enable pending enrollment on the backend:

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

Start a self-service worker with its normal backend/guild configuration and:

```bash
export DNSID_API_KEY='<organization API key>'
export DNSID_SERVER=https://app.dnsid.ai  # default; optional
pioneer worker --config worker/pioneer-worker.toml
```

Do not also set `PIONEER_AUTH_TOKEN` or a preassigned worker ID for this path.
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
credentials. Concurrent polls and restarts return that same worker rather than
creating duplicates. Claims retain the originally reviewed repos/org/hostname,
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
