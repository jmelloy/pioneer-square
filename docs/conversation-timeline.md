# Conversation timeline retrieval

Implemented for [#1836](https://github.com/jmelloy/pioneer-square/issues/1836).

## API

`GET /api/guilds/{guild_id}/conversations/{conversation_id}/messages` accepts
an optional `since` timestamp. It returns **all** visible entries strictly newer
than that instant, oldest first. Omitting `since` returns full history. There is
no last-N limit or ID pagination; `before_id` is no longer supported.
The conversation metadata endpoint is unchanged.

```text
/api/guilds/myguild/conversations/42/messages?since=2026-01-01T12%3A00%3A00.123456Z
```

- Use an ISO 8601 timestamp with a timezone (`Z` or a numeric offset).
  Invalid timestamps and timestamps without a timezone return HTTP 422.
- Equivalent offsets identify the same instant. Encode query parameters with
  `URLSearchParams`/`URLQueryItem`, especially the `+` in positive offsets.
- Filtering and returned timestamps retain PostgreSQL microsecond precision.
  Cache the exact returned timestamp string, not a millisecond-rounded date.
- At equal timestamps, TaskLogs precede Messages, then each source sorts by its
  native numeric ID. TaskLog payload IDs remain negative; Message IDs are positive.
- The response is a JSON array, not a cursor envelope. A time window is not
  silently truncated, including when more than 100 entries share a timestamp.

## Client workflow

Web and iOS initially request `since` one hour ago. Their full-history action omits
`since`. After a successful read, clients can resume from the final entry's exact
`created_at`/`createdAt` string. An empty response leaves the previous lower bound
unchanged. The web detail panel refreshes on WebSocket connection and merges the
result with cached history and live messages. Resume from the last REST response,
not a newly received live event, so live delivery cannot skip an offline gap.

`since` is exclusive: entries exactly at the boundary are not replayed. This is
an event-time filter, not an insertion-order delivery guarantee. A log inserted
later with an older or identical timestamp will not appear in a strict resume;
clients needing overlap can request an earlier instant and deduplicate, or reload
full history. Task-log viewer/export endpoints retain their insertion-ID paging
for full-log traversal and late/out-of-order logs.

## Retrieval and safety

`backend/routes/conversations.py::list_conversation_messages` filters Messages by
`created_at > since` and visible TaskLogs by `timestamp > since`, then merges them
in chronological order. The previous per-task LATERAL top-100 reads, global top-100
sort and signed-ID cursor lookups are removed.

Task logs remain guild-scoped and belong to their earliest conversation binding
(`created_at`, then `conversation_id`); archived bindings still count. Hidden and
blank logs stay hidden. Legacy worker Message mirrors suppress sender/task/time
matches, regardless of text; API mirrors suppress exact `Artifact: ` lines.
No historical rows are deleted or rewritten by this redesign.

The `(task_id, timestamp, id)` index introduced in migration `20261225_000000`
remains useful for timestamp-window reads. `(task_id, id)` remains for replay.
No schema migration is needed. Narrow windows bound the returned data by time,
not count; full history and very busy windows can still return large responses.

Coverage: `backend/tests/test_conversation_activity.py`,
`backend/tests/test_task_log_timeline_index.py`, frontend conversation store/detail
panel tests, and `ios/PioneerSquare/Tests/WorkspaceChecks.swift`.
