# Worker configuration ownership (#1843)

## Audit

`cli/pioneer_cli` dispatches `pioneer worker` to `worker/pioneer_worker/cli.py`.
The CLI calls `config.load()` once, then constructs `Worker(Config)`.
`--config` selects a file; otherwise the loader reads `./pioneer-worker.toml`.
Explicit CLI overrides win over TOML; environment variables supply fallbacks for
supported settings. Backend-spawned containers can run without TOML using their
launch environment. Changes to TOML require a worker restart; there is no hot reload.
An explicit `[github] repos = []` or `org = ""` clears that environment fallback,
rather than inheriting stale repository settings.

The worker uses `max_agents` to construct its agent pool, the configured paths for
repo/worktree storage, and the configured tools, provider, model, tuning and
shared/per-tool environment when starting tasks. Guild-provided shared environment fills missing process variables. Local per-tool
environment overrides guild per-tool settings; scoped tool values outrank shared
values, including local shared values. Task-specific instructions
and model/tool choices remain task-scoped overrides, not saved worker defaults.

The backend `workers` row is not loaded as worker configuration. Its repos,
org, tools, provider and model catalog are advertised capabilities used for task
routing and the UI. They must reflect the running worker rather than override
TOML. Keep these snapshots: the backend cannot read a remote worker's TOML.
Guild/user spawn settings are launch defaults for backend-managed containers,
not an alternate configuration store for manually launched workers.

Keep backend identity, auth, task ownership, enrollment, liveness, container/version
and shutdown state. These are runtime records, not redundant TOML configuration.
`registration_state.py` stores private restart credentials and identity bindings
in `pioneer-worker.state.json`, not repos, tools, model or concurrency settings.
Do not delete that file to apply a TOML edit: it can lose the worker's credentials.

## Directory constraints

Each independent worker needs a separate config directory (one credential sidecar
per directory), `work_dir` (worktrees and DNSid identity), and `repos_dir` (mutable
Git cache). Multiple TOML filenames in one directory do not create independent
workers. A restart with the same directories reuses the same worker identity.
Separate workers may be launched from the same shell directory when each uses
`--config` pointing to its own directory and separate storage paths. Startup holds
nonblocking advisory locks in all three directories for the process lifetime,
before registration or work begins. A second process using any of them exits with
an error, even with explicit worker credentials. Locks release on exit or crash;
do not delete `.pioneer-worker.lock` files while a worker is running. Different
TOML filenames in the same config directory are deliberately rejected, not given
new sidecars that would strand existing credentials.

Relative `[paths].repos_dir` and `[paths].work_dir` are relative to the TOML file,
not the shell's current directory. Explicit CLI `--repos-dir` and `--work-dir`
overrides remain relative to the shell directory. Absolute paths remain absolute. Defaults remain
`/tmp/pioneer-repos` and `/tmp/pioneer-work`; choose distinct paths for multiple
workers. Do not copy a credential sidecar or reuse the same explicit worker ID/token
for independent workers; directory locks do not prevent the same backend identity
from being used in different directories or on another host. The backend's
existing duplicate-identity join handling is not a storage-safety mechanism.
Do not share writable storage between hosts or containers unless they share the
same filesystem locking semantics; advisory locks cannot protect other software
that does not acquire them.

**Upgrade note:** older releases incorrectly interpreted relative storage paths
from the shell directory. Before upgrading, stop the worker and either use absolute
paths pointing to the existing storage or move that storage to the TOML-relative
location. Preserve `{work_dir}/.dnsid` and the credential sidecar. Otherwise the
worker may use a new empty work directory. Workers using shared default `/tmp`
paths must choose separate storage before they can run concurrently.

## Scope

No repository-designated specification index or artifact rules were found. These
notes record implementation boundaries, not formal specification acceptance.
