# Conversation timeline retrieval

Paginated for [#1861](https://github.com/jmelloy/pioneer-square/issues/1861).

## API

`GET /api/guilds/{guild_id}/conversations/{conversation_id}/messages` returns:

```json
{"messages": [], "has_previous": false}
```

The `messages` array contains the selected Message rows merged with visible TaskLogs,
oldest first. The conversation metadata endpoint is unchanged.

| Parameter | Meaning |
|-----------|---------|
| `limit` | Number of Message rows to select, default 50, minimum 1, maximum 100. |
| `since` | Exclusive lower timestamp bound on both Messages and TaskLogs. |
| `before` | Exclusive upper timestamp bound on both sources, unless paired with `before_id`. |
| `before_id` | Bare Message ULID paired with `before`; selects Messages strictly before the `(created_at, id)` pair. TaskLogs include the `before` instant in this mode. |

- Date bounds require ISO 8601 timestamps with a timezone (`Z` or numeric offset).
  Invalid dates, timezone-naive dates, invalid limits, invalid ULIDs, and `before_id`
  without `before` return HTTP 422. Log IDs (`log:<ULID>`) are not Message cursors.
- Equivalent offsets identify the same instant. Encode query parameters with
  `URLSearchParams`/`URLQueryItem`, especially the `+` in positive offsets.
- Filtering and returned timestamps retain PostgreSQL microsecond precision.
  Cache the exact returned timestamp string, not a millisecond-rounded date.
- At equal timestamps, TaskLogs precede Messages, then each source sorts by its
  native ULID. TaskLog payload IDs use `log:<ULID>`; Message IDs are bare ULIDs.
- `has_previous` means **more matching Message rows** exist before this page,
  respecting `since` and the upper cursor. It is not based on the merged array length.
  Empty windows return `{"messages": [], "has_previous": false}`.

## Log windows and limits

Messages are fetched newest first by `(created_at DESC, id DESC)`, taking `limit + 1`
rows to determine `has_previous`, then trimming the extra row. Whenever the selected
Message page is nonempty, the TaskLog query also requires `timestamp >=` the oldest
selected Message's exact timestamp, including on final pages (`has_previous: false`).
This lower boundary is inclusive so tied logs are not lost. Explicit `since` and upper
bounds still apply to logs. Pre-message output remains available through task-log paging.

A log-only conversation/window has no Message timestamp to supply that lower bound.
It returns all visible logs matching the explicit date bounds, with `has_previous: false`;
this fallback is not message-window-bounded. **The limit bounds Message count, not log
count or response size**; busy windows and log-only histories can return more than
`limit` entries. No arbitrary log-count cap is applied.

## Client workflow

Vue and iOS initially load 50 Messages and their log window, without date bounds.
The iOS last-hour initial filter was removed in `e89ef67f` (#1861); investigation
of #1900 confirmed that initial requests omit both `since` and `limit`, using the
server default. `ConversationPaginationChecks.swift` covers inactive conversations
and a full initial page without requiring **Show more**.
Their main timelines show **Load earlier** when `has_previous` is true and request
100 Messages per older page. Context Files maintains a separate initial 50-Message
window with a manual **Load earlier files** action requesting 100 per page; it does
not automatically drain older history. Reconnect catch-up automatically drains the
missed gap as described below.

To load older history, take the earliest **Message** in the returned array (skip
`log:` IDs) and pass its exact `created_at` and `id` as `before` and `before_id`.
Continue while `has_previous` is true. Do not use the first merged entry as the
cursor: it may be a TaskLog. Timestamp-only `before` deliberately excludes all rows
at that instant and cannot safely traverse Message timestamp ties.

Logs at page boundaries overlap: both the newer page's inclusive lower log bound
and the older page's paired upper bound include the boundary instant. Merge/deduplicate
all pages and live events by payload `id`. Do not deduplicate by text or timestamp.

For reconnect catch-up, request `since` using the exact last successful REST
high-water timestamp. If `has_previous` is true, retain that fixed `since` and page
backward with the Message `before`/`before_id` cursor until the gap is exhausted.
Only then advance the high-water timestamp to the latest entry from this catch-up;
an empty result leaves it unchanged. Do not advance it from live events, which could
skip an offline gap. Reload latest history on WebSocket connection as needed and
merge with cached/live history. Loading all history now requires following pages,
not merely omitting `since`.

`since` is exclusive: entries exactly at the lower boundary are not replayed. This
is an event-time filter, not an insertion-order delivery guarantee. A log inserted
later with an older or identical timestamp will not appear in a strict resume;
clients needing overlap can request an earlier instant and deduplicate, or reload
history. Task-log viewer/export endpoints retain their insertion-ID paging for
full-log traversal and late/out-of-order logs.

## Web task-log inset experiment (#1872)

The web conversation detail view groups worker activity by its existing `taskId` into
one labelled inset per task. Ordinary replies, Foreman tool calls, and GitHub checks
remain conversation entries. Worker events without a task ID retain their legacy
inline rendering; the client does not guess an association. No API or schema change
is needed: fetched TaskLogs and live worker events already include the task ID.

Each inset stays at its task's first loaded log position. Later output is collected
inside it, so cross-task log chronology is deliberately no longer represented by the
outer timeline. Within each task, log ordering, tool compaction, Pi widgets, detail
expansion, links, and the task-view action are retained.

The log viewport is capped at 320px and can receive keyboard focus. Scroll chaining
is contained inside the inset; scrolling elsewhere still scrolls the conversation.
Each inset follows updates only when within 48px of its bottom, preserving the
position of someone reading earlier output. The conversation's own follow-bottom
behavior remains unchanged. Earlier-page loads preserve the viewport offset of a
visible conversation entry, since moving a capped inset above an existing reply can
change that reply's position without increasing total scroll height. With no visible
conversation entry, pagination falls back to compensating for total height growth.
Taskless worker messages retain continuation headers and spacing across adjacent
non-inset entries.

Insets display only the conversation's loaded log window, not a separate full-task
fetch. Loading earlier activity can prepend older logs to an existing inset or move
its first occurrence earlier in the timeline. Full log paging remains available in
the task viewer. This experiment does not change retention or reduce rendered log
count; large histories are not virtualized.

Coverage: `ConversationDetailPanel.spec.ts` and `TaskLogInset.spec.ts` cover grouping,
live updates, task isolation, existing rich log rendering, independent follow-bottom,
and conversation scroll preservation when pagination relocates an existing capped
inset above a visible reply, plus taskless-worker continuation. Browser wheel/touch
behavior still needs a
manual check on real devices.

## Retrieval and safety

`backend/routes/conversations.py::list_conversation_messages` bounds Messages in SQL,
then queries the applicable visible TaskLog time window and chronologically merges
the two sources. No per-task or global TaskLog count cap is applied.

Task logs remain guild-scoped and belong to their earliest conversation binding
(`created_at`, then `conversation_id`); archived bindings still count. Hidden and
blank logs stay hidden. Legacy Message mirrors and their TaskLogs remain separate
entries; pagination does not suppress, delete, or rewrite historical rows. Existing
inline-image externalization during serialization is unchanged.

The `(task_id, timestamp, id)` index introduced in migration `20261225_000000`
supports log time-window reads. `(conversation_id, created_at, id)` supports Message
paging; `(task_id, id)` remains for log replay. No schema migration is needed.

Coverage: `backend/tests/test_conversation_activity.py`,
`backend/tests/test_task_log_timeline_index.py`, backend conversation/artifact/cleanup
response consumers, frontend conversation store/detail tests, and iOS workspace checks.
