# Pioneer Square Worker

Standalone worker agent for [Pioneer Square](../README.md). Connects to a backend
guild over WebSocket, listens for task assignments, runs
`claude --dangerously-skip-permissions` against a fresh git worktree, then
pushes the result and opens a GitHub PR.

The worker is a separate process from the backend so it can run on a different
machine — typically one with the cloned repos, a `claude` CLI install, and a
GitHub token.

## Install

The worker installs from the repo's unified CLI package (one install serves the
backend, foreman, and worker):

```bash
uv venv && source .venv/bin/activate
uv pip install -e cli
```

This provides the `pioneer` command; run a worker with `pioneer worker`. The
`pioneer-worker` console script is a backward-compatible alias used below for
brevity.

## Expected toolchain

A worker shells out to a coding agent (`claude`, `codex`, or `pi`), which runs
whatever the task needs. Every worker host should have the following
pre-installed and on `PATH`:

- **Core**: `git`, `curl`, `jq`, `make`, `unzip`, `openssh-client`, `ripgrep`, a
  C/C++ toolchain (`build-essential` on Debian), [`gh`](https://cli.github.com/)
- **Python 3.11+**: `python3`, `pip`, `venv`, [`ruff`](https://docs.astral.sh/ruff/),
  [`pytest`](https://docs.pytest.org/), [`uv`](https://docs.astral.sh/uv/), [`pipx`](https://pipx.pypa.io/)
- **Node.js 24+**: `node`, `npm`, `npx`, `corepack` enabled, plus the agent
  CLIs (`@anthropic-ai/claude-code`, `@openai/codex`, `@mariozechner/pi-coding-agent`)
- **Go 1.23+**: `go` on `PATH`, with `GOPATH` writable by the worker user

The `worker` target in the root `Dockerfile` currently provisions this set, so
`docker compose --profile worker up` needs no extra setup. Running the worker
directly on a host requires installing the equivalents yourself. Anything
outside this baseline (Rust, Java, Ruby, .NET, Terraform, etc.) is expected to
be installed on demand by the task itself.

## Configure

Copy the example config and edit it:

```bash
cp pioneer-worker.toml.example pioneer-worker.toml
$EDITOR pioneer-worker.toml
```

TOML settings are loaded once at startup: CLI overrides > TOML > supported
environment fallbacks. Restart to apply edits; registration data stays in memory
and does not cache configuration. See [configuration ownership and directory constraints](../docs/worker-configuration.md)
for the DB audit and upgrade notes.

Required keys:

- `backend_url` — `http://host:port` (or `ws://...`); the worker derives the
  WebSocket URL automatically.
- `guild_id` — the 6-char guild id from the Pioneer Square UI.
- `[github] repos` — list of `owner/repo` strings the worker may operate on.
- `[github] org` — GitHub organisation name(s), comma-separated (e.g. `"jmelloy,acme"`). When set, the
  worker accepts tasks targeting *any* repo under those orgs and clones repos
  lazily the first time a task arrives. Can be used alongside `repos` (union)
  or instead of it.

Optional:

- `worker_id` — persistent `w-…` identity from the backend. Also reads
  `PIONEER_WORKER_ID`. Startup uses an explicit worker token or proves the original
  DNSid identity to reclaim this exact worker; an ID alone is not authorization.
- `dnsid_domain` — the DNSid domain mapped to this worker, also read from
  `PIONEER_DNSID_DOMAIN`. This domain, not `identity.json`, selects the signing
  identity. Initial proof uses `.dnsid/keys.json` under `work_dir`; the backend
  checks the verified token subject matches this domain and its approved worker.
  Each process start verifies this mapping; it is then reused in memory.
  No new DNSid identity is created for a configured domain.
- `dnsid_server` — registry URL for managed-identity signup; defaults to
  `https://app.dnsid.ai`, with `DNSID_SERVER` as the environment fallback.
- `dnsid_api_key` — organization API key for first signup; accepts `"env:VAR"`
  and falls back to `DNSID_API_KEY` when not configured. Not needed for explicit-token
  startup or existing-domain proof. Explicit missing/empty references do not
  silently use another ambient key. The legacy `[env]` settings still work.
- `auth_token` — the worker's bearer token when paired with `worker_id`; also
  reads `PIONEER_AUTH_TOKEN` and supports `"env:VAR"` in TOML. An explicit pair
  skips registration unless a configured DNSid mapping needs verification. Without
  an ID, it is an optional bootstrap credential forwarded for initial registration;
  legacy registration does not require or validate it in this change.
  Explicit overrides take precedence over TOML, then env.
- Enrollment keeps the worker ID, token and name only in memory. Restarts use
  explicit credentials or prove the original DNSid identity to reload them.
  Legacy registration without either creates a new worker on each process start.
  Old `pioneer-worker.state.json` files are ignored, not migrated or rewritten.
  Before upgrading, configure the original DNSid identity or full ID/token pair,
  then securely remove the obsolete sidecar. Never put bearer tokens in logs.
  See [enrollment and upgrade details](../docs/worker-enrollment.md).
  Each independent worker needs separate config, work and repo directories.
  Concurrent use of any of these directories fails before registration.
  Relative storage paths resolve from the TOML directory, not the shell directory.
- `pre_agents_prompt` — text prepended to every task description (all runners,
  follow-ups, reviews) so the agent sees it before reading `AGENTS.md`.
  Precedence: `pre_agents_prompt` in the task payload > this TOML key >
  `PIONEER_PRE_AGENTS_PROMPT` env var. Blank values are ignored; an empty
  string in the task payload disables injection for that task.
- `[github] token` — inline token, or `"env:VAR"` to read from the environment.
  Required to push and open PRs against private repos.

### Enrollment authorization

Legacy manual registration remains unchanged, including anonymous access.
Requiring authentication on that route is a separate dependent change; optional
DNSid signup alone does not close the legacy credential-access exposure.
Backend-spawned workers already receive their worker ID and token and need no changes.

For optional self-service signup, configure `dnsid_api_key` and optionally
`dnsid_server` in TOML, or use `DNSID_API_KEY` / `DNSID_SERVER`
(default `https://app.dnsid.ai`). A guild owner must approve the verified DNSid
identity before it can receive credentials or tasks. See
[worker enrollment](../docs/worker-enrollment.md) for SDK installation, backend
configuration, approval calls, and persistent identity storage.

## Run

```bash
pioneer-worker                       # reads ./pioneer-worker.toml
pioneer-worker --config /path.toml   # explicit path
pioneer-worker --log-level DEBUG     # verbose
```

The worker stays running, reconnecting if the backend restarts.

## How it works

1. On startup, registers (or claims) a worker id with the backend.
2. Opens a WebSocket to `/ws/{guild_id}` and announces itself with `join`
   and `worker-register` messages.
3. Fetches any pending tasks via REST so it can resume work across restarts.
4. Listens for `task-assigned` messages whose `workerId` matches its own id.
5. For each task: clones the configured repos under `repos_dir`, creates a
   worktree under `work_dir`, runs `claude` in the worktree, then pushes the
   branch and opens a PR via the GitHub API.
6. Reports state changes (`working`, `done`, `failed`, branch, PR url) back
   to the backend via `task-update` WebSocket messages.

### Repository toolchains (mise)

Before starting the agent, the worker runs `mise trust <config>` for each detected
`mise.toml`, `.mise.toml`, `.config/mise/config.toml`, or `.mise/config.toml` in each
acquired task worktree, then runs `mise install`. Reused worktrees are checked again
on follow-ups; mise reuses already-installed tools. Repos without these files are
unaffected.

The worker host must have mise on PATH. Setup is non-interactive and automatically
trusts these repository configurations, which can execute code on the worker; only
run tasks from repositories you trust. Command output is added to the task log after
each command completes. A missing mise binary, trust failure, installation failure,
or 10-minute timeout per command logs a warning; the worker continues to the agent
without successful toolchain setup. A trust failure skips installation for that
repository. Cancellation still stops the task and terminates the active command's
process group.

This installs tools only: it does not activate the agent's environment, install
application dependencies, run setup tasks, or start services.

## Control API (drive a live worker without a frontend)

Enable the optional HTTP control API to inject tasks straight into the
worker's queue and inspect its state without driving the UI — the full
execution path (clone, worktree, claude/codex/pi, push, PR) still runs.

```bash
pioneer-worker --api-port 9200             # enable on 127.0.0.1:9200
pioneer-worker --api-port 9200 --api-host 0.0.0.0
```

Or in config / env:

```toml
[api]
port = 9200
host = "127.0.0.1"
```

```bash
PIONEER_API_PORT=9200 pioneer-worker
```

It is unauthenticated; keep it bound to localhost (the default) and use it for
local/dev only.

| Method | Path                  | Body                                                                                          | Description                          |
| ------ | --------------------- | --------------------------------------------------------------------------------------------- | ------------------------------------ |
| GET    | `/` or `/status`      | —                                                                                             | Worker id, repos, agents, queue depth |
| GET    | `/agents`             | —                                                                                             | Agent slots with current state       |
| GET    | `/tasks`              | —                                                                                             | Known task ids + queue depth         |
| POST   | `/tasks`              | `{description, name?, tool?, phase?, repos?, issueNumber?, issueRepo?, id?, followupInstructions?, followupBranch?}` | Inject a task into the queue |
| POST   | `/control/shutdown`   | —                                                                                             | Graceful shutdown                    |

```bash
# Inject a task and watch the worker run it
curl -s localhost:9200/tasks \
  -H 'content-type: application/json' \
  -d '{"description": "Add a README badge", "tool": "claude", "repos": ["owner/repo"]}'
curl -s localhost:9200/ | jq .
```

## Multiple workers

Run more than one worker against the same guild by giving each its own
config directory, repo cache and worktree directory. In each TOML, use:

```toml
[paths]
repos_dir = "repos"
work_dir = "worktrees"
```

These paths are relative to each config file. Then launch from any shell directory:

```bash
mkdir -p ~/.pioneer/builder ~/.pioneer/tester
pioneer-worker --config ~/.pioneer/builder/pioneer-worker.toml &
pioneer-worker --config ~/.pioneer/tester/pioneer-worker.toml  &
```

## Mock mode (for e2e tests)

```bash
pioneer-worker --mock --backend-url http://localhost:8000 --guild-id <id>
pioneer-worker --mock --mock-api-port 9100   # default
```

In mock mode the worker:

- still registers with the backend and joins the guild over WebSocket using
  the same `join` / `worker-register` / `agent-state` / `terminal-output` /
  `task-*` frames a real worker emits, so the frontend (and foreman) see a
  real-looking worker;
- skips the GitHub token fetch, the `claude` and `gh` auth checks, all
  cloning/worktree/PR work, and the claude/codex/pi subprocesses;
- exposes a small HTTP control API (default `127.0.0.1:9100`) so test code
  can drive agent state and task lifecycle deterministically.

### HTTP control API

| Method | Path                              | Body                                                                     | Effect                                                       |
| ------ | --------------------------------- | ------------------------------------------------------------------------ | ------------------------------------------------------------ |
| GET    | `/`                               | —                                                                        | Worker + slots + active tasks snapshot                       |
| GET    | `/agents`                         | —                                                                        | Just the slots array                                         |
| POST   | `/agents/{agentId}/state`         | `{state, activity?, taskId?}`                                            | Emit an `agent-state` frame                                  |
| POST   | `/agents/{agentId}/output`        | `{line, taskId?, detail?}`                                               | Emit a `terminal-output` frame                               |
| POST   | `/tasks/{taskId}/complete`        | `{branch?, prUrl?, stopReason?, lastText?, sessionId?}`                  | Send `task-complete` (or `task-followup-done`); slot → idle  |
| POST   | `/tasks/{taskId}/fail`            | `{stopReason?, lastMessage?}`                                            | Send `needs-input`; slot → error → idle                      |
| POST   | `/control/shutdown`               | —                                                                        | Graceful shutdown                                            |

### Per-task scripts

Embed a `MOCK_SCRIPT:` line in the task description and the mock will run it
without waiting for HTTP control. Each step is one of:

```json
[
  {"state": "thinking", "delay_ms": 100},
  {"output": "[mock] reading source", "delay_ms": 50},
  {"state": "working", "activity": "editing"},
  {"complete": {"prUrl": "https://example.com/pr/1", "lastText": "done"}}
]
```

If the script doesn't end with `complete` / `fail`, the slot parks on the
future and finishes once the HTTP API resolves it. Mixed mode (script then
HTTP) lets you script the noisy bits and have the test assert the terminal
state.

## OpenRouter

Set `provider = "openrouter"` (or `PIONEER_PROVIDER=openrouter`) so the backend filters the model
catalog to OpenRouter models. The `pi` tool supports OpenRouter natively: export
`OPENROUTER_API_KEY` (or set it under `[env]` / the pi `tool_env` in the worker TOML) and use
`[pi] provider = "openrouter"` with an OpenRouter model id such as `anthropic/claude-sonnet-4.6`.
For the standalone foreman, see `FOREMAN_PROVIDER=openrouter` in `AGENTS.md`.
