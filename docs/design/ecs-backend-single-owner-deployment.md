# ECS backend ownership during deployment

**Status:** Proposed design only; no infrastructure or runtime changes made.
**Issue:** [#1616](https://github.com/jmelloy/pioneer-square/issues/1616)
**Evidence revision:** `5ce48f1e27248ac21e368010c18f66a19a142d6c`

## Decision

Keep the backend a single-process, single-replica service until connection routing and background-job ownership are shared across processes. Configure the ECS backend service for stop-before-start replacement:

```hcl
# aws_ecs_service.backend
# Planned settings, not applied.
desired_count                      = var.backend_desired_count # validated as exactly 1
deployment_minimum_healthy_percent  = 0
deployment_maximum_percent          = 100
```

Retain `backend_desired_count` for configuration compatibility, but validate that it equals exactly `1`. Reject `0`, negative numbers, fractions, and counts greater than one. An intentional emergency shutdown remains an operator action, not a supported steady-state Terraform configuration.

This trades deployment availability for correct connection ownership. It does not provide high availability, durable event delivery, or a distributed singleton lock. Production rollout is conditional on proving that the old application process exits before the replacement performs its startup reset.

## Current failure and evidence

Paths below refer to the evidence revision; links use that immutable revision.

- [`terraform/ecs.tf`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/terraform/ecs.tf): `aws_ecs_service.backend` uses `var.backend_desired_count` without deployment limits. [`terraform/variables.tf`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/terraform/variables.tf) defaults the count to one but does not constrain it. ECS replica-service defaults permit 100% minimum healthy / 200% maximum, so desired count one still permits two tasks during replacement.
- [`backend/events.py`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/backend/events.py): `connections`, `agent_owners`, per-guild ownership locks, `foreman_connections`, and pending worker probes are process-local. `broadcast()` only reaches local sockets; its absent-guild path returns without delivery. The external foreman proxy also depends on the local connection map.
- [`backend/main.py`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/backend/main.py): `lifespan()` calls `reset_connection_state()` before serving. That function sets all workers offline and clears worker-owned agent state, activity, and current-task association. It has no backend-owner filter. Startup also launches sweepers and other background work.
- During overlap, backend A can still own live sockets while backend B resets their persisted presence. HTTP requests handled by B cannot broadcast to A's sockets. The local locks do not serialize the two processes. Database persistence and ALB stickiness do not solve this routing gap.
- [`terraform/alb.tf`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/terraform/alb.tf): the backend target group has a 30-second deregistration delay and health checks on `/`. Draining a target is not proof that its application process has exited.
- [`.github/workflows/deploy.yml`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/.github/workflows/deploy.yml): migrations run before the full Terraform apply; comments and the infrastructure README explicitly describe overlapping backend replacement. The apply job currently has no explicit service-stability wait.

### Important ECS qualification

The [ECS deployment API reference](https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_DeploymentConfiguration.html) describes `maximumPercent` in terms of RUNNING/PENDING tasks. The [service-update guide](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/update-service-parameters.html) includes STOPPING and describes load-balancer draining followed by container stop. The [task lifecycle guide](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task-lifecycle-explanation.html) distinguishes DEACTIVATING, STOPPING, DEPROVISIONING, and STOPPED.

Therefore 0/100 is the intended ECS scheduling policy, not sufficient evidence by itself of process-level mutual exclusion. Validate on the repository's **EC2/ASG-backed ECS service**, including slow shutdown. Do not describe desired count one, target deregistration, or one healthy ALB target as a singleton guarantee.

If staging shows the replacement entering application startup while the old process is alive, block rollout. The bounded fallback for planned releases is an explicitly serialized deploy: after successful migration, set the backend service count to zero, wait for all captured backend task ARNs to reach STOPPED, then apply the new revision with count one. Keep that temporary zero outside the steady-state variable; stop on timeout and never start a second owner to recover availability. Serialize the whole operation and handle interrupted runs with an operator recovery procedure. That fallback covers planned deployments only; if normal ECS health replacement or capacity draining can also overlap processes, #1616 needs a separately reviewed ownership/fencing design before claiming a general singleton guarantee.

## Intended replacement sequence and user impact

1. Build images and run the existing one-off migration task. The old backend still serves during migration; schema changes must remain backward-compatible with it.
2. ECS drains and stops the old backend under the 0/100 policy. Browser, worker, and external foreman WebSockets disconnect. Old background loops and requests may be interrupted.
3. Only after the old application exits may the new backend run its startup reset. Keep that reset: with no old owner, previously persisted online presence is stale. Removing it would hide disconnected workers, not fix routing.
4. The new backend initializes and becomes ALB-healthy. Workers reconnect, authenticate, rejoin/register, and restore actual non-idle agent state. Browser WebSockets reconnect using existing backoff.
5. Deployment verification waits for service stability, target health, and representative reconnections before declaring success.

There is an intentional outage: requests may fail with ALB 5xx or connection errors, and task controls are unavailable until reconnection. Do not promise a fixed duration. Drain delay, shutdown timeout, capacity availability, image pull, startup, health checks, and client backoff all contribute.

Existing behavior to preserve:

- `worker/pioneer_worker/ws_client.py` retries connection indefinitely with jitter; its default backoff cap is two hours, so recovery after a long outage can be delayed. Individual sends have bounded retries: this is not a durable outbound queue.
- `worker/pioneer_worker/worker.py::_on_ws_reconnect()` skips joining before authentication, rejoins/registers, and restores non-idle slot state. Backend join replays assigned pending/working tasks; do not add a competing REST pull to this hook.
- `frontend/src/stores/guild.ts` retries at most ten times. An extended failed deployment may require a page reload after recovery. Socket reconnection alone does not prove every missed store event was refreshed; verify representative task/agent views and document reload as the recovery action.
- Workers are separate tasks/processes, so replacing the backend does not intentionally stop their running jobs. Completion messages, in-flight foreman work, debounced webhooks, and other volatile operations can still be interrupted. Verify recovery; do not claim exactly-once execution or zero message loss.

Worker version draining/replacement in [#604](https://github.com/jmelloy/pioneer-square/issues/604) is separate work. Do not restart or kill workers as part of this fix.

## Planned file changes

| File | Proposed change |
| --- | --- |
| `terraform/ecs.tf` | Set backend-only minimum healthy to `0` and maximum to `100`. Add a short explanation of process-local ownership. Correct backend/migrate comments that endorse overlapping backend tasks. Leave worker, foreman, and Metabase scheduling unchanged. |
| `terraform/variables.tf` | Keep the count default of `1`; add validation `var.backend_desired_count == 1` and an error explaining the single-owner restriction. Update its description. |
| `terraform/tests/backend_ownership.tftest.hcl` (new) | Add plan-only assertions for the backend's desired count and both deployment limits, plus expected validation failures for invalid counts. Use mocked providers and non-secret fixture inputs; test the real root module, not copied settings. |
| `.github/workflows/ci.yml` | Add an isolated Terraform policy-test job using a pinned compatible Terraform version (1.10+ for the existing state-lock configuration and provider mocks), `init -backend=false`, `validate`, and `test`. No AWS deployment credentials or real apply. Mock required data-source responses; avoid live AWS lookups. |
| `.github/workflows/deploy.yml` | Correct overlap comments. After apply, wait with a bounded timeout for backend service stability and inspect target health; report failure with sanitized task/service diagnostics rather than treating Terraform apply alone as readiness. Keep migration-before-service ordering. Add explicit scale-to-zero/STOPPED sequencing only if the staging gate proves necessary. |
| `terraform/README.md` | Document singleton limits, intentional outage, migration compatibility, reconnect/reload behavior, staging evidence, rollback, and prohibition on manual scale-out or parallel backend RunTask launches. Clarify that scaling the ASG for workers does not authorize more backend replicas. |
| `backend/main.py`, `backend/events.py` | No behavior change planned. Optionally clarify the startup-reset comment to state that it relies on exclusive backend ownership. Do not add a fake process-local ownership guard. |
| Existing backend/worker/frontend tests | Reuse disconnect, liveness, and reconnect coverage; extend only where the acceptance exercise reveals a missing regression case. No protocol, fixture, export, schema, IAM, or authentication changes are expected. |

Native Terraform mock support is a test-tool requirement; do not accidentally claim that the module's current `>= 1.6.0` declaration alone supports this test setup. Update test prerequisites in the README. The existing S3 lockfile configuration already requires a newer Terraform runtime.

## Verification and release gates

### Static/CI proof

- Assert evaluated backend values are exactly desired count `1`, minimum healthy `0`, maximum `100`.
- Confirm invalid counts `0`, `2`, `-1`, and `1.5` fail the variable validation, while `1` passes. This catches removing the validation as well as changing a default.
- Require test plan-only execution with mocks: no infrastructure mutations or production secrets. Run `terraform validate` and formatting checks on changed Terraform files.
- Ensure a reviewed environment plan shows no unrelated service, networking, database, or IAM changes. Do not publish plan JSON: sensitive values can appear in it.

### Staging runtime proof (required before production)

1. Start with one backend, an authenticated browser, a connected external foreman if used, and an idle plus an actively working agent. Record task IDs and non-secret presence state.
2. Deploy a new backend revision. Correlate ECS task transitions/events, ALB target transitions, container startup/shutdown logs, and the startup-reset boundary. Use a staging-only observation hook if ordinary logs do not expose that boundary.
3. Prove the old application has exited before the new reset. STOPPED-before-startup is a conservative sufficient check; if lifecycle cleanup overlaps, require actual container exit evidence, not merely a disappearing ALB target or a sampled running count.
4. Repeat with an intentionally slow shutdown and with unhealthy-task replacement/capacity draining. If ordering cannot be established, the gate fails; polling that misses a short overlap is not proof.
5. Verify presence only returns online after reconnection; the active agent restores its working state/task association. Send a new assignment and follow-up through the sole backend and verify delivery. Check no duplicate replay execution.
6. Verify browser reconnect, task/agent view consistency (reload if needed), worker completion near the outage, and external foreman recovery. Record missed/failed operations explicitly.
7. Exercise failed image/startup and rollback. Confirm deployment reports failure, restoration remains singleton, and no one increases max capacity to recover service.

Relevant existing suites: `backend/tests/test_disconnect.py`, `backend/tests/test_liveness.py`, `worker/tests/test_disconnect.py`, and `frontend/src/stores/__tests__/guild.spec.ts`. These support reconnect checks but do not prove ECS scheduling order. Backend tests require the configured test Postgres.

### Rollout and rollback

Apply and verify the deployment policy on the existing service **before** releasing a replacement image; do not rely on the old rolling policy during the transition. Inspect current service/task state first and resolve an already-overlapping deployment before proceeding. Then deploy the candidate image under the new policy and retain sanitized staging evidence.

On failure, keep the single-owner deployment limits and restore the last known-good image/task definition through the normal release path. Rollback also incurs an outage. Do not revert the policy to 100/200 or increase desired count. Database rollback is not automatic: verify the previous application is compatible with the already-applied schema; use a reviewed forward repair if not. If a serialized fallback is interrupted at zero tasks, an operator verifies old tasks are STOPPED before restoring count one.

## Security and operational boundaries

- **Availability:** every replacement deliberately interrupts service. Obtain operational approval for this tradeoff and watch ALB failures, worker reconnection, and time-to-recovery. A bad image can extend the outage indefinitely; service-stable timeouts must fail visibly.
- **Authorization remains unchanged:** preserve browser tokens, worker credentials, guild checks, and external foreman authentication on reconnect. Do not accept unauthenticated re-registration to speed recovery. No new public endpoint or secret is needed.
- **Control plane:** Terraform validation prevents configuration mistakes, not manual `UpdateService`, `RunTask`, a second service, or multi-worker Uvicorn launches against the same database. Restrict such actions to authorized operators and serialize deployments to the same environment. Existing workflow concurrency is per Git ref; state locking alone does not protect an entire migrate/drain/apply sequence across refs or manual releases.
- **Least privilege:** the normal policy fix needs no broader task role. A serialized fallback or diagnostics must use the deployment role, scoped to the intended service/cluster/tasks; review any missing permissions separately rather than broadening the backend role.
- **Confidentiality:** keep Terraform state, plan files, database URLs, SSM values, WebSocket query tokens, and worker environment overrides out of artifacts/comments/CI diagnostics. Report only task identifiers, versions, timestamps, state transitions, and redacted errors.
- **Integrity:** leave persisted tasks and worker identities intact. Do not clear task ownership, credentials, or queues to simulate successful recovery. In-memory loss and duplicate side-effect risks remain separate durability work.

## Non-goals and unresolved proof

No Redis/pub-sub, distributed leases, fencing tokens, socket forwarding, new health endpoint, schema migration, worker lifecycle redesign, or zero-downtime rollout is proposed. A later multi-replica design must address shared routing **and** ownership/fencing of resets, foreman runs, sweepers, and side effects; a message bus alone is insufficient.

This document records repository and official AWS documentation findings, not observed production behavior. No Terraform plan/apply, ECS deployment exercise, automated tests, or independent design acceptance was performed for this design-only task. The process-exit ordering gate and outage duration remain unverified.
