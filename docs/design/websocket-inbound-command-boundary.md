# WebSocket inbound command boundary — #1612

Status: proposed technical plan; no implementation or tests changed.
Issue: https://github.com/jmelloy/pioneer-square/issues/1612
Source revision: `5ce48f1e27248ac21e368010c18f66a19a142d6c`.

## Decision

Remove the generic inbound broadcast in `backend/ws_handlers.py::dispatch`.
Only an explicitly registered, validated, sender-authorized inbound message may
reach a handler. Never infer inbound permission from an outbound model or from
the fact that a connection is open. Keep the three explicit WebRTC handlers.

Ship the direction-boundary fix promptly. Treat sender authorization as a distinct
required security workstream, with its bootstrap/authentication decisions below;
do not describe fallback removal alone as complete authorization enforcement.
This is a proposal, not an accepted behavior specification. No repository-designated
specification index was found in the guidance inspected; this document follows the
existing `docs/design/` convention without creating a new specification layout.

## Current routing and root cause

1. `backend/routes/websocket.py:77–136` accepts the socket, adds it to the guild's
   connection list, optionally resolves a browser token, receives JSON, calls
   `_touch_agent`, and calls `ws_handlers.dispatch`.
2. `backend/ws_handlers.py:1249–1298` looks up `data['type']` in `HANDLERS`.
   Registered types are parsed through `parse_inbound_message` and malformed
   messages are dropped. **Unregistered types instead call
   `broadcast(ctx.guild_id, data)` before any model validation.**
3. `backend/events.py:69–89` serializes that dictionary to every guild connection,
   including the sender when no exclusion is supplied. It has no provenance or
   direction check; it is correctly a transport helper, not an ingress policy.
4. `worker/pioneer_worker/worker.py::Worker._listen` interprets messages on that
   socket as backend instructions. Matching a `workerId` is a destination filter,
   not authorization. The fallback makes a client-origin frame indistinguishable
   from a backend-origin command.

The protocol already has separate inbound/outbound unions in
`backend/ws_types.py:550–644`. `HANDLERS == KNOWN_INBOUND_TYPES` is tested in
`backend/tests/test_ws_protocol_parity.py`, but this proves registry parity only.
It does not exercise the fallback or authenticate senders.

### Concrete impact

| Client-supplied type | Worker behavior in `_listen` |
| --- | --- |
| `task-assigned` | Enqueues a new task for matching worker and a previously unseen task ID, subject to capacity checks. Accepted even before join completes. |
| `task-followup` | Enqueues follow-up instructions using task/branch/session metadata. |
| `worker-message` | Injects text into a running task. Also permitted before join completes. |
| `pi-ui-response` | Passes a response to an active Pi interaction. |
| `task-cancel` | Marks a task cancelled and can terminate its running subprocess. |
| `task-redirect` | Changes instructions for an active task. |
| `task-finalize` | Can trigger worktree cleanup when its existing safety conditions hold. |
| `worker-shutdown` | Initiates shutdown; omitting `workerId` targets every joined receiving worker. |

All these types have outbound models but no inbound handler. Other outbound-only
events can also be forged to observers; the problem is not limited to shutdown.
External proxies likewise consume `foreman-api-request` and `foreman-evicted`
(`foreman-proxy/pioneer_foreman/foreman.py:139–165`).
No live exploit or worker execution was attempted; these are source-based findings.

### Authentication is weaker than the issue's premise suggests

The endpoint does not require a valid token or check guild membership before
accepting/registering a socket. Worker connections normally have no browser token.
`handle_join` checks that a supplied worker ID belongs to the guild, then records
socket ownership; this is not proof that the peer possesses a worker credential.
An external proxy claims its seat using `agentType='foreman', external=true`.
`handle_foreman_api_response` checks the active proxy socket, but registration
itself is not credential-backed in this path.

Consequently, a role inferred from an incoming `agentType`, `workerId`, or `external`
flag must not be called a verified identity. Do not replace the fallback with a
client-declared role allowlist and claim this solves that wider problem.

## Proposed behavior

### 1. Close the forwarding hole

In `dispatch`:

- Reject a non-object frame or a missing, empty, or non-string `type` without
  invoking a handler or sending it to any connection. Guard before dictionary
  lookup: lists/dictionaries used as a type must not cause an unhashable-key error.
- For a string with no registered inbound handler, drop the frame. This covers
  server-only commands and future unknown types without a command denylist.
- Parse known inbound types once through the existing Pydantic adapter; retain
  malformed-message rejection. Then apply sender authorization and invoke only
  the matching handler.
- Remove the now-unused raw `broadcast` import and update the legacy-fallback
  documentation, including `handle_worker_pong`'s stale description.
- Keep sockets usable after a rejected frame. No new rejection wire type or
  protocol snapshot is needed. Record bounded metadata (guild, reason, truncated
  type); do not log full payloads, prompts, session tokens, or secret material.

Keep `handle_webrtc_signal` for `offer`, `answer`, and `ice-candidate`; it already
uses typed broadcasting with sender exclusion and preserves extension fields.
An embedded `type` inside signaling data is inert and must never be redispatched.
Do not replace the fallback with a smaller generic relay.

### 2. Enforce sender permissions, separately from message direction

The intended policy is explicit and deny-by-default:

| Sender capability | Allowed inbound types / checks |
| --- | --- |
| Bootstrap | `ping`; constrained `join` registration. A join request is not proof of role. |
| Authenticated guild browser | `chat`, `offer`, `answer`, `ice-candidate`; retain any documented browser join compatibility. Author identity comes from the session, not payload fields. |
| Registered worker socket | `worker-register`, `worker-disconnect`, `worker-pong`, `agent-state`, `terminal-output`, `task-update`, `task-rejected`, `task-complete`, `task-followup-done`, `needs-input`; permit worker chat only under its owned agent identity if required by the emission audit. |
| Active external proxy | `foreman-api-response`, `foreman-disconnect`; bind to the active proxy socket as well as its authenticated registration. |
| Any client, including workers/proxies | Never permit outbound-only commands as inbound messages. |

Reuse `WSContext.registered_worker_ids`, `joined_agents`, `agent_owners`, and
`foreman_connections` for live socket binding. Verify that worker IDs belong to
this socket and guild, agent IDs are owned by this socket and the relevant worker,
and task events concern a task assigned to that worker in this guild. A claimed
ID or a matching task row alone is insufficient. Account for multiple worker
slots per socket and replacement/eviction of old sockets.

Keep type-to-permission coverage checked against `KNOWN_INBOUND_TYPES`; adding a
new inbound type must require an explicit permission decision. Avoid new generic
policy frameworks or dependencies; use small checks alongside the existing registry.
Retain handler-specific checks for task lifecycle and proxy request correlation.

**Bootstrap decision required before claiming verified sender enforcement:** choose
how workers and external proxies prove their identity, and how browsers prove
guild membership. Audit/reuse existing credential issuance first; if no suitable
mechanism exists, design a short-lived, guild/role-bound credential and update
registration, reconnect, and provisioning callers in a separate reviewed change.
Do not silently require browser OAuth on workers or treat a public worker ID as a
secret. Do not break current tokenless workers in the emergency direction fix.
A socket-binding gate can improve ownership checks now, but its credential gap
must remain explicit until this work is complete.

### 3. Reject before side effects

`_touch_agent` currently mutates liveness and clears pending probes using payload
IDs before dispatch. Move that work behind validation and sender authorization
for the sender-gating change. For bootstrap join, touch only after successful
registration. Rejected/unknown frames must not refresh another worker's liveness.
Preserve the endpoint's per-frame transaction cleanup and disconnect handling.

## Files and compatibility

| File | Planned change |
| --- | --- |
| `backend/ws_handlers.py` | Mandatory direction fix, input guards, bounded rejection logging, docstring/import cleanup; subsequent explicit sender gates using socket context. |
| `backend/routes/websocket.py` | Guard JSON shape before `.get`; move liveness updates after authorized dispatch for sender hardening. Retain cancellation/rollback/cleanup behavior. |
| `backend/tests/test_ws_dispatch.py` (new) | Focused async dispatch tests with mocked handlers, transport, and DB; direction and malformed-envelope regressions. |
| `backend/tests/test_websocket_command_boundary.py` (new) | Multi-socket routing regressions using existing TestClient/Postgres fixture patterns; rejected commands never reach worker peers. |
| `backend/tests/test_ws_protocol_parity.py` | Preserve union/handler/snapshot invariants; add permission-policy completeness when the sender gate is introduced. |
| `backend/ws_types.py` | Reuse current inbound union; no need to add server-only types or change existing payloads for the direction fix. |
| `worker/pioneer_worker/worker.py`, worker tests | Compatibility audit of `_join`, `_send`, `_listen`, reconnect and multi-slot traffic; no command-consumer rewrite needed for direction enforcement. Add credential changes only in the separate authenticated-bootstrap design. |
| `foreman-proxy/pioneer_foreman/foreman.py`, proxy tests | Audit join/response/disconnect compatibility; credential work only with the bootstrap change. |
| `frontend/src/stores/guild.ts`, `agents.ts`, `frontend/src/types.ts` | Audit emitters, not a required runtime edit: current browser chat routes agent input through `chat`, and agent execution uses REST. `WSOutbound` accepting any string is not a security boundary. |

Backend command producers under `backend/routes/{workers,agents,tasks}.py`,
`backend/foreman/tools.py`, and `backend/task_lifecycle.py` must continue to send
trusted outbound commands normally. Do not restrict `events.broadcast` globally:
that would also block legitimate server dispatch. No schema migration, new
dependency, protocol version, or generated frontend snapshot change is expected
for the fallback removal. Unknown custom client relays intentionally stop working;
add a reviewed typed handler only if an actual supported use case is found.

## Verification plan (not executed)

1. **Dispatch rejection:** parameterize every outbound-only type (derive from the
   outbound union minus `KNOWN_INBOUND_TYPES`) plus an unknown string. Assert no
   transport send, handler invocation, task mutation, or task execution trigger.
   Include fully formed targeted commands and shutdown with no target.
2. **Envelope robustness:** non-object JSON, missing/null/numeric/list/object type,
   empty type, and malformed known messages are dropped without ending the socket.
3. **Real routing:** attach a sender and worker/observer peer in the same guild,
   send forged commands, and prove neither socket receives them. Use a subsequent
   explicit signaling marker on the same sender to establish processing order and
   bound receives; do not rely on sleeps or an indefinitely blocking negative read.
   Also verify no DB task state changes. Repeat for pre-join senders and a different
   guild. Use mocks/fake workers so tests never invoke real shutdown or runners.
4. **Positive controls:** ping/pong; valid worker join/register, heartbeat, task
   completion and follow-up completion; browser chat; active proxy response;
   all three signaling types preserve extension fields and exclude the sender.
   Genuine backend assignment/shutdown still reaches its intended worker.
5. **Sender-gate regressions:** wrong socket/worker/agent/task/guild, stale replaced
   sockets, non-active proxy, browser-forged worker telemetry, and pre-registration
   worker traffic are denied. Denied frames do not change liveness/probe state.
   Multiple valid slots on one worker socket still work. Add credential/bootstrap
   tests once that contract is chosen; do not count role flags as authentication.
6. Run focused backend tests, existing WS persistence/chat/parity tests, then the
   backend suite with `postgres-test`. Run worker/proxy tests if those callers
   change. Run Ruff on implementation changes and frontend parity tests if wire
   models change. No passing-test claim is made by this plan.

## Security and rollout

- Severity: command injection across a transport trust boundary, with execution,
  input integrity, availability, and potential worktree cleanup impact. Source
  inspection does not establish exploitation, reachability through deployment
  controls, or a numeric severity score.
- Deploy the fallback removal to **all backend instances** promptly. No client
  upgrade is needed for documented message types. An old instance remains an
  injection route during a mixed rollout; reverting restores the vulnerability.
- Reject logs must be bounded and follow existing log-volume controls. Do not add
  unauthenticated error broadcasts or echo hostile payloads.
- Direction enforcement does not fix anonymous socket admission, guild read access,
  worker/proxy impersonation, or unsafe authorized handlers. In particular,
  `handle_task_update` contains task-ID-only writes: review guild/task ownership
  before allowing that handler to stand as a fully authorized boundary.
- Protect credentials in the later bootstrap design: no secrets in URLs/logs,
  short lifetimes and revocation, role/guild binding, and explicit reconnect
  behavior. Browser-controlled fields cannot grant worker or proxy privileges.
- Review live ingress/access controls while the patch is pending. Avoid publishing
  runnable production attack tooling or testing against connected real workers.

## Delivery boundaries

This document proposes behavior and tests only. The smallest immediate patch is
the closed inbound registry plus robust envelope handling and regression tests.
The issue's stronger promise—only commands permitted for a verified sender—also
requires the explicit sender gate and credential-backed bootstrap decision above.
Track these separately if necessary, but do not close the security gap on the
basis of union/handler parity alone.
