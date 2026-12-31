# FastAPI response schema audit — issue #1879

Follow-up: [issue #1894 audit](1894-response-schemas.md) records the fresh post-#1889
inventory, additional coverage, and current deferrals. Counts below describe the
original #1879 change.

## Result

Added explicit successful-response models to **57 HTTP operations in 10 route modules**. Models follow existing handler dictionaries, ORM fields, helpers, and tests. No handler logic, Swift/client code, networking behavior, dependencies, or request models changed.

The registered HTTP-route inventory contains 132 OpenAPI operations. After this change, 63 still have empty successful JSON schemas. Some are redirects, streams, or protocol endpoints rather than ordinary JSON responses; others need separate investigation. A non-empty schema alone does not establish that an existing broad schema is sufficient.

## Updated operations

All paths below are literal route templates. Multiple methods count as separate operations.

| Module | Methods and paths | Count |
| --- | --- | ---: |
| Auth | GET `/auth/github/native/login`; POST `/auth/github/native/exchange`; GET `/auth/github/login`; POST `/auth/github/exchange`; GET `/auth/github/task-identity`; GET `/auth/me`; GET `/api/me`; POST `/auth/guest`; DELETE `/auth/logout` | 9 |
| Guilds | GET, POST `/guilds`; PATCH `/guilds/{guild_id}` | 3 |
| Membership | GET, POST `/api/guilds/{guild_id}/members`; PATCH, DELETE `/api/guilds/{guild_id}/members/{user_id}` | 4 |
| Guild credentials | GET, POST `/guilds/{guild_id}/webhook-secret`; PUT `/guilds/{guild_id}/github-app-installation`; PUT `/guilds/{guild_id}/github-app-installations` | 4 |
| Guild settings | PUT `/api/guilds/{guild_id}/browse-repos`; PUT `/api/guilds/{guild_id}/browse-projects`; GET, PATCH `/api/guilds/{guild_id}/settings` | 4 |
| Invitations | GET, POST `/api/guilds/{guild_id}/invites`; DELETE `/api/guilds/{guild_id}/invites/{invite_id}` | 3 |
| Workers | POST `/guilds/{guild_id}/workers`; GET `/guilds/{guild_id}/worker-enrollment-config`; GET, POST `/guilds/{guild_id}/worker-enrollments`; POST `/guilds/{guild_id}/worker-enrollments/{enrollment_id}/decision` | 5 |
| Spawn configuration | POST `/guilds/{guild_id}/spawn-worker`; GET `/guilds/{guild_id}/spawn-credentials`; GET, PUT `/guilds/{guild_id}/spawn-settings`; GET, PUT `/guilds/{guild_id}/spawn-defaults` | 6 |
| Worker tasks/control | GET, POST `/guilds/{guild_id}/workers/{worker_id}/tasks`; POST `/guilds/{guild_id}/workers/{worker_id}/message`; POST `/guilds/{guild_id}/workers/{worker_id}/shutdown` | 4 |
| Agent control | POST `/guilds/{guild_id}/tasks/{task_id}/pi-ui-response`; POST, DELETE `/guilds/{guild_id}/agents/{agent_id}/run` | 3 |
| Repository setup | GET, PUT, DELETE `/guilds/{guild_id}/repos/{repo:path}/setup` | 3 |
| Artifact metadata | POST `/guilds/{guild_id}/artifacts`; GET `/guilds/{guild_id}/artifacts/{artifact_id}` | 2 |
| Model catalog | GET `/api/models` | 1 |
| Usage/cost | GET, POST `/guilds/{guild_id}/usage`; GET `/guilds/{guild_id}/cost-summary` | 3 |
| Push registration | POST, DELETE `/api/push/register`; GET `/api/push/tokens` | 3 |

The ten modules are `auth`, `guilds`, `workers`, `agents`, `repo_setup`, `artifacts`, `models`, `usage`, `cost`, and `push` under `backend/routes/`.

## Compatibility checks

- Keep public field names and casing, stringified enrollment repositories, and nullable fields.
- Keep raw dictionary timestamp offsets (`+00:00`), rather than allowing Pydantic to rewrite them as `Z`. Existing SQLModel-object serialization keeps its existing encoding.
- Preserve absent spawn settings as `{}` and saved settings with explicit nulls; do not drop nested dynamic-map keys.
- Model pending/approved enrollment and invitation variants separately, without adding credential fields to pending responses.
- Keep cost tiers as open strings, not an enum inferred from documentation.
- Keep device token redaction and artifact URL/markdown rendering.
- Compare usage/task row responses against all actual ORM columns, so response filtering cannot silently lose fields.

## Deferred within the audited modules

| Operations | Reason and follow-up |
| --- | --- |
| GET `/auth/github/token` and GET `/auth/github/publish-token` | Conditional credential/provider branches and headers. Audit each success variant before adding response filtering. |
| GET `/auth/github/callback` | Redirect response, not a JSON object. Document redirect status/headers separately. |
| GET `/guilds/{guild_id}` | Large aggregate with heterogeneous agents, messages, and configuration fields. Model nested serializers together with their consumers/tests. |
| GET, PATCH `/api/guilds/{guild_id}/foreman-config` | Dynamic provider configuration and credential masking. Establish supported extension keys before choosing closed models. |
| GET `/api/guilds/{guild_id}/projects/{project_id}/issues` and POST `/api/guilds/{guild_id}/projects/{project_id}/issues/sync` | Raw or provider-derived project/issue data; inspect upstream shapes and pagination before modeling. |
| GET `/api/artifacts/{artifact_id}/public` | Streams validated content of several media types. It should receive media-type/stream documentation, not a guessed JSON response model. |

## Remaining route families

These groups were inventoried but were not deeply modeled in this bounded change. Their remaining empty successful JSON schemas are not claims that every endpoint in the group needs a JSON model.

| Module | Remaining empty successful JSON schemas | Follow-up focus |
| --- | ---: | --- |
| `tasks` | 16 | Task aggregates, log pagination/replay, action receipts, and lifecycle variants |
| `discord_admin` | 7 | Administrative payloads and credential redaction |
| `wellknown` | 7 | Discovery/document/protocol response types |
| `guilds` | 5 | Aggregate/config/provider branches listed above |
| `issues` | 5 | Provider-derived issue payloads and action results |
| `auth` | 3 | Credential variants and redirect listed above |
| `conversations` | 3 | Foreman history, clear-history acknowledgement, and message/log unions; retain existing typed conversation routes |
| `foreman` | 3 | History/config and runtime response variants |
| `a2a` | 2 | Protocol-specific envelopes and errors |
| `github_catalog` | 2 | Provider catalogs/pagination |
| `pull_requests` | 2 | Provider-derived PR responses |
| `webhooks` | 2 | Delivery/acknowledgement variants |
| `artifacts` | 1 | Binary/text/HTML streaming |
| `debug` | 1 | Diagnostic response variability |
| `discord` | 1 | Integration response payload |
| `discord_connect` | 1 | Integration/link response variants |
| `github_app` | 1 | Installation/callback response |
| `mcp` | 1 | Protocol-specific response/transport |

The accompanying task artifact `route-inventory.csv` enumerates registered operations, response annotations, and schema status. Debug-query routes are environment-dependent and were not enabled during inventory.

## Verification

**471 passed, 1 skipped** in a combined relevant backend run against a disposable local PostgreSQL instance. The skip is an existing push test. External services/container launches are mocked by the existing tests. Existing Starlette/httpx/AnyIO deprecation warnings remain.

New test files:

- `backend/tests/test_auth_response_models.py`
- `backend/tests/test_guilds_response_models.py`
- `backend/tests/test_workers_response_models.py`
- `backend/tests/test_agents_response_models.py`
- `backend/tests/test_repo_setup_response_models.py`
- `backend/tests/test_catalog_usage_response_schemas.py`
- `backend/tests/test_openapi_generation.py`

The tests assert representative HTTP serialization and non-empty named response schemas. The complete application's OpenAPI document also regenerates deterministically, JSON-round-trips, and resolves every local schema reference. A pre-existing guild test now scopes its spawn-row assertion to its own guild, rather than failing when another test creates rows.

Also ran `ruff check . --fix`, `ruff format .`, and `git diff --check`. Independent response-schema review found no issues.

### OpenAPI export/drift checks

At baseline `5e8a7e2a`, this checkout contains no checked-in OpenAPI export or export/drift script. GitHub issue #1871 is still open and describes planning work. No existing exporter/check was removed or modified. Direct full-app generation and reference/determinism checks cover the available export surface; a missing drift command cannot be reported as passing.

The full backend suite, frontend, Swift builds, live OAuth/APNs/S3/provider calls, and external container runtimes were not run. Those surfaces were not changed.
