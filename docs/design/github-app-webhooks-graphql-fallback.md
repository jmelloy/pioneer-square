# GitHub App webhooks and GraphQL fallback

Implementation for [#1559](https://github.com/jmelloy/pioneer-square/issues/1559).
[Original research and proposed longer-term design](https://github.com/jmelloy/pioneer-square/blob/8cc88643a974a583f0020ae38bab4c8b0e1daad0/docs/design/github-app-webhooks-graphql-fallback.md).

## Configure

1. Run `alembic upgrade head` **before** rolling out the backend. The new unique
   delivery key is `(guild_id, delivery_id)`; an old backend cannot run against
   that new constraint. Stop old replicas for this migration, then start new ones.
2. Set `GITHUB_APP_WEBHOOK_SECRET` to the App's webhook secret. Configure the App
   callback as `https://<public-host>/webhooks/github-app` (JSON, HTTPS).
   Docker Compose forwards this variable. Terraform provisions an unguessable
   default in SSM at `/<project>/<environment>/github_app_webhook_secret` and injects
   it into the backend ECS task; configure that same value in the App settings.
   No Terraform apply or App settings change is performed by this PR.
3. Subscribe to **pull_request, pull_request_review, pull_request_review_comment,
   issue_comment, check_run, status, issues, check_suite**. Installation and
   installation_repositories events are delivered automatically by GitHub.
4. Grant Metadata, Issues, Pull requests, Checks and Commit statuses read access.
   Existing automation write permissions remain separate requirements.
5. Configure `GITHUB_APP_ID` and `GITHUB_APP_PRIVATE_KEY` (or
   `GITHUB_APP_PRIVATE_KEY_PATH`). Set each guild's existing
   installation IDs explicitly in Guild Settings → General (comma-separated), or
   `PUT /guilds/{guild_id}/github-app-installations` with
   `{"installation_ids": ["149025654", "182639452"]}` (owner only).
   The first ID remains `github_app_installation_id`, the default for requests
   without a repository; existing singular bindings and clients remain supported.
   The legacy singular setter replaces the entire list with one ID (or clears it).
   Receiving an installation event never creates a guild or authorizes one.
   The ingress route never uses the deployment's default ID as a tenant binding.
6. Configure the guild's `primary_repo`/`browse_repos`, or link a task using
   `issue_repo`/`pr_repo`. Task references qualify only while `finished_at IS NULL`
   or within seven days after `finished_at`; old finished tasks no longer keep a
   repo watched indefinitely. Explicit primary/browse repos do not expire.
   An installation grant alone does not expose every repository to every guild.
   For multiple bindings, GraphQL and publication resolve the repo's installation
   using the App API and reject installations outside the guild's list.
   Repo-less token consumers still use the first binding; they do not receive a
   combined token spanning multiple installations.

Incoming deliveries use raw-body HMAC-SHA256, **not JWT**. Outbound authentication
reuses `github_app_auth.py`: RS256 App JWTs mint short-lived installation tokens,
refreshed five minutes before expiry. GraphQL never substitutes an OAuth/PAT or
another installation's token after an authorization failure.

## Tier 1: webhook processing

`backend/routes/github_app.py` verifies the independent App secret and resolves
installation + watched repository to guilds. Each guild uses the same processing
function as `/webhooks/github/{guild_id}`, preserving cache/lifecycle updates,
conversation routing, activity, filtering, debounce and review cooldown.

One App delivery can reach multiple guilds. Retries insert no additional event
for a guild that has already accepted that delivery. Partial fan-out can be
retried without suppressing the remaining guilds. Lifecycle deliveries are
transactionally deduplicated separately and update durable installation inventory;
suspension/uninstall stops App ingress and polling for that installation, selected
repository removals stop that repository, and changes invalidate local token caches.
Inventory events do not change guild authorization. When inventory is not yet
present (an already-installed App), signed repository deliveries and explicit guild
bindings still work; the next lifecycle event records inventory.

## Tier 2: state reconciliation

`backend/github_reconciliation.py` runs at startup and every 300 seconds plus
0–30 seconds jitter, independently of Foreman's exponential backoff. Set
`GITHUB_APP_GRAPHQL_RECONCILIATION=false` to disable it. Only task-linked objects
whose tasks have `finished_at IS NULL` and whose guild has an explicit installation
binding are watched. Multiple guilds watching the same installation/repo/object
share a fetch, checkpoint and replica-safe TTL lock.

`backend/github_graphql.py` reads each watched issue/PR directly, regardless of its
parent `updatedAt`, and independently paginates:

- labels, assignees and conversation comments;
- PR reviews and requested reviewers;
- review threads and each thread's inline comments;
- current-head CI rollup contexts, including CheckRun and legacy StatusContext.

The complete observation lives in `github_reconciliations.snapshot`, partitioned
by installation/repo/kind/number. A REST-shaped projection updates the existing
issue/PR cache, with the full observation also under `raw.graphql`. Issue titles
and actual state are repaired on linked tasks; close/merge repairs use
`task_lifecycle.finalize_task`/`finalize_closed_issue` and their terminal guards.
The success checkpoint advances only after hydration and deterministic repairs
complete. Crash retries can safely reapply those repairs.

HTTP failures, partial GraphQL errors, inaccessible objects and broken pagination
are failures, never deletion or passing CI. Calls are sequential, requests time
out after 30 seconds, and whole-object hydration is bounded to ten minutes inside
a fifteen-minute lock. The reader checks the API budget on each page. Rate exhaustion,
HTTP Retry-After and rate-reset deadlines defer the entire installation durably
across restarts/replicas. Authorization failures invalidate the cached token and
stop that installation for the pass; no broader credentials are tried.

## Migration and explicit boundaries

- Existing guild-secret repository hooks remain supported. Workers no longer
  create or refresh repository hooks when opening or finding a PR. Configure
  App webhooks as described above, or manage legacy repository hooks manually;
  deploying this change does not delete existing hooks.
- This is **state reconciliation**, not event replay. Initial enrollment does not
  replay historical comments/reviews or create notification/task storms. Polled
  comments, reviews and CI are persisted observations; this tier does not itself
  emit comment/review notifications or wake Foreman for their deltas. Existing
  Foreman REST maintenance/discovery and six-hour repository scans remain enabled.
- GraphQL discovery of unlinked ready issues/PRs, timeline replay, delivery
  redelivery administration and automatic worker hook cutover are not implemented.
- Delivery deduplication is per guild, not semantic deduplication of two distinct
  deliveries. Do not enable App **and** repository hooks for the same scope expecting
  comment/activity notifications to deduplicate across transports. Existing guarded
  finalization and review cooldown remain idempotent, but not every notification.
  Disable only confirmed Pioneer-managed repository hooks during a deliberate cutover,
  after verifying App coverage. Updated workers will not recreate them; upgrade any
  older workers before removing legacy hooks.
- Existing webhook check-event first-PR correlation and status SHA-to-PR lookup
  limitations remain; direct GraphQL current-head reads repair watched-object state
  without relying on those webhook correlations.
- Inventory is event-maintained, not a complete installation REST bootstrap. Older
  out-of-order lifecycle deliveries with different IDs are not ordered by timestamp.
  Token invalidation is local to a replica; all replicas consult durable inventory
  for ingress/polling but other existing token consumers retain their normal expiry.
- Downgrade to global delivery uniqueness fails safely if multi-guild fan-out history
  exists; export/resolve those duplicates deliberately rather than deleting history.

## Proof and remaining validation

Focused backend tests cover HMAC rejection, all eight event routes, tenant isolation,
per-guild delivery retries, inventory changes, >100-item pagination, inline comments,
both CI context variants, partial errors, checkpoint safety and deterministic repair.
No live installation-token permission test, production deployment, webhook setting
change or live cutover is performed by this change. Independent review is pending.
