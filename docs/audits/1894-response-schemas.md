# FastAPI response schema audit — issue #1894

## Result and scope

Fresh audit of baseline `444b92d9`, after merged PR #1889 (#1879). Added named
Pydantic success-response schemas to **32 HTTP operations in 10 route modules**.
The default app still has **132 operations**; empty successful JSON schemas fell
from **63 to 31**. With `DEBUG_TOKEN` enabled there are 133 operations and 32 empty
success JSON schemas: the extra operation is the deliberately dynamic debug query.
These counts describe generated documentation, not 31 missing JSON DTOs: several
remaining operations return redirects, streams, protocol responses, or no body.

No handler logic, request contracts, dependencies, clients, Swift generation,
networking, authorization, or credential-selection behavior changed. The earlier
[audit](1879-response-schemas.md) remains a historical record, not the current
remaining-work inventory.

The inventory covers every registered OpenAPI operation, not only annotations
spelled `dict`. No additional non-empty top-level generic-object or generic-object
array success schemas were found. Nested open dictionaries are **not** treated as
fully specified contracts merely because their envelope now has a name.

## Covered operations

Multiple methods count separately. Paths are literal templates.

| Module | Methods and paths | Count |
| --- | --- | ---: |
| `auth` | GET `/auth/github/token`; GET `/auth/github/publish-token` | 2 |
| `discord_admin` | GET `/api/guilds/{guild_id}/discord/status`; GET `/api/guilds/{guild_id}/discord/accounts`; DELETE `/api/guilds/{guild_id}/discord/accounts/{discord_user_id}`; GET, POST `/api/guilds/{guild_id}/discord/channels`; DELETE `/api/guilds/{guild_id}/discord/channels/{binding_id}`; GET `/api/guilds/{guild_id}/discord/bots` | 7 |
| `discord_connect` | POST `/api/discord/connect` | 1 |
| `issues` | GET `/api/issues/{owner}/{repo}`; GET `/api/issues/{owner}/{repo}/counts` | 2 |
| `github_catalog` | GET `/api/guilds/{guild_id}/github-projects` | 1 |
| `tasks` | POST `/guilds/{guild_id}/tasks/{task_id}/notifications/{notification_id}/read`; POST `/guilds/{guild_id}/tasks/notifications/read`; GET, POST `/guilds/{guild_id}/tasks/{task_id}/actions`; POST `/guilds/{guild_id}/tasks/{task_id}/followup`, `/finalize`, `/message`, `/cancel`, `/redirect` | 9 |
| `pull_requests` | GET `/guilds/{guild_id}/tasks/{task_id}/pull-request`; GET `/guilds/{guild_id}/tasks/{task_id}/pull-request/file` | 2 |
| `conversations` | POST `/api/guilds/{guild_id}/conversations/{conversation_id}/clear-history` | 1 |
| `foreman` | POST `/guilds/{guild_id}/foreman/clear-context`; GET `/guilds/{guild_id}/foreman/env-vars` | 2 |
| `wellknown` | GET `/.well-known/agent.json`; GET `/.well-known/agent-card.json`; GET `/guilds/{guild_id}/agent-card`; GET, PUT `/guilds/{guild_id}/jwks` | 5 |

### Evidence and compatibility

- Credential models follow every successful token branch and
  `github_app_auth.get_app_publish_credentials`. OAuth usernames can be null;
  optional bot author keys stay absent when unavailable. Publish-token expiry is
  an upstream string. Its existing `Cache-Control: no-store` remains; this audit
  does not add that header to the other token endpoint.
- Discord models follow selected ORM columns, complete channel rows, and
  `discord.gateway.gateway_status`. Null profile fields, channel `deleted_at`,
  and arbitrary nullable bot metadata survive. Dictionary datetimes retain
  `+00:00`, not Pydantic's default `Z` encoding.
- Cached issue pages reuse `IssueSummary` and exclude **unset**, not null,
  fields. Absent body/description/comments/default fields remain absent; nested
  provider maps retain extra keys. Counts are computed locally, including zeros.
- Project discovery explicitly constructs the same five string fields for
  classic and v2 projects. Unlike repository discovery, it is not raw passthrough.
- Task receipts follow the shared `_run_action` producer and existing
  `TaskAction` type. Only legacy finalize emits `finishedAt`; generic finalize
  and idempotent replay do not. State strings remain open. Notification-read
  receipts remain `{status: "ok"}`.
- PR endpoints project provider data into fixed snapshots/file details; they are
  **not** raw upstream responses. Required nullable comment/file/check fields,
  truncation flags, unavailable checks, all five locally selected diff states,
  open upstream state/status strings, and `no-store` remain intact.
- Foreman env responses reuse `EnvVarPair`. Arbitrary tool keys, empty values,
  empty maps/lists, and authorized real credential values are preserved. Clear
  receipts follow the existing integer removal counts.
- Discovery cards reuse existing `AgentCard` and its camelCase aliases. All five
  `wellknown` handlers still return `JSONResponse`: models document their actual
  successful bodies but **do not add runtime response validation/filtering**.
  Card null omission and custom JWKS extension fields remain unchanged. The
  JWKS configuration envelope is typed; its custom document remains an open map.

Existing integration tests and new focused serialization/OpenAPI tests establish
these shapes. No production database contents or live provider payloads were
queried to infer additional constraints.

## Remaining empty schemas: actual ambiguities

These require a nested-data, persistence, or external-contract decision before
closed response filtering is safe. An open envelope could be documented sooner,
but would not settle the ambiguity.

| Operations | Exact unresolved boundary |
| --- | --- |
| GET `/guilds/{guild_id}` | Whole Guild/Agent rows plus worker enrichment and message/artifact serialization. A small guild-list model would remove existing columns. Message metadata can overwrite normal fields. Column snapshots and historical message variants need joint coverage. |
| GET, PATCH `/api/guilds/{guild_id}/foreman-config` | Arbitrary persisted legacy/extension keys survive updates. GET adds `env_defaults`; PATCH does not, and null updates remove keys. No closed response contract for unknown keys or absent/null variants has been established. |
| GET `/api/guilds/{guild_id}/projects/{project_id}/issues`; POST `/api/guilds/{guild_id}/projects/{project_id}/issues/sync` | Locally projected issue envelope, but raw JSON priority, dependency entries, parent URLs, HTML URLs, and label leaves lack output validation. Need supported leaf types/nullability or deliberately open JSON leaves; do not assume sync returns a count. |
| GET `/api/guilds/{guild_id}/repositories` | Raw upstream repository objects plus nullable installation ID. Unknown repository fields must survive; do not reuse the closed project projection. |
| GET `/api/issues/{owner}/{repo}/{issue_number}`; POST `/api/issues/{owner}/{repo}/{issue_number}/comments`; PATCH `/api/issues/{owner}/{repo}/{issue_number}` | Raw GitHub issue/comment/update JSON. Detail wraps issue and comments; `IssueSummary` would discard bodies, users, reactions, and extensions. No closed upstream payload model established. |
| GET `/api/guilds/{guild_id}/conversations/{conversation_id}/messages` | Messages and synthetic log activity are merged. Decoded arbitrary message metadata overwrites base keys; artifact/author enrichment adds variants. Closed base-field validation could reject historical payloads. |
| GET `/api/guilds/{guild_id}/conversations/{conversation_id}/foreman-history`; GET `/guilds/{guild_id}/foreman/context` | Arbitrary provider content and checkpoint/interrupted-turn variants, including synthetic null IDs. Conversation history forwards optional checkpoint fields; guild context deliberately projects a different envelope. Closed shared history models could drop checkpoint metadata. |
| GET `/guilds/{guild_id}/tasks/{task_id}/debug` | Complete task row and heterogeneous/redacted timeline detail from logs, webhooks, usage, and live provider data. `warnings` is omitted when empty. A closed detail union has not been established. |
| GET `/.well-known/jwks.json` | Entire custom JWKS documents are accepted/returned; setter only checks that `keys` is a list. Top-level extensions and heterogeneous entries must not be replaced by a generated-key-only schema. |
| GET `/.well-known/status.json` | Returns external `dnsid.active_status_document()` unchanged. The external library's public response contract was not verified in this pass. |
| POST `/debug/query` (only with `DEBUG_TOKEN`) | Operator SQL chooses arbitrary columns and values. There is no fixed row contract. |

Open nested values in newly covered models are intentional, not resolved by this
work: `IssueSummary` provider dictionaries, Discord `bot_metadata`, custom JWKS,
and existing AgentCard extension/security/interface dictionaries remain open.

## Remaining empty schemas: stable larger follow-up, not ambiguity

Seven task reads have concrete producers but need broader projection/branch tests
than this receipt-focused pass. They were inspected and deliberately not modeled;
this is a scope boundary, not a claim that their contracts are unknowable.

| Operations | Required follow-up coverage |
| --- | --- |
| GET `/guilds/{guild_id}/tasks` | Selected task columns, nullable aggregated conversation IDs, and conversation-filter-only issue/PR enrichment. Preserve absent enrichment keys versus explicit nulls. |
| GET `/guilds/{guild_id}/tasks/inbox`; GET `/guilds/{guild_id}/tasks/{task_id}/alert` | Owner-visible questions/output and conditional notification/review keys. Keep list versus single/404 semantics. |
| GET `/guilds/{guild_id}/tasks/{task_id}/logs`; GET `/guilds/{guild_id}/logs` | Distinct task/guild projections: only guild rows include task ID. Optional `detail` can be any parsed JSON value, including scalars/lists/null. Preserve ULID cursor and dict timestamp encoding. |
| GET `/guilds/{guild_id}/tasks/tree` | Recursive children, conversation grouping, propagated IDs, selected task columns, and nullable issue enrichment. |
| GET `/api/task/{task_id}/log` | Stable permalink; slug-valued guild ID, task metadata, log page, and latest-log-derived `updated_at`. Do not substitute integer ORM guild IDs or cursor-relative update times. |

## Remaining empty schemas: not ordinary JSON DTOs

| Operations | Actual response semantics / next documentation task |
| --- | --- |
| GET `/auth/github/callback` | Redirects (307), including native OAuth redirect variants. Document status/location/cache headers separately. |
| GET `/api/artifacts/{artifact_id}/public` | Validated text/HTML/binary media streaming, not a JSON metadata response. |
| POST `/webhooks/github/{guild_id}`; POST `/webhooks/github-app` | Bodyless 204 ping/ignored-event or 202 accepted/duplicate acknowledgements. Generated default 200 JSON docs remain inaccurate; fix response/media/status documentation separately, not with an invented DTO. |
| POST `/guilds/{guild_id}/foreman/ci-notify` | Bodyless 202 acknowledgement. |
| POST `/`; POST `/jsonrpc` | A2A JSON-RPC method-dependent message/task results and error envelopes with caller-provided IDs. Need protocol-union documentation, not one REST payload. |
| POST `/mcp` | JSON-RPC initialize/ping/tool-list/tool-call/error variants; notifications are bodyless 202. Tool payloads are arbitrary serialized text. |
| POST `/discord/interactions` | Discord PONG, immediate permission message, deferred ephemeral acknowledgement, and JSON/plain-text error variants. Model the protocol/status/media combinations together. |

Together the three sections above enumerate all 31 remaining default-app operations;
the conditional debug query is additional. Existing 204 conversation-binding
responses have no success JSON body/schema and are not counted as empty JSON.

## Verification

- **639 passed** in one serial backend run against disposable local PostgreSQL
  (UTC), including all six new test modules, full-app OpenAPI test, related
  auth/Discord/issues/catalog/task/PR/conversation/foreman integration suites,
  and all response-model test modules from #1889.
- New modules: `test_token_response_models.py`,
  `test_discord_admin_response_models.py`, `test_task_action_response_models.py`,
  `test_pr_response_models.py`, `test_cached_and_foreman_response_models.py`,
  `test_wellknown_response_models.py` under `backend/tests/`.
- Additional debug-enabled full-app OpenAPI test: **1 passed**.
- Full-app generation is deterministic, JSON-round-trips, and all local references
  resolve (`test_openapi_generation.py`). Baseline/current export comparison also
  confirms the same paths, methods, documented response-status keys, and all
  non-response operation metadata; exactly 32 success schemas changed.
- `ruff check . --fix`, `ruff format .`, and `git diff --check` passed.
- Independent review of both implementation checkpoints, connected serializers,
  models, tests, and this audit found no issues. The reviewer did not rerun tests.
- The initial broader run had one inbox assertion fail because freshly initialized
  local PostgreSQL used America/Los_Angeles while asyncpg returned UTC. Setting
  the disposable database timezone to UTC resolved it; no test/handler was changed.
- Existing Starlette/httpx/AnyIO and SQLModel deprecation warnings remain.

Task artifacts contain baseline/final route inventories, the generated OpenAPI
JSON, this audit, and the passing combined test log. The initial audit baseline
had no checked-in OpenAPI exporter or drift command; direct generation/comparison
covered that export surface. The CI follow-up below records the exporter added
on main after this baseline.

Not run: full backend suite, frontend/Swift builds, live OAuth/GitHub/Discord/S3
calls, or deployed/historical-data validation. No formal specification artifact
root is designated in the repository; this is an implementation audit and test
record, not a new authoritative behavioral specification.

## PR #1896 CI follow-up: exported contract drift

The [failed backend job](https://github.com/jmelloy/pioneer-square/actions/runs/52917411871/job/163829173330)
stopped **before pytest**: `python ../scripts/export_openapi.py --check` reported
`OpenAPI artifact is stale; run python scripts/export_openapi.py`.
PR #1893 had added that exporter, its pinned schema dependencies, and
`ios/openapi.json` to main after this branch's original baseline.

Merged main at `c4110fea` into this branch, preserving merge ancestry. Reproduced
both the failing drift command and
`tests/test_openapi_pilot.py::test_offline_export_is_deterministic_and_checks_drift`.
Regenerated only the existing OpenAPI JSON with
`python scripts/export_openapi.py`; no response handler, model, Swift generated
type, client, or networking behavior was changed for this fix. The existing drift
test covers this regression; no duplicate test was added.

Validation after regeneration:

- `python scripts/export_openapi.py --check` passes with all four installed
  schema-producing dependency versions matching `scripts/openapi-constraints.txt`.
- **643 passed** in the combined serial backend regression run (the original
  639-test set plus the four tests introduced by #1893).
- The focused OpenAPI/response-model run independently passed **162 tests**.
- `ruff check . --fix`, `ruff format .`, and `git diff --check` pass.
- Comparing the checked-in export to current main confirms exactly the expected
  32 changed response operations, unchanged paths/methods/documented status keys,
  and unchanged non-response operation metadata.

This updates contract documentation, not Swift/client generation. The broader
unrun surfaces and deferred endpoint contracts above remain unchanged.
