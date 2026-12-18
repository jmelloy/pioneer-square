# Owner-qualified task worktrees (#1618)

Implementation notes for the [issue plan](https://github.com/jmelloy/pioneer-square/issues/1618#issuecomment-7590855250).
These notes record implementation and test evidence, not specification acceptance.

## Layout and compatibility

New checkouts use `<work_dir>/<guild_id>/<task_id>/<owner>@<repository>-<task_id>`.
Owner and repository are lowercase; worker identity is excluded. `wt_path` is a
pure calculation. Invalid repository identities and unsafe task components are
rejected rather than sanitized.

Acquisition and startup share discovery of the canonical layout and both legacy
layouts, `<repository>-<task_id>` and `<repository>`, preserving supplied spelling
for legacy lookup. A retained checkout must have the same real Git common
directory as its expected clone. A legacy checkout belonging to another clone is
left untouched and does not block creation of the canonical checkout.

Wrong canonical identity, ambiguous duplicates, unverifiable Git metadata,
non-worktree occupants, and symlinked task/checkouts fail closed. Acquisition
still checks the branch before refreshing a retained checkout and preserves its
existing dirty-tree and unpublished-commit safeguards. Returned entries contain
the actual retained or newly created paths; consumers need no interface changes.

Startup registers each verified physical path once. Before stale cleanup, it
requires successful discovery and no unidentified directories or symlinks.
Unknown directories are conservatively retained, even if they might be artifacts.
Failed removal retains the remaining task directory rather than recursively
deleting recovery state. Successful TTL cleanup retains its existing force-removal
policy; finalize still requires clean, published checkouts and non-force removal.
No retained worktree is renamed or migrated.

## Verification

- Focused worktree, repository-identity, review, follow-up, and org-clone tests:
  **138 passed** (one existing asyncio-mark warning).
- Full worker suite: **673 passed** (five warnings: asyncio mark and unawaited
  `Event.wait` coroutines).
- `ruff check . --fix && ruff format .`: passed.

Regression tests use independent local origins and clones for `alpha/api` and
`beta/api`. They cover both input orders, fresh/follow-up/review acquisition,
identity and file contents, reacquisition, restart, both legacy layouts, retained
edits/commits, ambiguous or invalid occupants, path validation, and cleanup errors.
The review test replaces the GitHub CLI step only; no live GitHub checkout was run.

## Rollout limits

Drain workers before upgrading or rolling back. Do not run old and new binaries
against the same task directory: old binaries cannot discover the new layout.
Resolve ambiguous retained copies manually after inspecting local work. This
change adds no cross-process locking or filesystem security sandbox. Backend and
frontend suites were not run because no backend/frontend behavior changed.
