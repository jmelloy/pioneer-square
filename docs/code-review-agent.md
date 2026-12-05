# Automated PR Reviews via code-review-agent

Pioneer Square's Foreman AI can request automated code reviews from the
external [code-review-agent](https://github.com/Identity-Digital/code-review-agent),
an A2A-protocol agent. The Foreman calls its `review_pr` tool to get a
structured review posted directly to a GitHub pull request.

## Architecture

```
Foreman AI ──► A2AClient ──HTTPS (JSON-RPC/SSE)──► code-review-agent ──► Claude worker
        (backend/foreman/a2a_client.py)         (agent.meyers.life)   (does the review)
```

`review_pr` uses a dedicated `A2AClient` (not the generic `call_agent` tool)
to fetch the agent's card, negotiate DNSid auth if the card requires it, and
dispatch the `pr-review` skill over the `message/stream` JSON-RPC method.

## Setup

By default the Foreman targets `https://agent.meyers.life`. To point at a
different deployment, set in `backend/.env` (or the root `.env` used by
`docker-compose`):

```env
REVIEWER_AGENT_URL=https://your-code-review-agent.example.com
```

No other configuration is required — the guild's Ed25519 identity (the same
key served at `/.well-known/jwks.json`) is used automatically if the agent's
card declares DNSid auth. If a guild has no key yet, one is generated lazily
on first request (see `backend/routes/wellknown.py`), so there's nothing to
provision ahead of time.

## How it works

The current review paths are worker tasks with `phase="review"` and the
Foreman's `review_pr_internal` tool. Workers run `gh pr review` (or `gh api`);
the internal tool posts to `POST /repos/{owner}/{repo}/pulls/{number}/reviews`.
Both require a GitHub App installation token. The external A2A integration
above describes the older review-agent setup.

### Bot identity and credentials

Configure the existing Pioneer Square GitHub App on the **backend**:

- `GITHUB_APP_ID` and `GITHUB_APP_PRIVATE_KEY` (or `GITHUB_APP_PRIVATE_KEY_PATH`).
- Bind its installation(s) to the guild. `GITHUB_APP_INSTALLATION_ID` remains
  the default for single-tenant deployments without guild bindings.
- Set `GITHUB_APP_SLUG` to the App's actual bot login, for example
  `pioneer-square-melloy[bot]`. This label does not change the authenticated
  identity; the installation token determines who posts the review.

Install the App on each reviewed repository with **Contents: read** and
**Pull requests: write** permissions. If no App exists, create one, generate
its private key, install it, and record the App ID and installation ID. Store
the key in the deployment secret store, not in Git or worker configuration.
Terraform already supports `github_app_id`, `github_app_slug`,
`github_app_installation_id`, and the secret `github_app_private_key` (SSM);
Docker Compose forwards the corresponding environment variables.

Previously, task-scoped worker credentials preferred the triggering user's
OAuth token, and the internal tool inherited the acting user's credentials.
These paths could therefore post as `jmelloy`. Worker `[github].token`,
`PIONEER_GITHUB_TOKEN`, `GITHUB_TOKEN`, `GH_TOKEN`, and guild-owner OAuth
credentials are **not review fallbacks**. Review tasks fetch a fresh App token
from `/auth/github/token?guild_id=...&task_id=...`; both CLI token variables
are overridden in the agent subprocess. If App credentials are unavailable,
the backend returns 503 and the worker refuses the review. The internal tool
also fails without an App token. Build-task token selection is unchanged.

After deployment, run a review on a test PR and confirm that its author is the
App's `[bot]` login. No real review is posted by the automated tests.

### Diagnosing review authorship

Correlate backend and worker logs by task ID. The backend logs the stored phase
and credential source: `app-review`, `task-user`, `app-guild`, or `guild-owner`.
The worker logs the returned username and token presence, then logs whether each
runner token variable matches the fetched task token. Neither log includes token
values. The returned username is a label, not an independent identity check.

- `source=task-user` with `phase=execute` means the task was not classified as a
  review. In particular, `assign_task(task_id=...)` currently defaults to `execute`
  when phase is omitted, even for an existing task created with `phase="review"`.
  Repeat `phase="review"` on assignment until that dispatch bug is fixed.
- A false `GH_TOKEN_matches_task` or `GITHUB_TOKEN_matches_task` with a fetched
  token means the runner environment replaced it. Repository mise variables are
  currently merged after task credentials and can override them.
- App review failures log `personal fallback refused` and stop execution; they
  should never silently use the worker token or gh's saved login.

These traces describe the environment passed to the agent. An agent command or
shell startup file can still change credentials afterward; inspect the actual
command and shell configuration if the runner variables match but authorship is
wrong.

## Feedback loop

When code-review-agent posts a review requesting changes, GitHub emits a
`pull_request_review` webhook (`action: "submitted"`,
`review.state: "changes_requested"`). Pioneer Square routes this to the
Foreman AI, which can call `send_followup` to dispatch a worker to address the
comments — closing the loop automatically, with no extra configuration.

## Env vars reference

| Variable | Required | Description |
|---|---|---|
| `REVIEWER_AGENT_URL` | no | Base URL of the code-review-agent; defaults to `https://agent.meyers.life` |

## Timeouts

`A2AClient` uses a 180 s timeout for both the agent-card fetch and the
review request (reviews of large PRs can take a couple of minutes). This is
currently a fixed constant in `backend/foreman/a2a_client.py`, not
configurable via env var.
