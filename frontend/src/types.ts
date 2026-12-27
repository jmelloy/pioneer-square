export type AgentState = 'idle' | 'thinking' | 'working' | 'busy' | 'error' | 'offline'

export type AgentActivity =
  'reading' | 'editing' | 'running' | 'searching' | 'fetching' | 'thinking' | 'planning'

export type AgentType = 'foreman' | 'worker' | string

export interface LogDetail {
  toolType?:
    'tool_use' | 'tool_result' | 'thinking' | 'claude_json' | 'pi_json' | 'assistant_message'
  name?: string
  input?: Record<string, unknown> | string
  output?: string
  fullText?: string
  summary?: string
  [key: string]: unknown
}

// Semantic type of a terminal-output line, set by the producer (worker) so the
// frontend can style logs without parsing text prefixes. Keep in sync with the
// LEVEL_* constants in worker/pioneer_worker/worker.py.
//   info     — default agent/Claude output (rendered as markdown)
//   worker   — worker-level status / lifecycle line
//   auth     — Claude login / credential flow
//   claude   — Claude runner framing (start / exit / stderr)
//   thinking — extended-thinking text
export type LogLevel = 'info' | 'worker' | 'auth' | 'claude' | 'thinking'

export interface LogEntry {
  line: string
  timestamp: string
  detail?: LogDetail | null
  level?: LogLevel | null
}

export interface Agent {
  id: string
  name: string
  type: AgentType
  workerId: string | null
  workerName?: string
  workerAvatarId?: string | null
  state: AgentState
  activity?: AgentActivity | null
  // ID of the task this agent is currently executing (set when state is
  // working/thinking/busy/error, null when idle/offline). Source of truth for
  // mapping a task row to its agent on the factory floor.
  taskId?: string | null
  logs: LogEntry[]
  joinedAt: string
}

export interface Worker {
  id: string
  name: string
  avatarId?: string | null
  state: AgentState
}

export type TaskState =
  | 'pending'
  | 'planning'
  | 'working'
  | 'awaiting-review'
  | 'done'
  | 'failed'
  | 'followup'
  | 'cancelled'

// Root tasks (no worker, no branch/PR) are created once per GitHub issue with
// phase='issue'; plan/execute/review/followup tasks nest under them via
// parent_task_id. Keep in sync with FOREMAN_TOOLS in backend/foreman/tools_schema.py.
export type TaskPhase = 'issue' | 'plan' | 'execute' | 'review' | 'followup'
export type TaskType = 'standard' | 'interactive'

export interface Task {
  id: string
  name?: string
  description?: string
  phase?: TaskPhase
  task_type?: TaskType
  state: TaskState
  completion_reason?: 'pr_merged' | 'pr_closed_unmerged' | null
  worker_id?: string
  parent_task_id?: string | null
  conversation_id?: number | null
  conversation_ids?: number[] | null
  branch?: string
  pr_url?: string
  pr_state?: 'merged' | 'closed' | 'open'
  worktree_path?: string
  issue_number?: number | null
  // Conversation-filtered task list only; kept current by issue webhooks.
  issue_state?: string | null
  issue_title?: string | null
  issue_repo?: string | null
  created_at?: string
  finished_at?: string | null
}

export interface TaskTreeNode extends Task {
  children: TaskTreeNode[]
}

export interface ConversationGroupNode {
  id: number
  name: string | null
  status: 'active' | 'archived' | 'closed'
  created_at: string
  updated_at: string
  tasks: TaskTreeNode[]
}

export interface TaskTreeData {
  conversations: ConversationGroupNode[]
  ungrouped: TaskTreeNode[]
}

// Mirrors backend/routes/conversations.py ConversationOut (#1298 — the
// Conversations UI/API surface). name/status/discord_thread_id are the
// conversation's own lifecycle state — see the Conversation docstring in
// backend/models.py.
export type ConversationStatus = 'active' | 'archived' | 'closed'

export interface Conversation {
  id: number
  user_id: string | null
  // 'guild': the one shared conversation for guild-wide Foreman activity.
  kind?: 'user' | 'guild'
  discord_thread_id: string | null
  name: string | null
  status: ConversationStatus
  linked_issues?: Array<{ repo: string; issue_number: number }>
  created_at: string
  updated_at: string
  // List endpoint only: latest plain chat message and distinct senders.
  preview?: string | null
  participants?: string[]
  // List endpoint only: unfinished task trees, as in /tasks/tree.
  tasks?: TaskTreeNode[]
}

export interface Guild {
  id: string
  can_start_interactive?: boolean
  name?: string
  primary_repo?: string | null
  // Shared Projects browsing list; null/absent = never saved for this guild.
  browse_repos?: string[] | null
  // GitHub Projects linked to this guild (shown in the Projects tab).
  browse_projects?: GitHubProject[] | null
  github_app_installation_id?: string | null
  github_app_installation_ids?: string[] | null
  agents?: Array<{
    id: string
    name: string
    type: string
    worker_id?: string | null
    worker_name?: string | null
    worker_avatar_id?: string | null
    state: AgentState
    current_task_id?: string | null
    joined_at?: string
  }>
  messages?: ChatMessage[]
  created_at?: string
  agent_count?: number
}

export interface ChatMessage {
  type: string
  from: string
  to?: string
  content: string
  prUrl?: string | null
  createdAt?: string
  created_at?: string
  role?: 'tool_use' | 'tool_result' | string
  toolId?: string
  toolName?: string
  toolInput?: Record<string, unknown>
  isError?: boolean
  from_agent?: string
  // Origin of the message: "web", "discord", "api". Missing/undefined means "web".
  source?: string
  // Set on Foreman messages that concern a specific task (issue #1200:
  // task_id is metadata on the run's conversation, not a separate Foreman
  // context). When present, the chat pane badges the line with that task.
  taskId?: string | null
  // The Conversation (#1298) this message belongs to, when resolvable. Lets
  // ConversationDetailPanel filter the shared message stream down to one
  // conversation's own history.
  conversationId?: number | null
  // Display name/avatar: user identity for web/API/Discord messages;
  // producing app or comment/review author for GitHub activity.
  authorName?: string | null
  authorAvatar?: string | null
  detail?: LogDetail | null
  level?: LogLevel | null
  [key: string]: unknown
}

export interface AuthUser {
  id?: string | null
  login: string
  name?: string
  avatar_url?: string
}

export interface GitHubLabel {
  id: number
  name: string
  color: string
}

export interface GitHubIssue {
  id: number
  number: number
  title: string
  state: string
  labels: GitHubLabel[]
  created_at: string
  url?: string
  html_url?: string
  pull_request?: { merged_at?: string | null }
  draft?: boolean
  // GitHub's Projects status field, or a plain name from the board cache.
  status?: string | { name?: string } | null
  sub_issues_summary?: { total: number; completed: number; percent_completed: number }
  parent_issue_url?: string | null
  updated_at?: string | null
  assignees?: { login: string }[]
  priority?: string | null
  depends_on?: { number: number; repo: string; html_url: string }[]
  repo: string
  [key: string]: unknown
}

export interface GitHubProject {
  id: string
  name: string
  url: string
  owner: string
  // Where it was listed: user, org, or repo (classic REST); v2 = Projects v2 (user/org).
  kind: 'user' | 'org' | 'repo' | 'v2'
}

export interface GitHubRepo {
  installation_id?: string | null
  full_name: string
  language?: string
  [key: string]: unknown
}

// ── WebSocket protocol ──────────────────────────────────────────────
// Discriminated unions for the messages we actually inspect. Variants
// declare only the fields we read. Keep in sync with backend/ws_types.py —
// `WS_INBOUND_FIELDS` below is checked against a generated snapshot of that
// file by frontend/src/generated/ws-protocol.spec.ts, so a phantom field (one
// declared here but never sent) or a stale type fails that test instead of
// silently drifting.

export interface ChatWS extends ChatMessage {
  type: 'chat'
}

export interface GuildUpdatedWS {
  type: 'guild-updated'
  id: string
  name?: string
}

export interface AgentJoinedWS {
  type: 'agent-joined'
  agentId: string
  agentName?: string
  agentType?: string
  workerId?: string | null
  workerName?: string
  workerAvatarId?: string | null
  state?: AgentState
  joinedAt?: string
}

export interface WorkerStateWS {
  type: 'worker-state'
  workerId: string
  state: string
  name?: string | null
  avatarId?: string | null
}

export interface AgentStateWS {
  type: 'agent-state'
  agentId: string
  workerId?: string | null
  taskId?: string | null
  state: AgentState
  activity?: AgentActivity | null
}

export interface TerminalOutputWS {
  type: 'terminal-output'
  agentId?: string
  workerId?: string
  taskId?: string
  line: string
  timestamp?: string
  detail?: LogDetail | null
  level?: LogLevel | null
}

export interface TaskCreatedWS {
  type: 'task-created'
  taskId: string
  name?: string
  description?: string
  phase?: TaskPhase
  taskType?: TaskType
  state: TaskState
  createdAt?: string
  conversationId?: number | null
}

export interface TaskAssignedWS {
  type: 'task-assigned'
  taskId: string
  workerId: string
  name?: string
  description?: string
  tool?: string
  taskType?: TaskType
  targetAgentId?: string | null
  model?: string | null
  provider?: string | null
  phase?: TaskPhase
  parentTaskId?: string | null
  conversationId?: number | null
}

export interface TaskUpdateWS {
  type: 'task-update'
  taskId: string
  state?: TaskState
  // Set (to a real id, or null) when a rejected/unassigned task is returned
  // to pending — see handle_task_rejected in backend/ws_handlers.py. Without
  // this the frontend row keeps showing the worker that just gave it back.
  workerId?: string | null
  branch?: string
  prUrl?: string
  worktreePath?: string
  finishedAt?: string | null
  completionReason?: Task['completion_reason']
}

export interface TaskCompleteWS {
  type: 'task-complete'
  taskId: string
  workerId?: string
  agentId?: string | null
  branch?: string
  prUrl?: string | null
}

export interface TaskFollowupDoneWS {
  type: 'task-followup-done'
  taskId: string
  agentId?: string | null
}

export interface NeedsInputWS {
  type: 'needs-input'
  workerId: string
  description?: string
}

export interface ForemanPollStatusWS {
  type: 'foreman-poll-status'
  nextCheckIn?: number
}

export interface ClaudeUsageWS {
  type: 'claude-usage'
  taskId: string | null
  workerId?: string | null
  sessionId?: string | null
  /** Tool runner that produced this usage (e.g. "claude", "pi", "codex"). */
  tool?: string | null
  model?: string | null
  repo?: string | null
  reporter?: string | null
  apiCalls: number
  summedInputTokens: number
  summedOutputTokens: number
  summedCacheReadTokens: number
  summedCacheCreationTokens: number
  reportedInputTokens?: number | null
  reportedOutputTokens?: number | null
  reportedCacheReadTokens?: number | null
  reportedCacheCreationTokens?: number | null
  costUsd?: number | null
  numTurns?: number | null
  stopReason?: string | null
}

// A Conversation was created/updated (#1298, replacing thread-created/updated).
export interface ConversationCreatedWS {
  type: 'conversation-created'
  conversationId: number
  userId?: string | null
  name?: string | null
  status?: ConversationStatus
  createdAt?: string
  kind?: 'user' | 'guild'
}

export interface ConversationUpdatedWS {
  type: 'conversation-updated'
  conversationId: number
  name?: string | null
  status?: ConversationStatus
  discordThreadId?: string | null
}

export type WSInbound =
  | ChatWS
  | GuildUpdatedWS
  | AgentJoinedWS
  | AgentStateWS
  | WorkerStateWS
  | TerminalOutputWS
  | TaskCreatedWS
  | TaskAssignedWS
  | TaskUpdateWS
  | TaskCompleteWS
  | TaskFollowupDoneWS
  | NeedsInputWS
  | ForemanPollStatusWS
  | ClaudeUsageWS
  | ConversationCreatedWS
  | ConversationUpdatedWS

// Fallback for inbound types no store has modeled yet. Deliberately NOT
// unioned into `WSInbound` — merging a bare `{ type: string }` member into a
// discriminated union defeats literal narrowing for every other member
// (every `data.type === 'x'` check would keep this member too, since a plain
// `string` overlaps every literal, collapsing typed field access back to
// `unknown`). Instead this only appears in `WSFrame`, the raw parse-boundary
// type — see `isKnownWSInbound` in stores/guild.ts.
export interface UnknownWS {
  type: string
  [key: string]: unknown
}

// Everything a WS frame might parse to: a modeled `WSInbound` variant, or an
// untyped catch-all for one we haven't modeled. `JSON.parse` a raw frame into
// this, then narrow to `WSInbound` with `isKnownWSInbound` before handing it
// to stores — that keeps `WSInbound` itself precisely typed everywhere else.
export type WSFrame = WSInbound | UnknownWS

// Runtime mirror of every WSInbound variant's field set, keyed by `type`.
// This is the single source of truth two things are derived from:
//   - `Object.keys(WS_INBOUND_FIELDS)` is this frontend's equivalent of the
//     backend's derived `KNOWN_INBOUND_TYPES` (ws_types.py) — see
//     `isKnownWSInbound` in stores/guild.ts.
//   - the frontend/backend protocol parity test
//     (frontend/src/generated/ws-protocol.spec.ts) diffs these field lists
//     against a snapshot generated from ws_types.py, so a field declared here
//     but never actually sent by the backend (a "phantom" field) fails CI
//     instead of silently drifting — this is exactly how `TaskCompleteWS
//     .agentId` and `TaskFollowupDoneWS.agentId` went stale for one release.
// `{ [K in WSInbound['type']]: ... }` makes this a compile-time exhaustiveness
// check too: adding/removing a WSInbound variant without updating this object
// fails to compile.
export const WS_INBOUND_FIELDS: { [K in WSInbound['type']]: readonly string[] } = {
  chat: [
    'from',
    'to',
    'content',
    'createdAt',
    'userId',
    'role',
    'toolId',
    'toolName',
    'toolInput',
    'toolOutput',
    'isError',
    'source',
    'taskId',
    'conversationId',
    'authorName',
    'authorAvatar',
    'detail',
    'level',
  ],
  'guild-updated': ['id', 'name'],
  'agent-joined': [
    'agentId',
    'agentName',
    'agentType',
    'workerId',
    'workerName',
    'workerAvatarId',
    'state',
    'joinedAt',
  ],
  'agent-state': ['agentId', 'workerId', 'taskId', 'state', 'activity'],
  'worker-state': ['workerId', 'state', 'name', 'avatarId'],
  'terminal-output': ['agentId', 'workerId', 'taskId', 'line', 'timestamp', 'detail', 'level'],
  'task-created': ['taskId', 'name', 'description', 'phase', 'taskType', 'state', 'createdAt'],
  'task-assigned': [
    'taskId',
    'workerId',
    'name',
    'description',
    'tool',
    'taskType',
    'targetAgentId',
    'model',
    'provider',
    'phase',
    'parentTaskId',
  ],
  'task-update': [
    'taskId',
    'state',
    'workerId',
    'branch',
    'prUrl',
    'worktreePath',
    'finishedAt',
    'completionReason',
  ],
  'task-complete': ['taskId', 'workerId', 'agentId', 'branch', 'prUrl'],
  'task-followup-done': ['taskId', 'agentId'],
  'needs-input': ['workerId', 'description'],
  'foreman-poll-status': ['nextCheckIn'],
  'claude-usage': [
    'taskId',
    'workerId',
    'sessionId',
    'tool',
    'model',
    'repo',
    'reporter',
    'apiCalls',
    'summedInputTokens',
    'summedOutputTokens',
    'summedCacheReadTokens',
    'summedCacheCreationTokens',
    'reportedInputTokens',
    'reportedOutputTokens',
    'reportedCacheReadTokens',
    'reportedCacheCreationTokens',
    'costUsd',
    'numTurns',
    'stopReason',
  ],
  'conversation-created': ['conversationId', 'userId', 'name', 'status', 'createdAt', 'kind'],
  'conversation-updated': ['conversationId', 'name', 'status', 'discordThreadId'],
}

// Outbound: producer-side; we accept any object with a `type`.
export interface WSOutbound {
  type: string
  [key: string]: unknown
}
