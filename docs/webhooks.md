# GitHub Webhook Integration

## Overview

Pioneer Square receives GitHub webhook events at `POST /webhooks/github/{guild_id}`. Each delivery is validated with HMAC-SHA256 against the guild's stored webhook secret.

## Event flow

```
GitHub → POST /webhooks/github/{guild_id}
    ↓
Signature verification + deduplication (X-GitHub-Delivery)
    ↓
_build_foreman_summary()  ──→  run_foreman_ai(summary)   [internal, not shown in chat]
_build_chat_line()        ──→  DB persist + WS broadcast  [filtered from chat UI]
```

Two parallel paths are created for each actionable event:

1. **Foreman summary** (`_build_foreman_summary`) — a structured message fed to the Foreman AI via `run_foreman_ai()`. It contains event-specific guidance (e.g. "PR merged — call `finalize_task`") and is part of the AI's internal reasoning context.

2. **Chat line** (`_build_chat_line`) — a human-readable `[github-event]` line stored in the `messages` table and broadcast as `type: "chat"` with `from: "github"`.

## Filtering from the chat UI

Raw `[github-event]` lines are **not displayed** in the foreman chat panel. The frontend store (`guild.ts`) drops any incoming or historically loaded chat message where `from === "github"` before adding it to the visible `messages` array.

This means:
- The Foreman AI still receives all webhook events through its internal summary channel and acts on them normally.
- Foreman *responses* triggered by a webhook event (e.g. a `finalize_task` or `send_followup` decision) appear in chat as normal foreman messages.
- No raw `[github-event]` lines are ever shown to the human operator.

## Actionable events

Only events that pass `_should_dispatch_to_foreman()` wake the Foreman AI:

| Event | Condition |
|-------|-----------|
| `pull_request` | Matching task found; bot senders skipped unless CI-related |
| `pull_request_review` | Matching task found |
| `check_run` / `check_suite` | Matching task found; `completed` status with conclusion other than `neutral`/`skipped` |
| `status` | Matching task found |
| `issues` | `labeled`, `opened`, or `reopened` with `ps:ready`, `ps:needsPlan`, `ps:needsReview`, or a legacy `devReady` alias |

The same labels are searched by the periodic poller on the guild's primary repository.
Pickup skips issues assigned to someone else or already linked to a non-terminal task.
Task instructions follow the label: implementation, planning only, or review. Claiming
moves that phase to `ps:working`, `ps:planning`, or `ps:reviewing`, respectively.
Successful task finalization replaces the matching in-progress label with `ps:complete`,
`ps:planComplete`, or `ps:reviewComplete`. Cancellation removes the matching in-progress
label without adding a replacement. Other phases are preserved; failed tasks leave labels
unchanged. GitHub updates are best effort;
a label-update failure is logged without blocking task finalization.

Pending, neutral, or skipped check states are silently ignored.
