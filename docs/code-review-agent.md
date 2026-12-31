# Automated PR Reviews via code-review-agent

Pioneer Square's Foreman AI can request automated code reviews from the
external [code-review-agent](https://github.com/Identity-Digital/code-review-agent),
an A2A-protocol agent. The Foreman calls its `review_pr` tool to get a
structured review posted directly to a GitHub pull request.

## GitHub identity for worker and internal reviews

The Foreman's `review_pr_internal` tool uses the repository's guild-bound
GitHub App installation, even when a human triggers the review. If no matching
App grant or token is available, it falls back to the triggering human's token,
then the guild owner's token. Lookup failures log only the exception type,
not credentials or exception messages.

Workers request the same policy with
`/auth/github/token?guild_id=...&task_id=...&repo=owner/repo&operation=review`.
The task supplies the default repository and acting human; an explicit
`repo=owner/repo` overrides that repository. Operation, not task phase, selects
identity: `read`, `review`, and `automation_write` prefer a matching App grant;
`write` and `claim` use human credentials. A missing repository never selects an
arbitrary installation or the server's default installation. Automated review
dismissal uses the App-only `dismiss_review` operation: missing grants or App
lookup failures skip dismissal rather than treating a human owner as the bot.

Worker review runners use `review`; execution, plan, and follow-up runners and
PR writes use `write`. Startup clones, idle pulls, PR branch lookups, and task
clone/fetch/worktree setup request `read` for each target repository separately.
Those repository credentials are not stored in the process-wide token or shared
between repositories. Ambient CLI credentials remain a human fallback.

Deploy upgraded workers with this backend. Legacy task requests without an
operation default to human `write`, including review-phase tasks. Repository-less
requests cannot select an App grant, so old workers cannot rely on the ambient
guild token for App-backed private-repository reads.

This is credential-selection fallback, not an automatic retry of a rejected
review submission. A valid App token without permission to post reviews still
produces a GitHub error; write failures are not silently retried as a human.
The App needs repository access and Pull requests: write permission.

### Diagnosing review authorship

Correlate backend and worker logs by task ID:

- The backend logs the requested operation, selected identity (`app` or `human`),
  and username. An omitted operation on a task request defaults to `write`, even
  if the task description or stored phase asks for a review.
- The worker logs the returned username and token presence, then checks whether
  `GH_TOKEN` and `GITHUB_TOKEN` match the fetched task token before each runner
  invocation. The selected operation token is pinned after repository toolchain
  variables, so a toolchain token cannot change the review or write identity.
- Failed App lookup logs the exception type; the returned identity and username
  identify which account was actually selected after fallback.

These traces never include token values or raw exception messages. The returned
username is a label, not an independent identity check. Agent commands or shell
startup files can still change credentials after the logged runner environment.
The backend traces ship with the backend; runner traces require a worker upgrade.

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

When the Foreman calls `review_pr(pr_url)`:

1. `A2AClient` fetches the agent's `/.well-known/agent.json` card and, if it
   declares DNSid auth, runs a challenge-response using the guild's key.
2. It POSTs a `message/stream` JSON-RPC request for the `pr-review` skill with
   the PR URL, and collects the resulting SSE artifact/status events.
3. The Foreman extracts the verdict (`APPROVE` / `REQUEST_CHANGES` / `COMMENT`)
   and review body from the result, then posts it to GitHub via
   `POST /repos/{owner}/{repo}/pulls/{number}/reviews` using the guild's OAuth
   token.

If the external agent is unavailable, `review_pr_internal` performs a
self-contained review (Foreman AI directly analyses the diff) as a fallback.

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
