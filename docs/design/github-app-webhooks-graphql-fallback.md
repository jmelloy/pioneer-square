# GitHub App webhooks with GraphQL reconciliation — research for #1559

Status: proposal only; no runtime changes. Researched 2026-12-01 against code revision [`f45be919`](https://github.com/jmelloy/pioneer-square/tree/f45be919021b0fbb72e482e03f7f59daa0aa3ea6). Issue: https://github.com/jmelloy/pioneer-square/issues/1559.

## 1. Current implementation

### Configuration and ingress

- Workers call `github_pr.ensure_webhook` after opening a PR. It lists `/repos/{repo}/hooks?per_page=100`, creates a matching hook or always PATCHes its configuration, and treats failures as warnings. Hooks use JSON, TLS verification, and a guild secret fetched from the authenticated backend. This is opportunistic PR-time setup, not comprehensive installation-time coverage of every repository. [Worker registration](https://github.com/jmelloy/pioneer-square/blob/f45be919021b0fbb72e482e03f7f59daa0aa3ea6/worker/pioneer_worker/github_pr.py#L262-L397), [caller](https://github.com/jmelloy/pioneer-square/blob/f45be919021b0fbb72e482e03f7f59daa0aa3ea6/worker/pioneer_worker/worker.py#L2548).
- Callback: `POST /webhooks/github/{guild_id}`; `WorkerConfig.webhook_target_url` uses the public frontend URL when configured, otherwise the backend HTTP URL. `.env.example` documents `FRONTEND_URL`; worker config also accepts `PIONEER_FRONTEND_URL`. Secret generation/owner-only rotation is in `routes/guilds.py`; rotation requires updating existing hooks. [Config](https://github.com/jmelloy/pioneer-square/blob/f45be919021b0fbb72e482e03f7f59daa0aa3ea6/worker/pioneer_worker/config.py#L120-L123), [secret routes](https://github.com/jmelloy/pioneer-square/blob/f45be919021b0fbb72e482e03f7f59daa0aa3ea6/backend/routes/guilds.py#L499-L543).
- Receiver checks required GitHub headers, payload size, raw-body HMAC-SHA256 (`X-Hub-Signature-256`, constant-time comparison), and JSON shape. Signed `ping` returns 204. Other events are persisted in `GithubEvent`, deduplicated by globally unique `delivery_id`, then routed to task/conversation/cache/activity/Discord/Foreman processing. Foreman bursts are coalesced (`WEBHOOK_DEBOUNCE_SECONDS`, default 30); bot/non-actionable CI filtering and review-request cooldown apply. [Receiver](https://github.com/jmelloy/pioneer-square/blob/f45be919021b0fbb72e482e03f7f59daa0aa3ea6/backend/routes/webhooks.py#L710-L1450).

### Event inventory: subscription is not the same as consumption

| Event | Worker subscribes? | Current consumption / important actions | GitHub App minimum read permission |
|---|---|---|---|
| `pull_request` | Yes | Cache; opened/synchronize/reopened branch-to-task PR backfill; closed→done if merged, otherwise failed; opened/closed/synchronize notifications; review_requested for guild owner starts review work with SHA-scoped cooldown; synchronize optionally dismisses stale bot review | Pull requests |
| `pull_request_review` | Yes | Submitted review summary/activity/Discord and Foreman context; other actions can reach generic summary | Pull requests |
| `pull_request_review_comment` | Yes | Created inline review comment summary/activity/Foreman context; other actions can reach generic summary | Pull requests |
| `issue_comment` | Yes | Created issue/PR comment summary/activity; PR comments correlate through `issue.pull_request`, plain issue comments use issue linkage | Issues (event subscription; PR API reads also need Pull requests) |
| `check_run` | Yes | Check status/conclusion activity, Discord CI notifications, actionable completed-check Foreman context | Checks |
| `status` | Yes | Legacy commit-status summary/activity; see correlation gap below | Commit statuses |
| `issues` | **No** | Issue cache; opened/closed/reopened/edited task issue state/title; closed directly finalizes linked tasks; labeled/opened/reopened `ps:ready` or legacy devReady alias triggers pickup | Issues |
| `check_suite` | **No** | Same CI completion paths as check_run | Checks |
| `ping` | Automatic setup event | Signature validated, then 204; not a work event | Not a repository data permission |

Sources: exact subscription list [`_WEBHOOK_EVENTS`](https://github.com/jmelloy/pioneer-square/blob/f45be919021b0fbb72e482e03f7f59daa0aa3ea6/worker/pioneer_worker/github_pr.py#L32-L42); extraction/filtering/summary [webhooks.py L350–665](https://github.com/jmelloy/pioneer-square/blob/f45be919021b0fbb72e482e03f7f59daa0aa3ea6/backend/routes/webhooks.py#L350-L665); [activity formatting](https://github.com/jmelloy/pioneer-square/blob/f45be919021b0fbb72e482e03f7f59daa0aa3ea6/backend/conversation_activity.py#L14-L45); GitHub permissions/event availability in §2.

**Observed gaps / cautions:**

1. Automatically managed hooks omit `issues` and `check_suite`, despite explicit handler support. An always-PATCH registration can also remove those manually added subscriptions. Do not treat handler coverage as evidence of deployed subscription coverage.
2. `_extract_pr_info` uses only the first PR in a check payload. `status` has no PR object; despite a docstring saying it needs separate lookup, this receiver does not implement SHA→PR lookup. Such events generally cannot wake a task-owned Foreman without resolved context. Poll current head CI directly; do not reproduce this limitation.
3. `issues/edited` currently derives task state as open unless the action itself is closed; editing an already-closed issue can therefore temporarily misstate task issue state. Reconciliation should use the actual issue `state`.
4. `docs/webhooks.md` is a partial/older description: current code includes direct lifecycle transitions, issue pickup, conversation activity and debounce. Code is authoritative here.
5. Separate authenticated `POST /guilds/{guild_id}/foreman/ci-notify` supports workflow-driven CI notifications; it is not a GitHub webhook event subscription. No `push`, `workflow_run`, or `workflow_job` subscription is currently required by this receiver.

### Existing fallback and authentication to reuse

`foreman/runner.py` already runs REST polling: default 300-second floor, exponential backoff to a configurable ceiling (default 86,400 seconds), active-task PR inspection, closed-issue sweep, stale linked-cache refresh (including live terminal tasks), and `ps:ready` discovery. `fetch_pr_status` makes REST calls for PR details, the first 20 reviews and first 30 head-commit check runs; it does not fetch legacy commit statuses. PR outcomes are passed to Foreman for decisions; the issue-close sweep is deterministic. This is a safety net, not exhaustive event replay. [Poll loop](https://github.com/jmelloy/pioneer-square/blob/f45be919021b0fbb72e482e03f7f59daa0aa3ea6/backend/foreman/runner.py#L676-L1150), [REST helpers](https://github.com/jmelloy/pioneer-square/blob/f45be919021b0fbb72e482e03f7f59daa0aa3ea6/backend/foreman/tools.py#L453-L519).

App authentication already exists: `github_app_auth.py` signs RS256 JWTs and caches installation tokens per installation until five minutes before expiry. Credentials: `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY` or `_PATH`, per-guild `Guild.github_app_installation_id` with `GITHUB_APP_INSTALLATION_ID` environment fallback; `GITHUB_APP_SLUG` controls attribution. Background guild-token selection prefers the guild's installation token; human-scoped operations can select user OAuth. Reuse these rather than create another token service. [Auth helper](https://github.com/jmelloy/pioneer-square/blob/f45be919021b0fbb72e482e03f7f59daa0aa3ea6/backend/github_app_auth.py#L74-L182), [token selection](https://github.com/jmelloy/pioneer-square/blob/f45be919021b0fbb72e482e03f7f59daa0aa3ea6/backend/foreman/tools.py#L400-L450).

## 2. GitHub App versus repository hooks

All eight consumed repository event types above are available to **both repository webhooks and GitHub App webhooks**, subject to each event's documented permission. See the official [webhook event catalog](https://docs.github.com/en/webhooks/webhook-events-and-payloads): [pull_request](https://docs.github.com/en/webhooks/webhook-events-and-payloads#pull_request), [pull_request_review](https://docs.github.com/en/webhooks/webhook-events-and-payloads#pull_request_review), [pull_request_review_comment](https://docs.github.com/en/webhooks/webhook-events-and-payloads#pull_request_review_comment), [issue_comment](https://docs.github.com/en/webhooks/webhook-events-and-payloads#issue_comment), [issues](https://docs.github.com/en/webhooks/webhook-events-and-payloads#issues), [check_run](https://docs.github.com/en/webhooks/webhook-events-and-payloads#check_run), [check_suite](https://docs.github.com/en/webhooks/webhook-events-and-payloads#check_suite), [status](https://docs.github.com/en/webhooks/webhook-events-and-payloads#status).

An App configures its callback and event subscriptions centrally. Installations select all or selected repositories; events require the App's subscription, permissions, and applicable installation access. It is **not** automatic access to every repository in an organization. Some events are exclusive to Apps (notably `installation`, `installation_repositories`, `installation_target`), and other catalog events are organization/account-specific; do not claim universal parity across the full catalog. `installation` and `installation_repositories` are delivered to Apps automatically, not manually subscribed to; handle them for routing and polling inventory. Event-name parity also does not mean action parity: repository hooks receive check_run created/completed and check_suite completed, while App-only check rerequest/requested-action handling can require Checks: write. The current completion-driven use case needs only Checks: read. [Using webhooks with Apps](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/using-webhooks-with-github-apps), [choosing permissions](https://docs.github.com/en/apps/creating-github-apps/setting-up-a-github-app/choosing-permissions-for-a-github-app).

Minimum read-only ingestion/polling permissions: Metadata (baseline), Issues, Pull requests, Checks, Commit statuses. Preserve separately justified existing write permissions for task actions, reviews, comments, labels and publishing; those are not prerequisites merely to receive events. Permission changes may require installation-owner approval. Repository hooks still require repository hook-management authority; an App's central callback avoids creating per-repo hook resources. [REST repository hooks](https://docs.github.com/en/rest/repos/webhooks#create-a-repository-webhook).

Correction to issue motivation: repository callback URLs are not credentials and do not become secure merely by being centralized. The security improvement is scoped installation permissions, centralized secret/configuration management, and removal of per-repository hook administration. Both mechanisms need authenticated payloads and HTTPS.

## 3. Authentication: three distinct mechanisms

| Purpose | Credential | Requirements |
|---|---|---|
| Receive App webhook | Webhook shared secret; HMAC-SHA256 over **raw body** | Verify `X-Hub-Signature-256` before trusting installation/repository IDs. No JWT or installation token is required to receive deliveries. App webhook secret is independent of the App private key and existing per-guild hook secrets. |
| Act as App / mint installation token / manage App deliveries | RS256 JWT signed with App private key | `iat` (allow clock skew), `exp` ≤10 minutes in future, `iss` App client ID (recommended) or App ID; `Authorization: Bearer …`. JWT is not the repository GraphQL credential. |
| Poll GraphQL / read or act in installed repo | Installation access token | Exchange JWT using `POST /app/installations/{installation_id}/access_tokens`; normally expires after one hour; permissions and repos cannot exceed the installation grant and may be narrowed. Refresh cache before expiry. |

Sources: [validate deliveries](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries), [generate JWT](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-json-web-token-jwt-for-a-github-app), [installation authentication including GraphQL](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation), [generate installation token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app).

Keep OAuth/PAT-backed repository hooks during migration for unsupported installations or self-hosted configuration. User OAuth/PAT is an alternative API identity, not necessary for App webhook ingress. Never silently substitute another tenant's token after a permission failure.

## 4. Proposed Tier 2: state reconciliation, not webhook replay

**Goal:** converge issues/PRs/comments/reviews/CI to current GitHub state when deliveries fail, without duplicate task actions or unnecessary LLM calls. GraphQL is not a durable webhook delivery queue: it cannot reconstruct every transition, deleted body, actor/action payload, or transient status between polls.

### Selection, cadence and checkpoints

1. Tier 1 remains immediate. Add an App ingress route (e.g. `/webhooks/github/app`) that validates a separate deployment/App webhook secret, then resolves trusted `(installation_id, repository.id)` to authorized guilds. Preserve existing guild route and both modes behind per-installation/repository rollout state. Installation→guild can be one-to-many; repository membership must still be checked for each guild.
2. Run a deterministic, non-LLM reconciliation scheduler independently of Foreman's exponential backoff. Proposed default: poll watched non-terminal PRs and linked issues every five minutes, startup/reconnect/manual catch-up, and a slower sweep for discovery/recently closed objects. A webhook does not postpone periodic verification; silence alone does not prove failure. Batch per installation and avoid polling the same repo once per guild.
3. Persist `(installation, repo, stream)` time watermarks, connection cursors for incomplete scans, and per-object observed snapshots/stable IDs. Capture scan-start time; query with an overlap (proposed two minutes), paginate completely, persist observations/effects, then advance that stream's successful watermark to scan-start. Do not advance failed/partial streams. Pagination cursors are not universal event offsets; restart expired/invalid scans from overlapping time bounds.
4. Always directly read known PR heads, CI contexts, requested reviewers and reviews irrespective of PR `updatedAt`: do not assume CI changes or comment edits update the parent PR timestamp. Separately poll child connections for watched objects, periodically refresh older entities for edits, and record a baseline rather than narrating all historical comments on first enrollment.
5. Discovery: repository `issues(filterBy:{since:…}, orderBy:{field:UPDATED_AT,direction:ASC})` includes closed/reopened issues, label changes and new `ps:ready` work. PRs support `orderBy:UPDATED_AT` but no equivalent `since` argument: scan descending with overlap until past the cutoff, with periodic full/partitioned repair and direct reads for watched IDs. Timestamp windows do not give an atomic snapshot while objects are moving.
6. GraphQL `search(type:ISSUE, query:"repo:… is:pr updated:>=…")` is an optional discovery accelerator, **not** the correctness foundation: search can lag and is capped at 1,000 results. Split time windows/repositories if used; never silently truncate. Prefer repository connections and known-object reads.

### Required GraphQL projections

- Issue: `id`, `number`, `url`, `title`, `state`, `closedAt`, `updatedAt`, paginated labels/assignees/comments; timeline `LabeledEvent`, `UnlabeledEvent`, `ClosedEvent`, `ReopenedEvent` and comment nodes as needed. State/labels drive finalization and readiness; don't require every intermediate label event to have survived.
- PR: `id`, `number`, `url`, `title`, `state`, `merged`, `mergedAt`, `updatedAt`, `headRefOid`, `isDraft`, `reviewDecision`; paginated `reviewRequests`, `reviews`, `comments`, `reviewThreads { comments }`; `timelineItems(since:…, after:…, first:…)` for review requests/removals/dismissals, close/reopen/merge, labels and new commits. Handle union types explicitly.
- CI: latest PR commit's `statusCheckRollup { state contexts { … on CheckRun … on StatusContext } }`; preserve each context's identity/state rather than only the aggregate. Inspect current head SHA every cycle; ignore superseded-head completions when deciding readiness. Page contexts and use `checkSuites`/`checkRuns` if suite-level details are genuinely required. Missing/null rollup is unknown/no checks, not passing.
- Keep GraphQL→existing cache field conversion explicit: current caches ingest REST-shaped dictionaries. A GraphQL object is not a drop-in webhook payload.

Illustrative **validated** query slice (nested page sizes deliberately small for demonstration, not production completeness):

```graphql
query PollRepository($owner: String!, $name: String!, $since: DateTime!) {
  repository(owner: $owner, name: $name) {
    issues(first: 25, filterBy: {since: $since},
           orderBy: {field: UPDATED_AT, direction: ASC}) {
      nodes { id number title state updatedAt }
      pageInfo { hasNextPage endCursor }
    }
    pullRequests(first: 25, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        id number state merged mergedAt updatedAt headRefOid reviewDecision
        reviewRequests(first: 10) {
          nodes { requestedReviewer { __typename ... on User { login } ... on Team { slug } } }
          pageInfo { hasNextPage endCursor }
        }
        commits(last: 1) {
          nodes { commit { oid statusCheckRollup {
            state
            contexts(first: 25) {
              nodes {
                __typename
                ... on CheckRun { id name status conclusion startedAt completedAt detailsUrl }
                ... on StatusContext { id context state createdAt targetUrl }
              }
              pageInfo { hasNextPage endCursor }
            }
          } } }
        }
        timelineItems(first: 25, since: $since) {
          nodes {
            __typename
            ... on IssueComment { id body createdAt updatedAt author { login } }
            ... on PullRequestReview { id state body submittedAt updatedAt author { login } }
            ... on ReviewRequestedEvent {
              id createdAt requestedReviewer { __typename ... on User { login } }
            }
          }
          pageInfo { hasNextPage endCursor }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
  rateLimit { cost remaining resetAt }
}
```

Production should split discovery from per-object hydration to avoid nested fan-out, pass independent `after` cursors, and fully paginate every required nested connection (labels, reviews, review threads and comments included). Known objects can be batched by node ID/aliases. The slice intentionally does not contain every projection described above.

Official schema: [Repository](https://docs.github.com/en/graphql/reference/objects#repository), [PullRequest](https://docs.github.com/en/graphql/reference/objects#pullrequest), [IssueFilters](https://docs.github.com/en/graphql/reference/input-objects#issuefilters), [timeline union](https://docs.github.com/en/graphql/reference/unions#pullrequesttimelineitems), [StatusCheckRollup](https://docs.github.com/en/graphql/reference/objects#statuscheckrollup), [pagination](https://docs.github.com/en/graphql/guides/using-pagination-in-the-graphql-api), [search query](https://docs.github.com/en/graphql/reference/queries#search).

### Correctness, retries and budgets

- Normalize both ingress paths to shared domain observations/actions; preserve provenance (`webhook` versus `poll`), stable remote node IDs and versions. Do not invent `X-GitHub-Delivery` IDs or POST fake webhook payloads. `GithubEvent.delivery_id` currently only deduplicates deliveries; add independent semantic idempotency for effects such as `(guild, repo, PR, requested-reviewer, head-SHA)` review work and `(comment-ID, updatedAt)` comment versions.
- Existing global delivery uniqueness is unsafe for App fan-out: inserting the same delivery once per guild would suppress later guilds. Persist raw App delivery once and track per-guild processing separately, or adopt scoped uniqueness deliberately. Repository and App hooks may report the same logical change with different delivery IDs: transport dedup alone is insufficient.
- Route observations through existing conversation ownership rules and `task_lifecycle.finalize_task` / `finalize_closed_issue`. Deterministic close/merge/cache changes should not require an LLM; dispatch new actionable reviews/comments/failed CI only after semantic dedup. Do not replay stale changes or bulk-notify historical events after bootstrap. Shared-PR visibility does not imply multiple action owners.
- Keep poll/effect state durable across crashes; claiming effects and recording completion must be retry-safe. Existing receiver persists a delivery before downstream effects, so delivery dedup itself is not proof all effects ran. Reconciliation repairs state, but transient notifications require durable processing if stronger delivery guarantees are desired.
- Respect `rateLimit { cost remaining resetAt }`, rate-limit headers and `Retry-After`; bounded concurrency, jitter and exponential retry. Installation GraphQL budget normally starts at 5,000 points/hour (Enterprise Cloud installations 10,000; qualifying installations scale), with secondary limits as well. Connection page sizes are 1–100; queries have a 500,000-node ceiling and timeout/resource limits. Do not estimate cost from one call or assume GraphQL is always cheaper than REST.
- GraphQL may return HTTP 200 with `errors` and partial `data`. Record per-object/stream success; never interpret inaccessible/null objects as deleted or advance their checkpoint. Refresh an expired token; on removed repositories, permission changes, suspension or uninstallation, stop that scope and surface operator status rather than spin retries or widen credentials.
- Metrics: last successful reconciliation, oldest checkpoint lag, webhook processing failures, poll repairs, duplicate effects suppressed, pages/nodes/cost, token/permission failures. Run periodic polling even when webhook health appears good.

Sources: [GraphQL rate/resource limits](https://docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api), [GraphQL troubleshooting](https://docs.github.com/en/graphql/guides/troubleshooting), [webhook best practices](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks).

**Recovery complement:** GitHub does not automatically redeliver failed webhooks. App webhook delivery list/detail/redelivery REST endpoints can recover actual deliveries within GitHub's retention window; use App JWT for App delivery administration. This complements GraphQL convergence, not replaces it. [App webhook deliveries REST](https://docs.github.com/en/rest/apps/webhooks), [handling failed deliveries](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries).

## 5. Bounded implementation and migration plan (no implementation in this task)

1. **Baseline/config:** inventory actual deployed hook subscriptions and installation permissions (not inspected here); make the required eight-event set explicit. Agree five-minute fallback SLO, retention/overlap and authorized installation/repository→guild mapping. Add secret storage/config for central App ingress independently of guild secrets.
2. **Shared processing seam:** separate verified transport ingestion from normalized state/effects; preserve existing lifecycle guards, conversation routing, review cooldown, filtering and debounce. Add durable semantic effect dedup and safe per-guild App delivery processing before overlapping transports.
3. **App ingress pilot:** enable the eight repository event subscriptions and handle automatic installation/access lifecycle deliveries; verify signature and tenant routing; shadow-ingest one installation without duplicate actions. On lifecycle changes refresh accessible repositories and invalidate/rebaseline affected polling scopes.
4. **GraphQL prototype:** first batch known PR/issue state plus head check/status rollups using existing installation tokens. Then add paginated readiness discovery, requested reviews and comment/review hydration. Persist checkpoints/snapshots; compare with REST safety-net output before replacing its GitHub read portion. Keep Foreman's unrelated task/conversation maintenance loop.
5. **Cutover:** dual-ingest with semantic dedup, measure state/decision parity, enable App effects per installation/repo, then stop the worker from recreating repo hooks for those scopes. Disable/remove only confirmed Pioneer-managed legacy hooks after successful reconciliation; preserve manual hooks and fallback scopes. Roll back by disabling App effects and re-enabling legacy registration, without changing task state/history.
6. **Acceptance tests:** valid/bad signature and raw-body preservation; install/repository authorization and cross-guild isolation; one delivery to multiple guilds; duplicate repository+App+poll observations; PR merge/close races; missed ready-label/review request/comment/review; CI/status-only changes with unchanged parent timestamp and multiple PRs per SHA; >100 contexts/comments and nested pagination; crash before watermark/effect commit; partial GraphQL errors/rate limits; permission revocation; bootstrap without historical task/notification storms; edited closed issue remains closed.

## Validation and limits of this research

Read implementation/configuration and relevant test locations (`backend/tests/test_github_webhooks*.py`, `worker/tests/test_ensure_webhook.py`); did not execute the application test suite because there are no executable changes. Queried the live GitHub GraphQL schema for PR connection arguments, issue filters and timeline union types, and successfully executed a read-only repository query exercising issues-since, PR order, requested reviewers, timeline fragments, head CI check runs/status contexts and rate-limit reporting (cost 1 for a one-PR sample). This verifies schema shape under the current CLI identity, **not** installation-token permission parity, production scale, deployed webhook settings, or end-to-end recovery. No webhook registration, App configuration, token permission changes, redelivery, task mutations or deployment performed.
