# Conversation naming and truncation investigation

Source snapshot: `f3ac5c3a` in `jmelloy/pioneer-square`. This is an investigation, not an implementation. Links below point to that snapshot so they also work in the exported report.

## Main findings

- There is one stored title field, `Conversation.name`. No separate short name, long title, or generated summary exists in the current conversation model/API.
- The usual initial name is whitespace-normalized input text, shortened **before storage** to 80 characters: the first 79 characters plus `…`. The full message remains separate from the title.
- Sidebar, conversation tabs, and conversation detail all display that same stored name. Sidebar names and conversation tabs currently wrap rather than use CSS ellipsis.
- The five-minute conversation maintenance sweep **does not rename conversations**. It archives bindings and archives/closes idle conversations. No periodic title-generation or title-renaming path was found in this checkout.

## 1. Storage, generation, and updates

### Model and transport

[`backend/models.py:296–336`](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/models.py#L296-L336) defines the `conversations` table with nullable `name: str`, status, timestamps, and Discord thread ID. The name has no declared 80-character model constraint. There is a PostgreSQL full-text index on `name`. The legacy `Thread` model immediately below is deprecated; it is not the current source of conversation names.

[`backend/routes/conversations.py:55–80`](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/routes/conversations.py#L55-L80) serializes `name` directly in `ConversationOut`. List/detail APIs do not derive a second title. Lifecycle WebSocket messages also send the stored name: [`backend/foreman/conversation_service.py:27–86`](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/foreman/conversation_service.py#L27-L86). The frontend [`conversations` store](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/stores/conversations.ts) preserves it without slicing. Related contracts are in [`frontend/src/types.ts`](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/types.ts#L117) and [`backend/ws_types.py`](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/ws_types.py#L428-L455).

### Initial-name paths

| Entry point | Naming behavior |
|---|---|
| Normal human input | `name_from_message()` collapses whitespace and limits the title to 80 characters. `get_or_create_active_conversation()` uses this for creation; when reusing a conversation, it only fills the name if it is `None`. `force_new=True` creates a separate conversation. See [service:125–203](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/foreman/conversation_service.py#L125-L203). |
| Browser top-level chat | Calls `ensure_conversation(..., content, force_new=True)` in [ws_handlers.py:554](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/ws_handlers.py#L554). |
| Discord top-level input | Uses the same helper and `force_new=True`; bound conversation replies instead reactivate their existing conversation. See [discord/router.py:1044–1058](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/discord/router.py#L1044-L1058). |
| GitHub webhook-created conversation | Constructs `Review PR #N`, or `owner/repo#N: <GitHub title>`, then passes it through `ensure_conversation()`, so the same 80-character cutoff applies. See [webhooks.py:959–968](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/routes/webhooks.py#L959-L968). |
| Issue-pane get-or-create endpoint | `POST /api/guilds/{guild_id}/issue-conversations` creates a name like `[owner/repo#N]` directly, without fetching the issue title. See [routes/conversations.py:88–123](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/routes/conversations.py#L88-L123). |
| Foreman task creation fallback | If no pinned conversation exists, `create_task` creates one from the task name, which is already sliced to 80 characters without an ellipsis. See [tools.py:1570–1585](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/foreman/tools.py#L1570-L1585). |
| Foreman assignment fallback | If a new task needs a conversation, uses the supplied task name or the first 60 characters of its description. See [tools.py:1952–1964](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/foreman/tools.py#L1952-L1964). |

`create_conversation()` itself accepts a name unchanged; the limits are caller-specific. No conversation-title LLM generation was found. Task names may be chosen by the Foreman, but that is not a conversation-title generation service.

### Explicit rename

`PATCH /api/guilds/{guild_id}/conversations/{conversation_id}` accepts `{ "name": "..." }`. It requires guild membership, resolves the conversation within that guild, then calls `rename_conversation()`. The request model has no declared minimum/maximum name length. See [routes/conversations.py:126–127, 183–198](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/routes/conversations.py#L183-L198).

[`rename_conversation():377–394`](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/foreman/conversation_service.py#L377-L394) stores the supplied string unchanged, updates `updated_at`, commits, broadcasts, and mirrors the rename to Discord. Thus manually renamed titles can exceed 80 characters. Its production caller found in this checkout is the PATCH route, not the maintenance sweep. No rename action or inline title editor was found in the inspected frontend components/store.

## 2. All frontend name display locations found

| Surface | Source | Current behavior |
|---|---|---|
| Sidebar conversation row, including search results | [ConversationListRow.vue:13–15, 150–155](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/components/sidebar/ConversationListRow.vue#L150-L155); parent [ConversationList.vue](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/components/sidebar/ConversationList.vue) | Displays `name || id`. Wraps anywhere. Tooltip contains the same stored name. No title ellipsis rule. |
| Main conversation tab | [MainView.vue:57](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/components/MainView.vue#L57), [298–310](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/components/MainView.vue#L298-L310) | Displays `name || id`, with the same tooltip. Conversation-specific CSS overrides generic tab ellipsis: maximum tab width `32ch`, normal whitespace, visible label overflow, wrapping anywhere. `32ch` is a width, not a string-length limit. |
| Conversation detail/view header | [ConversationDetailPanel.vue:8](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/components/ConversationDetailPanel.vue#L8), [613–620](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/components/ConversationDetailPanel.vue#L613-L620) | Displays `name || id`, with wrapping and no title-specific ellipsis/line clamp. Collapsing the header hides metadata/linked-task sections, not the title. |
| Issue detail's Foreman conversation selector | [IssueForemanPane.vue:18](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/components/IssueForemanPane.vue#L18), [251–255](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/components/IssueForemanPane.vue#L251-L255) | Displays `name || Conversation #id`. Single-line CSS ellipsis hides overflow visually; no full-name tooltip on the name span. |
| Guild chat's “View conversation” button | [ChatTab.vue:72–78](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/components/chat-pane/ChatTab.vue#L72-L78), [147–149](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/components/chat-pane/ChatTab.vue#L147-L149), [381–394](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/components/chat-pane/ChatTab.vue#L381-L394) | Looks up the name in the conversation store, falling back to `#id`. Single-line CSS ellipsis applies to the button; its tooltip includes the full stored name. |

There is no current short-versus-long data selection in these surfaces.

## 3. Truncation inventory and impact

1. **Stored initial title:** `name_from_message()` returns 79 characters plus `…` for normalized input longer than 80. This is the main reason a detail header can show an incomplete title even though its CSS wraps.
2. **Task-derived fallback titles:** task creation slices names to 80; assignment can derive a name from 60 description characters. These paths can also store an incomplete title.
3. **Discord mirror:** [thread_mirror.py:102–107](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/discord/thread_mirror.py#L102-L107) adds a conversation prefix when needed and slices creation names to 100 characters. [discord_notifier.py:732–734](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/discord_notifier.py#L732-L734) slices renamed thread names to 100. These transport limits do not shorten the database name.
4. **Visual clipping:** issue-pane selector and guild-chat conversation buttons use CSS ellipsis. Sidebar title and conversation tab/header do not currently do so.
5. **Not title truncation:** [list_conversations():378–390](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/routes/conversations.py#L378-L390) limits the latest Foreman reply preview to 200 characters with SQL `left()`. Sidebar preview/meta CSS also uses ellipsis. Neither changes `name`.

Changing CSS cannot recover a name suffix that was never stored in `Conversation.name`. The original input may still be available in conversation messages; recovering titles from it needs an explicit backfill policy, especially for manually renamed titles.

## 4. Periodic sweep: what it actually does

[`backend/main.py:401–405`](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/main.py#L401-L405) starts the tracked `conversation_maintenance_sweeper` task; shutdown cancels and awaits it.

[`backend/foreman/conversation_maintenance.py`](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/foreman/conversation_maintenance.py) sleeps 300 seconds before each pass and processes non-deleted guilds. It does not invoke the Foreman LLM.

- Archives inactive bindings only when their task is terminal, PR is closed/merged, or issue is closed. Unresolved resources/GitHub failures leave bindings active.
- Archives active conversations after the configured inactivity window when no live bindings remain. Default: four hours, configured by `THREAD_AUTO_ARCHIVE_AFTER_SECONDS`.
- Closes archived conversations after the longer configured inactivity window, again without live bindings. Default: 14 days, configured by `THREAD_AUTO_CLOSE_AFTER_SECONDS`.
- Calls `set_conversation_status()`, which broadcasts lifecycle changes and mirrors status to Discord. Reports archive/close counts to Discord only when something changed.

There is no title mutation, title-generation call, renamed counter, or call to `rename_conversation()` here. A deployed system that periodically renames conversations would need another revision or external caller; this checkout does not establish that behavior.

## 5. Recommended short/long-form approach

### Smallest complete change, if “short” means visually compact

1. Keep `name` as the canonical **full title**. Stop slicing message-derived names before storage; keep whitespace normalization. Review the task-derived fallback paths too so their limits are intentional rather than mistaken for full titles.
2. Sidebar and conversation tabs: apply single-line CSS ellipsis in their existing constrained layouts. Remove the conversation-tab wrapping override. Keep full-name tooltips and accessible text.
3. Detail header: keep its current full-name wrapping. No separate field is needed for visual shortening.
4. Keep Discord's 100-character limit at the Discord boundary, not in canonical storage. Choose whether the issue-pane selector and guild-chat button should follow the same compact-title policy; their current CSS already does.
5. Treat existing truncated titles separately: changing generation only fixes future names. Do not automatically overwrite manually renamed titles from first-message content.

This avoids a schema migration and duplicate title state.

### If “short” means a separately worded title

Keep `name` as the full title and add an optional `short_name`, falling back to `name` for older records. Generate both explicitly; use `short_name` in sidebar/tabs and `name` in the detail header and full-title tooltips. A second persisted field is justified only for independently authored/summarized text, not CSS clipping.

The complete change would reach the model/Alembic migration, all creation/rename paths, REST response/request contracts, lifecycle WS models and broadcasts, TypeScript WS validation/types, conversation store updates, sidebar/tab consumers, and fixtures/tests. Decide whether title search indexes both forms and which form Discord mirrors. Define how explicit manual renames affect the short name.

Do not add LLM renaming to the lifecycle sweep merely to implement short labels. If periodic semantic naming is a separate requirement, define eligibility, manual-name protection, failure handling, and activity semantics first. Current renaming updates `updated_at`, which can delay lifecycle cleanup and reorder conversations in the activity-sorted list.

## Verification and follow-up tests

- Searched production conversation model, service callers, routes, frontend name references/CSS, Discord mirroring, and maintenance startup/sweep code.
- Executed the actual `name_from_message` function extracted from its AST, without importing the backend: verified null/blank handling, whitespace normalization, 80-character preservation, and 81-character input becoming 79 characters plus `…`.
- Existing proof includes [ConversationDetailPanel.spec.ts:57–80](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/frontend/src/components/__tests__/ConversationDetailPanel.spec.ts#L57-L80), which checks full supplied-title rendering and switching conversations; [test_conversation_service.py](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/tests/test_conversation_service.py), [test_conversations_routes.py](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/tests/test_conversations_routes.py), and [test_conversation_maintenance.py](https://github.com/jmelloy/pioneer-square/blob/f3ac5c3a/backend/tests/test_conversation_maintenance.py) cover rename/lifecycle paths.
- Implementation should add generation boundary tests, full-title REST/WS round-trip coverage, short-label/full-header assertions, and browser layout checks at narrow widths. Two independently stored names would also need fallback/manual-rename/search tests.

Not checked: deployed data/configuration, runtime browser layout, external API callers, or other branches/history. No application code changed; full test suites were not run.
