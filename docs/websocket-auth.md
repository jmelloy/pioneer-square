# WebSocket credentials and rollout

Deploy the backend and updated browser, worker and external proxy clients together.
There is no anonymous compatibility path. Use WSS outside local development.

## Credentials

- **Browser:** `/ws/{guild_slug}?token=<URL-encoded application login token>`.
  The token must resolve to a session and an active owner, member or viewer in
  that active guild. Viewers can subscribe and use WebRTC signaling, but cannot
  send chat or register workers. Browser joins do not register agents.
- **Worker:** `Authorization: Bearer <Worker.auth_token>`. The credential belongs
  to one worker in the requested guild. A worker may register multiple agent
  slots, but may only report its own agents and tasks.
- **External proxy:** `Authorization: Bearer <guild-scoped Foreman JWT>`. Configure
  `backend_auth_token` in `pioneer-foreman.toml`, or set
  `PIONEER_BACKEND_AUTH_TOKEN`. This is separate from model-provider credentials.
  Configure `PIONEER_FOREMAN_KEY` **only on the backend**. Without it, proxy
  admission is disabled. Do not give the proxy the signing secret.

A proxy JWT must have the JOSE header `{"alg":"HS256","typ":"JWT"}` and payload
`{"sub":"pioneer-foreman","slug":"<guild_slug>","exp":<Unix expiry seconds>}`.
Sign it with the backend's `PIONEER_FOREMAN_KEY` using HS256. Provision a short-lived
signed token out of band, and rotate the configured token before expiry. The
claim is `slug`, not `guild_id`. Nonfinite, missing or nonnumeric expiry is invalid.

Header and query credentials cannot be combined. A join's claimed role or ID
never substitutes for credentials. Unknown and server-only inbound events are
rejected, not broadcast.

## Manual worker enrollment (breaking change)

`POST /guilds/{guild_slug}/workers` now requires an owner/member application login
Bearer token. Its response issues a distinct worker token. The registering
member determines attribution; the body field `user` is not identity evidence.
A worker cannot change that attribution with `worker-register`.

For self-registering workers, set `PIONEER_BOOTSTRAP_TOKEN` or `bootstrap_token`
in `pioneer-worker.toml` to an authorized member's application login token.
It is used only for enrollment, not as a worker socket credential. Do not use a
GitHub access token or model-provider API key. Backend-spawned workers continue
to use `PIONEER_WORKER_ID` and `PIONEER_AUTH_TOKEN` and skip enrollment.

## Revocation and deployment controls

Each open socket revalidates its credentials against the shared database every
five seconds, including idle subscribers. Logout, membership removal/soft-delete,
role changes, guild deletion, worker-token rotation and proxy expiry remove the
socket from local subscriptions and close it. This is bounded polling across
backend processes, not instantaneous distributed revocation. Each authentication
check has a five-second timeout and fails closed on errors, so revocation takes
up to ten seconds (poll interval plus check timeout, excluding event-loop delays).

The existing authorized-guild-wide broadcast scope is unchanged: workers and
proxies can receive guild broadcasts. This does not add per-conversation privacy.

Browser `Origin` must have the subscription's host, or appear in the comma-separated
`PIONEER_WS_ORIGINS` backend setting (exact origins, including scheme and port).
For a separate Vite development server, include e.g. `http://localhost:5173`.
Header-authenticated nonbrowser clients may omit Origin. Origin is defense in
depth, not authentication.

Keep query credentials out of reverse-proxy, ASGI and error/access logs. Do not log
full browser WebSocket URLs. Configure rate limits for rejected upgrades and
worker enrollment at the deployment boundary. Browsers generally see pre-upgrade
denials as a generic handshake failure; the client uses the existing authenticated
REST guild check to distinguish revoked membership from transient failures.
