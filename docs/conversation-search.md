# Conversation search

`GET /api/guilds/{guild_id}/conversations?q=deployment+failure` searches conversation names and individual message bodies. Authentication and guild membership are required, just as for the unfiltered conversation list. Search applies the optional `status` filter before the 200-conversation cap and returns most-recently-active-first results with previews and participants. Search includes active, archived, and closed conversations unless filtered by status.

Without a search, the default list includes every active conversation plus the 200 most recently updated inactive conversations, sorted together by update time. A `status=active` list includes every active conversation. Explicit `status=archived` and `status=closed` lists retain the 200-conversation cap. This prevents newer history from hiding older active work in the sidebar's local filters. Open conversation tabs fetch their own metadata and history by ID, including conversations outside the recent list.

## Indexing decision (#1531)

Use PostgreSQL full-text search with English stemming and GIN expression indexes on conversation names and linked message content. PostgreSQL maintains these indexes on inserts, edits, and renames; building them also indexes existing rows. Concurrent index creation avoids blocking ongoing writes, but requires extra disk space and database work during deployment.

The existing `q` API is reused so current clients receive indexed search without a second endpoint. Queries use `plainto_tsquery`: words are ANDed within a name or a single message, case-insensitively, with English stemming and stop-word removal. Punctuation is not search syntax. Blank queries list conversations normally; nonblank queries containing only stop words or punctuation return no matches. Unlike the previous substring scan, partial words do not match, and punctuation such as `%` and `_` is not matched literally. Results are conversations, not individual message hits, and duplicate message matches do not duplicate conversations.

pgvector is deferred: semantic search needs an embedding model/provider, generation and retry handling, an existing-message backfill, and model/version lifecycle management. None is needed for the core keyword-search use case. No extensions, external API calls, or new dependencies are required for FTS.
