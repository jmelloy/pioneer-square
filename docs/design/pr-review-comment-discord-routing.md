# Route PR review activity through the Discord bot — #1598

Status: proposed design; no runtime changes. Source revision: `703c793b0feccde043699daeb6f921117bcb4abb`.

## Findings

### 1. Webhook intake already supports both review events

Both the signed per-guild webhook and the GitHub App webhook reach `process_github_delivery`. The App allowlist includes `pull_request_review_comment` and `pull_request_review`. The shared processor resolves PR/task/conversation context, persists a `GithubEvent`, and rejects duplicate deliveries before notification side effects. No new webhook endpoint, subscription type, or database migration is needed for the proposed change.

Sources: [App intake](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/routes/github_app.py#L17-L28), [App dispatch](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/routes/github_app.py#L87-L159), [shared processing](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/routes/webhooks.py#L813-L1043).

GitHub uses two distinct payloads:

- `pull_request_review_comment/created`: inline comment or reply, in `payload.comment`.
- `pull_request_review/submitted`: submitted review, in `payload.review`, including approval, requested changes, or a comment-only review.

Both matter because the issue describes a submitted review as well as review comments. Foreman summaries already handle both, including inline file paths and comment excerpts: [summary branches](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/routes/webhooks.py#L610-L642).

### 2. The confirmed problem is routing/coverage, not a direct owner DM

Current flow:

```text
GitHub webhook -> process_github_delivery -> persisted event
  linked conversation:
    publish_activity -> conversation history + WebSocket
                     -> bot posts silently to Conversation.discord_thread_id
    legacy PR notification block is skipped
  no linked conversation:
    submitted review -> notify_event("pr-review") -> canonical PR/issue thread
    inline review comment -> NO corresponding Discord notification branch
```

Sources: [activity publication and Discord branching](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/routes/webhooks.py#L1126-L1267), [publish_activity](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/conversation_activity.py#L89-L175), [silent conversation mirror](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/discord_notifier.py#L817-L839).

I did **not** find a review-comment-to-owner-DM call in this path. `_get_guild_owner_github_login` gates explicit `pull_request/review_requested` work; owner-backed conversation creation is restricted to explicit review requests and ready-issue work. Ordinary review/comment activity cannot create a new conversation or fall back to the owner's latest chat. Existing task/conversation ownership can still attribute Foreman work to a human owner; that is not the same as selecting the Discord recipient or authenticating the sender.

Sources: [owner lookup and dispatch gate](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/routes/webhooks.py#L494-L539), [conversation association/creation](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/routes/webhooks.py#L889-L972), [Foreman dispatch](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/routes/webhooks.py#L1354-L1482).

Outbound Discord requests already authenticate as `Bot`, not as the owner. Changing a task's `user_id` or creating a synthetic bot user would not fix this routing problem. Native GitHub email/mobile notifications to the owner, if those are the reported notifications, are outside this application path and will not stop merely because the bot posts to Discord.

Source: [bot authentication](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/discord_notifier.py#L283-L309).

### 3. Existing thread infrastructure should be reused

There are two thread systems:

- **Conversation mirror:** conversation lifecycle creates a bot thread and stores `Conversation.discord_thread_id`. Activity only posts to that thread; a missing mirror does not fall back to an owner DM.
- **Canonical work-item thread:** `notify_event` first checks a task's conversation, then resolves PR coordinates through `_canonical_coords`. A PR linked to an issue shares that issue's thread; otherwise it uses the PR's thread. `DiscordThreadBinding` stores `subject_type="issue"`, `subject_key="repo#number"` for both issues and PRs. Existing threads are reused; first activity can create one with a starter message. The destination channel comes from the guild's `/join-channel` binding, then `DISCORD_CHANNEL_ID`.

Sources: [conversation mirror creation](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/discord/thread_mirror.py#L49-L123), [channel/thread lookup and creation](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/discord_notifier.py#L359-L561), [canonical coordinates](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/discord_notifier.py#L588-L670), [notification routing](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/discord_notifier.py#L1039-L1152).

Important: simply adding `notify_event(..., task_id=task_id)` for review comments is insufficient. The webhook skips that block for conversation-linked work, and the notifier itself also gives task conversations precedence.

### 4. Related formatting and notification gaps

`github_activity` reads `payload[event_type]` for submitted reviews, but the actual node is `payload.review`. Consequently, the conversation version omits review state, body, and URL. Inline comments correctly read `payload.comment`, but their activity text does not include the file/line context. The unlinked submitted-review embed includes the state and reviewer, but not the review body.

Source: [activity formatter](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/conversation_activity.py#L42-L86), [submitted-review embed](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/routes/webhooks.py#L1247-L1267).

Conversation activity is explicitly silent and blocks mentions. `mention_or_login` resolves linked GitHub accounts, but rendering a mention in an embed alone is not a sufficient notification contract. The recipient policy needs to distinguish thread delivery from a guaranteed push notification.

Sources: [conversation message flags](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/discord_notifier.py#L817-L839), [account lookup](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/discord_notifier.py#L994-L1036), [thread embed posting](https://github.com/jmelloy/pioneer-square/blob/703c793b0feccde043699daeb6f921117bcb4abb/backend/discord_notifier.py#L699-L724).

## Proposed behavior and implementation plan

**Recommendation:** deliver both review event types once, as the bot, to the existing canonical work-item thread. Preserve linked-issue consolidation: do not create a second PR-only thread when the PR already belongs to an issue thread.

1. **Confirm the routing contract before coding.** This deliberately makes review notifications an exception to current conversation-first Discord delivery. Keep conversation history and Foreman automation, but make the canonical PR/issue thread the Discord destination. If conversation-first is intended instead, accept the narrower fix: add missing unlinked inline comments and correct formatting; that will not move reviews out of existing conversation threads. Also confirm whether missing work-item threads should be lazily created. Recommended: reuse the normal `notify_event` create-on-first-use policy; never create a personal conversation for a review notification.
2. **Format review activity correctly in `conversation_activity.py`.** Select `review` or `comment` explicitly. Include reviewer, state where applicable, bounded body, file/line for inline comments, and the exact review/comment permalink. Reuse this content rather than duplicating formatters. Keep author attribution separate from the bot transport identity.
3. **Route both events independently of the conversation skip in `webhooks.py`.** For `pull_request_review/submitted` and `pull_request_review_comment/created`, persist/broadcast conversation activity as today, using the existing `publish_activity(mirror=False)` control to prevent a second Discord copy. Send one thread-aware review notification after the delivery deduplication guard. Replace, rather than retain, the old submitted-review notification branch. Do not treat `review_requested` as a submitted review.
4. **Add a narrow subject-thread routing choice in `discord_notifier.py`.** Reuse `notify_event` and its canonical coordinate, channel, thread, and bot HTTP helpers, but let these review notifications bypass `_notify_task_conversation`. Keep the default behavior unchanged for every other caller. Retain `task_id` for canonical issue linkage; dropping it to bypass conversation routing can choose the wrong thread. Use `kind="pr"`, repo, PR number, guild slug, and a stable PR-title thread name. On creation failure, recommend logging/skipping the review notification rather than redirecting it to a human or an unrelated flat channel; ensure this review-specific failure policy does not change other event callers.
5. **Define notification recipients safely.** Post reviews at normal priority, not with the activity stream's silent flag. Thread participants receive activity according to their Discord settings. If an explicit PR-author ping is required, resolve `pull_request.user.login` through the existing account-link helper and put only that resolved mention in top-level `content`, with `allowed_mentions` restricted to that ID. Skip a self-ping when author equals commenter. Do not mention the guild owner solely because of their role, auto-subscribe every guild member, or parse mentions from GitHub text. Unlinked authors remain plain GitHub identities; Discord delivery cannot guarantee their push notification. An owner who is also the PR author/thread participant can still legitimately receive a notification.
6. **Preserve existing automation and isolation.** Keep signature verification, delivery deduplication, guild-scoped conversation validation, event persistence, and Foreman follow-up dispatch unchanged. Check canonical thread ownership against the resolved guild/channel before posting: existing work-item binding keys are repo/number based, not guild-scoped, so multi-guild installation fanout must not select another guild's thread. If this check reveals that supporting multiple destinations requires a binding-schema change, handle that as an explicit follow-up/design decision rather than silently sharing a destination. No new dependency or generic notification framework is needed.

## Regression and acceptance checks

- Inline comment and reply reach the PR's existing canonical thread through bot authentication; body, file/line, author, and permalink survive.
- Submitted `commented`, `approved`, and `changes_requested` reviews include state/body/link; distinguish them from `review_requested`.
- A task/conversation-linked PR still gets exactly one Discord review post in the chosen work-item thread; conversation history remains available and no personal mirror copy is sent.
- A linked issue and PR reuse one thread; an unlinked PR uses its own thread. A missing thread follows the agreed creation policy; archived/deleted threads, missing bot configuration, and Discord failures do not cause a personal or cross-guild fallback.
- Same delivery ID causes no second post. Different inline comments in one review are not incorrectly deduplicated as the same event.
- Author differs from guild owner: owner is not selected as recipient. Linked/unlinked accounts, self-comments, and malicious `@everyone`/role/user mention text obey the recipient policy.
- Existing `review_requested` cooldown/owner matching, other PR lifecycle notifications, and Foreman follow-ups remain unchanged. GitHub App and per-guild transports both exercise the shared path.

Extend existing suites: `backend/tests/test_github_webhooks_phase2.py`, `test_github_app_webhooks.py`, `test_conversation_activity.py`, `test_conversation_execution_scope.py`, and `test_discord_notifier.py`. Update `docs/discord.md` with the accepted destination, missing-thread, and mention policies. No frontend, worker, or configuration changes are proposed.

## Verification performed

- Read the shared processor, both transports, activity publisher/formatter, bot notification routing, thread creation, and relevant tests.
- Ran focused existing tests across webhook summaries, author identity, canonical linked-issue routing, and normal-priority notification flags: **14 passed, 222 deselected**. One existing Starlette/httpx deprecation warning.
- Ran a formatter-only assertion with a placeholder `DATABASE_URL` (no connection): confirmed submitted reviews currently omit their state/body/link. The initial standalone import required `DATABASE_URL`; rerunning with the placeholder succeeded.
- Did not run the full PostgreSQL-backed suite, send live Discord messages, or inspect deployed logs/GitHub notification settings. Direct owner delivery remains unverified; request one example message/delivery ID to distinguish native GitHub notifications from application conversation routing.
