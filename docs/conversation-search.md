# Conversation search

`GET /api/guilds/{guild_id}/conversations?q=deployment+failure` searches conversation names, individual message bodies, and conversation-visible worker task-log lines. Authentication and guild membership are required, just as for the unfiltered conversation list. Search applies the optional filters before pagination (or the legacy 200-conversation cap) and returns most-recently-active-first results with previews and participants. Search includes active, archived, and closed conversations unless filtered by status.

Without a search, the default list includes every active conversation plus the 200 most recently updated inactive conversations, sorted together by update time. A `status=active` list includes every active conversation. Explicit `status=archived` and `status=closed` lists retain the 200-conversation cap. This prevents newer history from hiding older active work in the sidebar's local filters. Open conversation tabs fetch their own metadata and history by ID, including conversations outside the recent list.

## Filters and Load more

- `updated_since`: optional timezone-aware ISO 8601 datetime (for example `2026-01-01T00:00:00Z`); includes conversations whose `updated_at` is at or after that instant. Naive datetimes are rejected. Omit for all time.
- `limit`: optional page size, 1–200. When supplied, `status`, `q`, and `updated_since` apply before pagination, replacing the legacy active/history caps.
- `offset`: nonnegative number of matching conversations to skip, default `0`. Used only with an explicit `limit`.

Pages sort by `updated_at DESC, id DESC`, including deterministic timestamp ties. Load more repeats the same filters and limit with the offset increased by the number already loaded. Live updates between requests can still shift offset-based pages. Without `limit`, existing callers keep the legacy behavior described above; `updated_since` still filters their results.

The sidebar normally lists active conversations from any time. Its “Include archived” checkbox also includes both archived and closed conversations. Starting a search selects the last 7 days and includes archived conversations; users can refine those filters while searching. Clearing the search restores the previous browsing filters. The UI sends the time cutoff explicitly and uses Load more rather than a visible result-count limit. The API has no default time or status filter. These display defaults do not change archive or close lifecycle behavior.

## Indexing decision (#1531)

Use PostgreSQL full-text search with English stemming and GIN expression indexes on conversation names, linked message content, and task-log lines with a non-null task ID. Worker logs use their task's primary conversation; auth/internal levels and log projections already represented by a historical Message are excluded. PostgreSQL maintains these indexes on inserts, edits, and renames; building them also indexes existing rows. Concurrent index creation avoids blocking ongoing writes, but requires extra disk space and database work during deployment.

The existing `q` API is reused so current clients receive indexed search without a second endpoint. Queries use `plainto_tsquery`: words are ANDed within a name, single message, or single visible task-log line, case-insensitively, with English stemming and stop-word removal. Punctuation is not search syntax. Blank queries list conversations normally; nonblank queries containing only stop words or punctuation return no matches. Unlike the previous substring scan, partial words do not match, and punctuation such as `%` and `_` is not matched literally. Results are conversations, not individual message hits, and duplicate message matches do not duplicate conversations.

pgvector is deferred: semantic search needs an embedding model/provider, generation and retry handling, an existing-message backfill, and model/version lifecycle management. None is needed for the core keyword-search use case. No extensions, external API calls, or new dependencies are required for FTS.
