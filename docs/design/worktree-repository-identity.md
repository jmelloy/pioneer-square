# Plan: owner-qualified task worktree paths (#1618)

Status: proposed design only; no implementation or contract acceptance.

Issue: https://github.com/jmelloy/pioneer-square/issues/1618

Source revision: `5ce48f1e27248ac21e368010c18f66a19a142d6c`.

## Recommendation

Give every new checkout a basename containing the GitHub owner and repository.
Separate deterministic path generation from identity-checked discovery of retained
worktrees. Support both previous layouts without moving or deleting local work.
Use the same discovery rules during acquisition and startup reclamation.

No backend schema, WebSocket protocol, frontend, cache migration, or new dependency
is needed. This is a worker filesystem-layout fix. No designated specification
index was located; this document is a proposal, not a maintained accepted spec.

## Current behavior and evidence

Source links below are pinned to the inspected revision:

- [`task_worktree.py:59-63,107-111`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/worker/pioneer_worker/task_worktree.py#L107-L111):
  `_repo_name` drops the owner. `wt_path` selects `<task>/<name>` whenever that
  directory exists, otherwise `<task>/<name>-<task_id>`. Neither includes owner.
- [`task_worktree.py:143-184`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/worker/pioneer_worker/task_worktree.py#L143-L184):
  acquisition compares the checkout's real Git common directory with the expected
  clone's common directory, and checks the branch. A mismatch fails that repo
  without modifying the existing checkout. This guard is correct and must stay.
- [`task_worktree.py:407-468`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/worker/pioneer_worker/task_worktree.py#L407-L468):
  startup uses `wt_path` plus directory existence, without checking Git identity.
  It can register one checkout against multiple clones. Stale cleanup also uses
  those guesses, then recursively deletes the task directory.
- [`git_ops.py:117-157`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/worker/pioneer_worker/git_ops.py#L117-L157):
  shared clones already use `<repos_dir>/<owner>/<name>`; the cache layout is not
  the short-name collision being fixed.
- [`worker.py:200-208`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/worker/pioneer_worker/worker.py#L200-L208)
  sets the worktree base to `<work_dir>/<guild_id>`, deliberately excluding worker
  identity. [`worker.py:2041-2105`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/worker/pioneer_worker/worker.py#L2041-L2105)
  consumes returned paths and reports the primary path to the backend.

### Collision scenarios

| Situation | Current outcome |
| --- | --- |
| One task needs `alpha/api` and `beta/api` | Both select `api-t-123`; the first succeeds, the second fails the identity check. Reversing repo order reverses the winner. |
| A retained `api/` belongs to `alpha/api`; task now also needs `beta/api` | Existence-based legacy preference directs both to `api/`; beta fails even though another path could be created safely. |
| Only `api-t-123/` remains from an earlier run | Same collision on retry, follow-up, or a task reassigned to another worker using the same work directory. |
| PR review uses same-named primary/supporting repos | The shared resolver collides in review mode too; supporting input can be missing. Worker deliberately refuses to substitute support for a failed PR checkout. |
| Worker restarts with either old layout | Startup can associate the same physical checkout with both owners, leading to incorrect registry entries and cleanup attempts. |
| Same names in different tasks or guild directories | Already separated by parent directories; not this bug. |

Ordinary tasks can proceed with a partial acquisition result when at least one
checkout succeeds. Thus a collision can leave task input missing rather than
always aborting the task. Do not broaden this fix into changing partial-result
policy.

### Verification performed

A temporary, local-Git reproduction created **two independent origins and clones**
for `alpha/api` and `beta/api`, then acquired both for one task. Assertions confirmed:

1. Both calculated paths were equal.
2. Only `alpha/api` appeared in `entries`; `failed == ['beta/api']`.
3. A fresh manager's startup reclamation registered the same checkout twice,
   once under each clone.

No network or production worktrees were used. Baseline command:

```sh
cd worker && python -m pytest tests/test_task_worktree.py -q
```

Result: **65 passed**, with one existing warning about a synchronous test carrying
an asyncio mark. These tests do not currently prove same-name/different-owner
acquisition works.

## Proposed layout

```text
<work_dir>/<guild_id>/<task_id>/<owner>@<repository>-<task_id>

work/guild/t-123/alpha@api-t-123
work/guild/t-123/beta@api-t-123
```

Use lowercase GitHub identity for new basenames. Retain the task suffix and flat
one-directory-per-checkout layout. Keep `worker_id` out of the path.

`@` is a deliberate separator: GitHub owner/repository names cannot contain it.
Unlike simply joining with `-`, the encoding cannot merge different owner/name
pairs. It also cannot overlap a valid old short-name basename. No hash, generic
slugifier, configurable template, or nested layout is necessary. Treat this as
GitHub-specific, matching the current clone implementation; other hosts would
need a separate identity contract.

Validate input before constructing any candidate: exactly `owner/name`, with
nonempty legal GitHub-name components, no dot-only components, separators,
absolute paths, control characters, or traversal. Validate task IDs as safe
single components too. Reject invalid inputs; do not strip characters into
potentially colliding names. Case-only aliases refer to the same GitHub identity,
not two distinct repos. Do not silently relax Git common-directory validation
when existing case-sensitive cache paths differ; resolving cache aliases is
outside this change.

## Resolution and compatibility

Make `wt_path(task_id, repo_full)` a **pure canonical new-path calculation**.
It must no longer inspect the filesystem. Add a small async discovery helper
inside `TaskWorktree`, because determining repository identity requires Git.

For each expected `(repo_full, repo_path)`:

1. Calculate the canonical candidate and both historical candidates:
   `<name>-<task_id>` and `<name>`. Preserve original supplied spelling for legacy
   lookup, since old paths were not lowercased.
2. Inspect occupied candidates with `lstat`/containment checks. A `.git` marker
   alone is not ownership proof. Compare successful, nonempty absolute
   `git rev-parse --git-common-dir` results through `realpath` against the expected
   clone, as acquisition already does.
3. Reuse the sole matching existing checkout, leaving its path unchanged. Legacy
   discovery needs the clone path; never infer ownership from basename or origin
   text. In acquisition, apply the existing branch check before any refresh/reset.
4. A legacy candidate positively identified as belonging to another clone is
   ignored for this repo, left untouched, and remains available to its real owner.
   If no matching checkout exists, create the canonical path. This lets alpha
   retain `api/` while beta gets `beta@api-t-123/`.
5. An occupied **canonical** candidate with the wrong identity, an unexpected
   filesystem object, a Git inspection failure, or multiple matching retained
   candidates is an error: report ambiguity and preserve state. Do not delete it,
   overwrite it, silently choose one copy, or create around unverifiable recovery
   state. A matching legacy checkout on the wrong branch must still fail rather
   than trigger a fresh checkout that hides its unpublished work.
6. Return actual selected paths through the existing `WorktreeEntry` and
   `AcquireResult` interfaces. Preserve primary ordering and acquisition modes,
   dirty-tree handling, unpublished-commit preservation, and attach fallback.

No bulk rename or migration script. Existing dirty/unpublished work stays exactly
where it is; newly required checkouts use the owner-qualified path. Operators
resolve ambiguous duplicate copies manually after inspecting their work.

### Startup and cleanup

Startup must discover **all three layouts** through the same identity helper,
not through the now-pure `wt_path`. Register a physical checkout only once and
only against its verified clone. Startup has no expected task branch, so share
repository-identity discovery, not acquisition's branch policy.

For expired task directories, remove only verified checkout/clone pairs. Do not
let the existing unconditional recursive deletion bypass an unresolved ownership
or inspection error. If discovery is ambiguous, a candidate is unknown, or
removal fails, retain that task directory and log the reason. Task artifacts may
follow the existing TTL policy only after discovery/removal is safe; preserve
normal successful stale cleanup. This is the necessary cleanup consequence of
adding legacy identity checks, not a general redesign of TTL retention.

Registry-driven `release`, `sweep`, and `finalize` continue using selected paths.
Keep finalize's clean/published checks and non-force removal. General changes to
existing forceful TTL cleanup and cross-process task locking are separate work;
this plan does not claim to make the filesystem a security sandbox.

## Planned file changes

| File | Change |
| --- | --- |
| `worker/pioneer_worker/task_worktree.py` | Canonical owner-qualified `wt_path`; input/path validation; shared async identity discovery; legacy selection in `acquire`; identity-aware startup registration/removal and preservation on uncertainty; module layout documentation. |
| `worker/tests/test_task_worktree.py` | Independent two-owner fixtures, path and acquisition regression cases, both legacy layouts, restart ownership checks, and cleanup safety cases. Update the pure-path expectation and legacy test that currently expects `wt_path` to discover an old directory. |
| `worker/tests/test_review_phase_guard.py` | Update two explicit `repo-t-*` expected paths to `owner@repo-t-*`; retain review-primary guards. |
| `worker/tests/test_followup_branch_reuse.py`, `worker/tests/test_org_clone.py` | Audit existing path-dependent setup; keep intentional legacy fixtures explicit and update only assumptions about newly generated paths. |
| This document | Record the agreed spelling and implementation verification when the fix is delivered. |

`worker.py` callers, `git_ops.py` cache layout and Git commands, runner interfaces,
publishing, exports, and configuration should need no interface changes. Verify
that prompt/setup/publish consumers continue to use returned paths rather than
reconstructing them. No executable code changes are included in this plan.

## Test and acceptance plan

Use real temporary Git repos, following `test_task_worktree.py`. Do not model two
owners with the same clone: that would defeat the ownership regression test.

- Acquire `alpha/api` and `beta/api` together; assert two distinct usable paths,
  no failures, correct common directories and owner-specific file contents.
  Repeat with reversed input order; verify primary still follows input order.
- Reacquire both, then use a new manager after startup; verify both original
  paths and independent edits survive, with no duplicate registry paths.
- Parameterize historical `<name>` and `<name>-<task_id>` retention: alpha reuses
  the existing dirty/unpublished checkout, beta gets a new canonical checkout.
- Exercise fresh, follow-up, and PR-review/support paths. Preserve wrong-branch,
  detached-HEAD, dirty-tree, failed-fetch, and unpublished-commit safeguards.
- Check wrong canonical identity, malformed Git metadata, non-worktree occupants,
  symlinks, inspection errors, and duplicate same-identity retained copies: fail
  closed without modifying/removing local state. Check traversal/invalid input
  rejection and deterministic case handling.
- Restart with both owners and both legacy layouts; assert correct registration
  and verified cleanup. On unknown identity/removal error, an expired task must
  remain intact. Keep existing successful TTL and finalize tests passing.
- Add path-encoding checks for hyphen/underscore-containing names and case aliases.

Implementation verification commands:

```sh
cd worker
python -m pytest tests/test_task_worktree.py tests/test_review_phase_guard.py \
  tests/test_followup_branch_reuse.py tests/test_org_clone.py -q
python -m pytest
cd ..
ruff check . --fix && ruff format .
```

## Security and rollout

- Preserve common-directory and branch checks as defense in depth. A more unique
  path is not permission to trust an existing checkout. The expected clone is a
  trusted input here; validating a tampered shared clone's upstream is separate.
- Check resolved containment under the task directory and reject symlinked task
  or candidate directories. Do not follow a candidate into another task or an
  external directory for Git operations or cleanup. Check before creation too.
- Keep Git arguments as argument lists and current per-invocation authentication;
  never encode tokens in paths, persisted remote URLs, or diagnostics.
- Log the full `owner/name` and selected path to make legacy mismatches actionable.
  Paths contain repository identity, which can disclose private repo names: keep
  logs under existing task/guild access controls.
- Drain affected workers before upgrading; do not run old and new binaries
  concurrently against a task's shared work directory. Old binaries cannot find
  the new layout. Rollback requires draining and inspecting retained worktrees,
  not blindly recreating short-name paths.
- No automatic `mv`, `reset`, force deletion, or clone reassignment as migration.
  Preserve local work on ambiguity. Existing forceful TTL removal and filesystem
  race windows remain limitations; this change is not cross-process locking.

## Scope and remaining limits

Not implemented. The baseline suite and targeted reproduction were run; no full
worker/backend/frontend suite, production migration, or live GitHub checkout was
run. No repository-wide cache hardening, new all-or-nothing task policy, or global
cleanup redesign is proposed. The main delivery risk is losing retained work if
legacy discovery and startup cleanup are not changed together.
