"""Main worker loop: register, listen for tasks over WebSocket, execute, report."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import re
import signal
import socket
import string
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

import anyio
import httpx

from . import (  # noqa: F401 - test patch compatibility
    artifact_upload,
    claude_runner,
    codex_runner,
    git_ops,
    github_pr,
    pi_runner,
    publish,
    repo_setup,
    s3_uploader,
    task_worktree,
    tool_installer,
)
from . import config as config_mod
from .bedrock_role import apply_bedrock_role
from .control_api import ControlServer
from .github_log import describe_token, redact_secrets
from .instance_lock import lock_worker_directories
from .pre_agents import apply_pre_agents
from .runner_registry import build as build_runner_registry  # pyright: ignore[reportMissingImports]
from .runner_types import (  # pyright: ignore[reportMissingImports]
    ProcessHandle,
    RunRequest,
    RunResult,
    StopReason,
)
from .ws_client import WSClient

logger = logging.getLogger(__name__)

# Harnesses whose Bedrock calls follow BEDROCK_ROLE_ARN (both read AWS_PROFILE
# through the AWS SDK's standard credential chain).
_BEDROCK_ROLE_TOOLS = ("claude", "pi")
_ENROLLMENT_ENV_KEYS = ("DNSID_API_KEY", "PIONEER_AUTH_TOKEN")


def _gen_id(prefix: str) -> str:
    return prefix + "".join(random.choices(string.ascii_lowercase + string.digits, k=6))


def _droid_name(id: str) -> str:
    """Generate a droid-style designation like R2-D2 or BB-8, seeded from id."""

    split = 2 + sum(ord(c) for c in id) % 3
    return f"{id[2:][:split]}-{id[2:][split:]}".upper()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# Semantic line "levels" carried on terminal-output frames so the frontend can
# style log lines by type instead of sniffing text prefixes like "[worker]".
# Keep these in sync with the LogLevel union in frontend/src/types.ts.
LEVEL_INFO = "info"  # default — agent/Claude output, rendered as markdown
LEVEL_WORKER = "worker"  # worker-level status / lifecycle line
LEVEL_AUTH = "auth"  # Claude login / credential flow
LEVEL_CLAUDE = "claude"  # Claude runner framing (start / exit / stderr)
LEVEL_THINKING = "thinking"  # extended-thinking text


def _slug(text: str, max_len: int = 60) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text[:max_len].lower()).strip("-")


_CANCEL_SENTINEL = object()  # placed in redirect queue to signal task cancellation
_SHUTDOWN_SENTINEL = object()  # placed in task queue to wake idle agents during shutdown

_PR_PHASES = frozenset({"execute", "followup"})


# Worktrees are kept around after a task completes so the foreman can send
# follow-ups without paying for a re-clone. They're swept at startup and on a
# steady cadence; anything older than this is fair game to remove.
WORKTREE_TTL_SECONDS = 72 * 60 * 60
WORKTREE_SWEEP_INTERVAL_SECONDS = 60 * 60

# How often to re-query the GitHub API for accessible repos. Keeps the worker's
# list current if new repos are added or permissions change without a restart.
REPO_REFRESH_INTERVAL_SECONDS = 20 * 60

# Refresh the guild's human fallback credentials for ambient CLI use. Repository
# reads and task actions request their own target-and-operation credentials at
# each boundary; an App token must never become the fallback for another repo.
GITHUB_TOKEN_REFRESH_INTERVAL_SECONDS = 15 * 60

# Cancelled ids linger only until the cancellation is honoured (see
# _clear_cancelled); this caps the residual entries for cancels that never
# match a dispatch, so the set can't grow for the worker's whole lifetime.
_MAX_CANCELLED_TASKS = 512


class Agent:
    """An agent owned by a Worker.

    Each Worker creates a fixed pool of Agent instances at startup and keeps
    them for its entire lifetime — agents are born and die with the worker
    process.  The agent holds a live subprocess reference (``current_claude``)
    and the ID of the task it is currently executing.  ``current_task_id`` on
    an agent means *this task is running here right now*; it does not imply
    ownership — the task record itself lives in the backend and can be picked
    up by a different agent on the next run.
    """

    def __init__(self, *, id: str | None = None, name: str | None = None) -> None:
        self.id: str = id if id is not None else _gen_id("a-")
        self.name: str = name if name is not None else _droid_name(self.id)
        self.current_claude: ProcessHandle | None = None
        self.current_task_id: str | None = None
        # Last state we told the backend about; resent on WS reconnect so the
        # backend (and frontend) don't show the agent stuck offline.
        self.state: str = "idle"
        # Fine-grained activity within the "working" state (reading/editing/etc.)
        self.activity: str | None = None

    @property
    def agent_id(self) -> str:
        return self.id


class Worker:
    """Registers with the backend, maintains a pool of agents, and executes tasks.

    Two key ownership relationships:

    *Agents are parented to this worker.*  The ``agents`` pool is created at
    startup and torn down at shutdown.  The worker is responsible for their
    entire lifecycle.

    *Tasks are NOT owned by this worker.*  Tasks are external work items
    managed by the backend/foreman.  The worker and its agents are the
    execution environment: the worker receives tasks, runs them on an agent,
    and reports results.  Task-tracking state (``_known_task_ids``,
    ``_cancelled_tasks``, ``_redirect_queues``, ``worktrees``) is
    routing/bookkeeping infrastructure that lives here only because this
    worker is the current execution context — the authoritative task record
    lives in the backend.
    """

    def __init__(self, cfg: config_mod.Config) -> None:
        self.cfg = cfg
        self.ws = WSClient(cfg.ws_url)
        self._shutdown_event = asyncio.Event()
        # Reason for the current shutdown, sent to the backend in worker-disconnect
        # so the foreman can tell an idle-timeout reap from a signal/crash.
        self._shutdown_reason: str | None = None
        self._worker_name: str = ""
        # Captured at run() start so the optional control API's handler thread
        # can schedule coroutines onto the worker's loop. Stays None when no
        # control API is configured.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._control_server: ControlServer | None = None

        # ── Agent pool ──────────────────────────────────────────────────────
        # Agents are owned by this worker.  Created once at startup, destroyed
        # at shutdown.  Each agent runs one task at a time; the pool enables
        # concurrent execution up to cfg.max_agents.
        self.agents: list[Agent] = [Agent() for _ in range(cfg.max_agents)]

        # ── Task execution infrastructure ────────────────────────────────────
        # Tasks are NOT owned by the worker.  The fields below are routing and
        # bookkeeping state that exists only while tasks are executing here.
        # The authoritative task record lives in the backend.

        # Shared queue: all agents drain from here; the listener pushes into it.
        self.task_queue: asyncio.Queue[object] = asyncio.Queue()
        # Guards against re-queueing the same task-id on reconnect or poll.
        self._known_task_ids: set[str] = set()
        # Tasks cancelled by the foreman or a human; checked before/during
        # execution and cleared once the cancellation has been honoured, so a
        # later re-assignment of the same id can still run here. Insertion-
        # ordered (a dict used as an ordered set) so _mark_cancelled can evict
        # the oldest entry rather than growing for the worker's lifetime.
        self._cancelled_tasks: dict[str, None] = {}
        # Per-task redirect-instruction queues (SIGTERM + --resume flow).
        self._redirect_queues: dict[str, asyncio.Queue] = {}
        self._interactive_queues: dict[str, asyncio.Queue] = {}
        # Worktrees materialised for each task, kept alive within the TTL window
        # so follow-ups can reuse the existing checkout without a re-clone. See
        # task_worktree.TaskWorktree for the on-disk layout, reuse heuristic,
        # and TTL/reclamation policy. The path deliberately excludes the
        # worker_id so a task's worktree can be reused when it moves between
        # workers on the same host.
        self.worktrees = task_worktree.TaskWorktree(
            base_dir=lambda: os.path.join(self.cfg.work_dir, self.cfg.guild_id),
            ttl_seconds=WORKTREE_TTL_SECONDS,
        )

        # ── Repo state ───────────────────────────────────────────────────────
        # Set to True once _join() has been called the first time so that
        # _on_ws_reconnect doesn't prematurely re-join.
        self._joined = False
        # Set once every agent slot is idle with its loop running; worker-register
        # (→ Foreman worker-online) is held until then so Foreman never assigns
        # work to slots that aren't ready yet.
        self._slots_ready = False
        # Monotonic timestamp of the last successful GitHub repo-list refresh.
        # 0 means never refreshed; _idle_puller compares against this.
        self._last_repo_refresh: float = 0.0
        # Monotonic timestamp of the last GitHub token fetch/refresh; compared
        # against GITHUB_TOKEN_REFRESH_INTERVAL_SECONDS by _idle_puller.
        self._last_github_token_refresh: float = 0.0
        # True once this worker has fetched its GitHub token from the backend
        # itself (see _fetch_github_token_if_needed). Only a backend-fetched
        # token is safe to periodically overwrite — a statically configured
        # one (config file / PIONEER_GITHUB_TOKEN / GITHUB_TOKEN env var) is
        # left alone since the backend endpoint may return an unrelated token.
        self._github_token_dynamic: bool = False
        # Merged repo list for worker-register broadcasts (static config repos
        # plus API-discovered repos). Never used for task execution — only for
        # telling the backend/UI how many repos this worker can see.
        self._broadcast_repos: list[str] = list(cfg.repos)
        self._runners = build_runner_registry(cfg)
        # Available tool runners detected at startup (e.g. ["claude", "codex", "pi"]).
        self._available_tools: list[str] = []
        # Per-tool live model catalogs detected at startup. Currently populated
        # for pi from `pi --list-models`, which is credential/env dependent.
        self._tool_models: dict[str, list[dict]] = {}
        # Per-tool env vars (claude/pi/codex). Kept OUT of os.environ so one tool's
        # credentials never leak into another's subprocess; merged over os.environ
        # only when spawning that specific tool. See _env_for_tool.
        self._tool_env: dict[str, dict[str, str]] = {k: dict(v) for k, v in cfg.tool_env.items()}
        self._enrollment_env_keys = set(_ENROLLMENT_ENV_KEYS)
        self._verified_registration: tuple | None = None

    # ------------------------------------------------------------------ HTTP
    def _hostname(self) -> str:
        """Return the host identity reported to the backend.

        Containers normally see their container id as socket.gethostname(). ASG
        workers set PIONEER_HOSTNAME to the EC2 instance id so infrastructure
        lifecycle hooks can map an instance termination back to a worker row.
        """
        return os.environ.get("PIONEER_HOSTNAME") or socket.gethostname()

    async def _http(self, *, authed: bool = False) -> httpx.AsyncClient:
        """Return an httpx client. With ``authed=True`` the worker's bearer
        token is attached so secret-fetching endpoints (claude creds, github
        token) accept the request — those routes reject anonymous callers."""
        headers = {}
        if authed and self.cfg.auth_token:
            headers["Authorization"] = f"Bearer {self.cfg.auth_token}"
        return httpx.AsyncClient(base_url=self.cfg.http_url, timeout=30.0, headers=headers)

    async def _register(self) -> None:
        # Bootstrap credentials must not reach task subprocesses, including on repeated startup.
        api_key = (
            self.cfg.dnsid_api_key
            if self.cfg.dnsid_api_key is not None
            else os.environ.get("DNSID_API_KEY")
        )
        self.cfg.dnsid_api_key = None
        # References and overlays can copy a bootstrap key under several names.
        environments = (
            os.environ,
            self.cfg.env,
            *self.cfg.tool_env.values(),
            *self._tool_env.values(),
        )
        if api_key:
            for environment in environments:
                self._enrollment_env_keys.update(
                    name for name, value in environment.items() if value == api_key
                )
        for environment in environments:
            for key in self._enrollment_env_keys:
                environment.pop(key, None)
        if self.cfg.dnsid_domain:
            self.cfg.dnsid_domain = self.cfg.dnsid_domain.strip().rstrip(".").lower()
        registration = (
            self.cfg.http_url,
            self.cfg.guild_id,
            self.cfg.worker_id,
            self.cfg.auth_token,
            self.cfg.dnsid_domain,
        )
        needs_dnsid_proof = bool(
            self.cfg.dnsid_domain and registration != self._verified_registration
        )
        if self.cfg.worker_id and self.cfg.auth_token and not needs_dnsid_proof:
            self._worker_name = (
                self.cfg.worker_name
                or (self._worker_name if registration == self._verified_registration else None)
                or self.cfg.worker_id
            )
            logger.info(
                "Using worker_id=%s name=%s (skipping self-registration)",
                self.cfg.worker_id,
                self._worker_name,
            )
            return

        data = {
            "repos": self.cfg.repos,
            "org": self.cfg.org,
            "github_token": None,
            "hostname": self._hostname(),
            "user": self.cfg.user,
        }
        has_dnsid = api_key or (Path(self.cfg.work_dir) / ".dnsid" / "identity.json").exists()
        if self.cfg.worker_id:
            if not has_dnsid and not needs_dnsid_proof:
                raise ValueError(
                    "Configured worker_id requires its worker token "
                    "or the DNSid identity that originally enrolled it"
                )
            data["worker_id"] = self.cfg.worker_id
        if needs_dnsid_proof or (has_dnsid and not self.cfg.auth_token):
            payload = await self._enroll_dnsid(data, api_key=api_key)
        else:
            async with await self._http(authed=True) as client:
                resp = await client.post(f"/guilds/{self.cfg.guild_id}/workers", json=data)
                resp.raise_for_status()
                payload = resp.json()
        wid = payload.get("id")
        token = payload.get("auth_token")
        if not isinstance(wid, str) or not wid or not isinstance(token, str) or not token:
            raise ValueError("Registration response must include worker id and auth_token")
        if self.cfg.worker_id and wid != self.cfg.worker_id:
            raise ValueError("Enrollment returned a different worker ID than configured worker_id")
        self.cfg.auth_token = token
        self._worker_name = payload.get("name") or wid
        self.cfg.worker_id = wid
        self._verified_registration = (
            self.cfg.http_url,
            self.cfg.guild_id,
            wid,
            token,
            self.cfg.dnsid_domain,
        )
        logger.info(
            "Registered as worker %s (name=%s, %d agents) user=%s",
            wid,
            self._worker_name,
            len(self.agents),
            self.cfg.user or "<unattributed>",
        )

    async def _report_usage(
        self,
        *,
        task_id: str,
        tool: str,
        session_id: str | None,
        repo: str | None,
        records: list[dict],
    ) -> None:
        """Best-effort POST of per-API-call usage for a finished run.

        Never raises — usage reporting must not affect task outcome.
        """
        if not records:
            return
        body = {
            "task_id": task_id,
            "worker_id": self.cfg.worker_id,
            "session_id": session_id,
            "tool": tool,
            "repo": repo,
            "reporter": self._worker_name or self.cfg.worker_id,
            "records": records,
        }
        try:
            async with await self._http(authed=True) as client:
                resp = await client.post(f"/guilds/{self.cfg.guild_id}/usage", json=body)
                if resp.status_code >= 400:
                    logger.warning(
                        "Usage report for task %s rejected (status %d): %s",
                        task_id,
                        resp.status_code,
                        resp.text[:200],
                    )
        except Exception as exc:
            logger.warning("Usage report for task %s failed: %s", task_id, exc)

    async def _enroll_dnsid(self, data: dict, *, api_key: str | None) -> dict:
        from .dnsid_enrollment import (
            load_issued_identity,
            mint_enrollment_token,
            provision_identity,
        )

        server = (
            self.cfg.dnsid_server
            or os.environ.get("DNSID_SERVER")
            or config_mod.DEFAULT_DNSID_SERVER
        ).rstrip("/")
        directory = Path(self.cfg.work_dir) / ".dnsid"
        domain = self.cfg.dnsid_domain
        if domain and not (directory / "keys.json").is_file():
            raise ValueError(
                "Configured dnsid_domain requires its private signing keys in work_dir/.dnsid/keys.json"
            )
        async with await self._http() as client:
            response = await client.get(f"/guilds/{self.cfg.guild_id}/worker-enrollment-config")
            response.raise_for_status()
            config = response.json()
            if not domain:
                if api_key:
                    domain = await asyncio.to_thread(provision_identity, directory, server, api_key)
                else:
                    domain = await asyncio.to_thread(load_issued_identity, directory, server)
            logger.info("DNSid identity %s requesting enrollment in %s", domain, self.cfg.guild_id)
            token = None
            refresh_at = 0.0
            while True:
                now = asyncio.get_running_loop().time()
                if token is None or now >= refresh_at:
                    issued = await asyncio.to_thread(
                        mint_enrollment_token, directory, domain, config
                    )
                    token = issued.access_token
                    refresh_at = now + max(1, (issued.expires_in or 60) - 30)
                response = await client.post(
                    f"/guilds/{self.cfg.guild_id}/worker-enrollments",
                    json={**data, "dnsid_domain": domain},
                    headers={"Authorization": f"Bearer {token}"},
                )
                response.raise_for_status()
                payload = response.json()
                if payload["status"] == "approved":
                    self.cfg.dnsid_domain = domain
                    return payload
                logger.info("Enrollment %s pending guild owner approval", payload["id"])
                await asyncio.sleep(10)

    async def _fetch_github_token_if_needed(self) -> None:
        """Startup entry point: fetch a token from the backend only if none is configured.

        A statically configured token (config file / PIONEER_GITHUB_TOKEN /
        GITHUB_TOKEN env var) already lives in self.cfg.github_token by the
        time this runs (see config.load_config), so the fetch is skipped and
        the token is never periodically refreshed — see _refresh_github_token.
        """
        if not self.cfg.github_token:
            await self._refresh_github_token()
            self._github_token_dynamic = self.cfg.github_token is not None

        if self.cfg.github_token and not os.environ.get("GITHUB_TOKEN"):
            os.environ["GITHUB_TOKEN"] = self.cfg.github_token
            logger.info("GITHUB_TOKEN set in environment for gh CLI and subprocesses")

    async def _refresh_github_token(self) -> None:
        """Refresh the guild's human fallback token for ambient CLI use.

        Called once at startup by _fetch_github_token_if_needed, and then
        periodically from _idle_puller (gated on _github_token_dynamic) so a
        long-lived worker keeps a valid token — see
        GITHUB_TOKEN_REFRESH_INTERVAL_SECONDS. Unlike the startup path, this
        unconditionally overwrites both self.cfg.github_token and the
        GITHUB_TOKEN env var for ambient CLI calls. Repository reads use
        separate target-specific credentials, never this token as an App identity.
        """
        self._last_github_token_refresh = asyncio.get_event_loop().time()
        try:
            async with await self._http(authed=True) as client:
                resp = await client.get(
                    "/auth/github/token",
                    params={"guild_id": self.cfg.guild_id, "operation": "write"},
                )
            if resp.status_code != 200:
                logger.warning("No GitHub token from backend (status %d)", resp.status_code)
                return
            data = resp.json()
            token = data.get("access_token")
            if not token:
                return
            self.cfg.github_token = token
            os.environ["GITHUB_TOKEN"] = token
            logger.info(
                "Refreshed GitHub token for user %s (token %s)",
                data.get("username"),
                describe_token(token),
            )
            # When the backend is App-authenticated it also returns the
            # bot's git author identity; set it so commits attribute to
            # the App rather than the push token's default identity.
            name = data.get("git_author_name")
            email = data.get("git_author_email")
            if name and email:
                await git_ops.set_git_identity(name, email)
                logger.info("Git author identity set to %s <%s>", name, email)
        except Exception as exc:
            logger.warning("Could not fetch GitHub token: %s", exc)

    async def _task_github_token(
        self,
        task_id: str | None = None,
        *,
        operation: Literal["read", "review", "write"],
        repo: str | None = None,
    ) -> str:
        """Fetch authoritative backend-selected credentials; never use ambient fallback."""
        params = {"guild_id": self.cfg.guild_id, "operation": operation}
        if task_id is not None:
            params["task_id"] = task_id
        if repo is not None:
            params["repo"] = repo
        async with await self._http(authed=True) as client:
            resp = await client.get(
                "/auth/github/token",
                params=params,
            )
        resp.raise_for_status()
        data = resp.json()
        token = data.get("access_token")
        if not isinstance(token, str) or not token.strip():
            raise ValueError("Backend did not return a GitHub access token")
        logger.info(
            "Task %s GitHub credentials received operation=%s repo=%s username=%s token_present=%s",
            task_id,
            operation,
            repo,
            data.get("username"),
            bool(token),
        )
        return token

    async def _task_commit_identity(
        self, task_id: str
    ) -> tuple[tuple[str, str] | None, tuple[str, str] | None]:
        """Fetch (author, committer) for *task_id*: triggering user + App bot.

        Best-effort; ``(None, None)`` leaves commits on the default identity.
        """
        try:
            async with await self._http(authed=True) as client:
                resp = await client.get(
                    "/auth/github/task-identity",
                    params={"guild_id": self.cfg.guild_id, "task_id": task_id},
                )
            if resp.status_code != 200:
                logger.warning("No task commit identity (status %d)", resp.status_code)
                return None, None
            data = resp.json()
        except Exception as exc:
            logger.warning("Could not fetch task commit identity: %s", exc)
            return None, None

        def pair(key: str) -> tuple[str, str] | None:
            v = data.get(key) or {}
            return (v["name"], v["email"]) if v.get("name") and v.get("email") else None

        return pair("author"), pair("committer")

    def _apply_local_env_overrides(self) -> None:
        """Apply shared env from pioneer-worker.toml to this worker process."""
        for key, value in self.cfg.env.items():
            os.environ[key] = value

    async def _fetch_guild_env_vars(self) -> None:
        """Fetch guild-level env vars from foreman config and apply to the process environment.

        Only sets vars not already present — docker-provided env vars take precedence
        so production deployments aren't overridden unexpectedly.
        """
        try:
            async with await self._http(authed=True) as client:
                resp = await client.get(f"/guilds/{self.cfg.guild_id}/foreman/env-vars")
            if resp.status_code != 200:
                logger.debug(
                    "Foreman env vars: status %d (no vars or not auth'd)", resp.status_code
                )
                return
            payload = resp.json()
            env_vars = payload.get("env_vars", [])
            applied = 0
            for item in env_vars:
                key = item.get("key", "")
                value = item.get("value")
                if not key or value is None or key in self._enrollment_env_keys:
                    continue
                if key not in os.environ:
                    os.environ[key] = value
                    applied += 1
                    logger.info("Applied foreman env var: %s (len=%d)", key, len(str(value)))
                else:
                    logger.debug("Skipping foreman env var %s (already set in environment)", key)
            if applied:
                logger.info("Applied %d foreman env var(s) to process environment", applied)

            # Per-tool env vars stay scoped: stored here, never dumped into
            # os.environ, and merged in only when the matching tool is spawned.
            self._tool_env = {}
            for tool, items in (payload.get("tool_env_vars") or {}).items():
                scoped: dict[str, str] = {}
                for item in items or []:
                    key = item.get("key", "")
                    value = item.get("value")
                    if key and value is not None:
                        scoped[key] = value
                if scoped:
                    self._tool_env[tool] = scoped
                    logger.info("Loaded %d scoped env var(s) for tool %r", len(scoped), tool)
            for tool, scoped in self.cfg.tool_env.items():
                self._tool_env.setdefault(tool, {}).update(scoped)
        except Exception as exc:
            logger.warning("Could not fetch foreman env vars: %s", exc)

    def _env_for_tool(self, tool: str) -> dict[str, str]:
        """Return the environment a *tool*'s runner subprocess should inherit.

        Base process env (which already carries the shared foreman env_vars)
        overlaid with local shared env and the tool's own scoped vars. Scoped
        vars win so one tool can override a shared default without affecting others.
        """
        env = dict(os.environ)
        env.update(self.cfg.env)
        env.update(self._tool_env.get(tool, {}))
        for key in self._enrollment_env_keys:
            env.pop(key, None)
        if self.cfg.worker_id and self.cfg.auth_token:
            env["PIONEER_AUTH_TOKEN"] = self.cfg.auth_token
        # BEDROCK_ROLE_ARN: point the Bedrock-capable CLIs at their role's private
        # profile (bedrock_role.py). Scoped to their subprocess env, so the worker's
        # own AWS calls (the S3 session-log sync) keep the task role.
        if tool in _BEDROCK_ROLE_TOOLS:
            apply_bedrock_role(env)
        return env

    async def _check_gh_auth(self) -> None:
        """Run `gh auth status` and log the result as a startup health check."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "gh",
                "auth",
                "status",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except FileNotFoundError:
            logger.warning("gh CLI not found — PR creation via gh will not work")
            return
        except Exception as exc:
            logger.warning("gh auth status spawn failed: %s", exc)
            return

        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        except TimeoutError:
            logger.warning("gh auth status timed out after 10s")
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
                await proc.wait()
            return

        # gh masks most of the token; drop whatever token-shaped prefix remains.
        output = redact_secrets(stdout.decode(errors="replace").strip())
        if proc.returncode == 0:
            logger.info("gh auth status: authenticated\n%s", output)
        else:
            logger.warning("gh auth status: NOT authenticated (rc=%d)\n%s", proc.returncode, output)

    async def _check_codex_doctor(self) -> None:
        """Run `codex doctor` as a non-fatal startup diagnostic."""
        if not self.cfg.codex_doctor:
            logger.info("codex doctor skipped by config")
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                self.cfg.codex_path,
                "doctor",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except FileNotFoundError:
            logger.warning("codex CLI not found at %r — Codex tasks will fail", self.cfg.codex_path)
            return
        except Exception as exc:
            logger.warning("codex doctor spawn failed: %s", exc)
            return

        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20.0)
        except TimeoutError:
            logger.warning("codex doctor timed out after 20s")
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
                await proc.wait()
            return

        output = stdout.decode(errors="replace").strip()
        if proc.returncode == 0:
            logger.info("codex doctor: ok\n%s", output)
        else:
            logger.warning("codex doctor: failed (rc=%d)\n%s", proc.returncode, output)

    async def _tool_has_credentials(self, name: str) -> bool:
        """Return True if *name* has usable credentials in the environment.

        Credentials belong in the guild env vars now (applied by
        _fetch_guild_env_vars before detection). A tool missing its credentials
        is dropped from the available-tools list with a warning rather than
        launched and failed per-task. This holds for pi too: it needs a provider
        credential like the others, so an unconfigured pi is dropped instead of
        becoming a task-swallowing default.
        """
        runner = self._runners.get(name)
        if runner is None:
            return False
        env = self._env_for_tool(name)
        models = await runner.list_models(env)
        if models:
            self._tool_models[name] = models
        else:
            self._tool_models.pop(name, None)
        return await runner.probe_credentials(env)

    def _tool_paths(self) -> dict[str, str]:
        """Each registered runner's configured binary path, keyed by tool name."""
        return {name: runner.binary_path for name, runner in self._runners.items()}

    async def _ensure_tools_installed(self) -> None:
        """Install any missing AI coding CLIs before probing PATH for them.

        Worker images no longer bake in claude/codex/pi (see the `worker` stage
        in the root Dockerfile); each is npm-installed here on first use in a
        given container and left alone on every later call, since a tool
        already resolvable via its configured path/PATH entry is skipped.
        """
        targets = (
            self.cfg.install_tools
            if self.cfg.install_tools is not None
            else self.cfg.tools
            if self.cfg.tools is not None
            else list(tool_installer.ALL_TOOLS)
        )
        if not targets:
            return
        await tool_installer.ensure_tools_installed(targets, tool_paths=self._tool_paths())

    async def _detect_available_tools(self) -> None:
        """Populate self._available_tools from runner binaries on PATH + credentials.

        When cfg.tools is set, only the listed names are probed; when None (default)
        all known tool binaries are probed. A tool is available only if its binary
        is present AND it has usable credentials — otherwise it is dropped with a
        warning telling the operator to set the credential in the guild env vars.
        """
        import shutil

        def _is_executable(path: str) -> bool:
            """Return True if *path* resolves to an executable file.

            For bare names (no path separator) uses shutil.which to search PATH.
            For paths containing a separator, falls back to a direct file check
            when shutil.which returns None (handles relative and absolute paths
            that aren't on PATH).
            """
            if shutil.which(path):
                return True
            if os.sep in path or (os.altsep and os.altsep in path):
                try:
                    return os.path.isfile(path) and os.access(path, os.X_OK)
                except OSError:
                    return False
            return False

        candidates = self.cfg.tools if self.cfg.tools is not None else list(self._runners)

        tools: list[str] = []
        for name in candidates:
            runner = self._runners.get(name)
            if runner is None:
                logger.warning("Unknown tool %r in --tools list; skipping", name)
                continue
            binary = runner.binary_path
            if not _is_executable(binary):
                logger.warning(
                    "Tool %r not found on PATH (checked %r); excluding from available tools",
                    name,
                    binary,
                )
                continue
            if not await self._tool_has_credentials(name):
                logger.warning(
                    "Tool %r has no credentials (set %s in the guild env vars); "
                    "excluding from available tools",
                    name,
                    runner.credential_hint,
                )
                continue
            tools.append(name)
        self._available_tools = tools
        logger.info("Available tools: %s", tools or ["(none)"])

    # ------------------------------------------------------------------ Control API
    def _status_snapshot(self) -> dict:
        """Point-in-time view of the worker, served by the control API."""
        return {
            "workerId": self.cfg.worker_id,
            "workerName": self._worker_name,
            "guildId": self.cfg.guild_id,
            "repos": self._broadcast_repos,
            "joined": self._joined,
            "shuttingDown": self._shutdown_event.is_set(),
            "agents": [
                {
                    "agentId": s.id,
                    "agentName": s.name,
                    "state": s.state,
                    "activity": s.activity,
                    "taskId": s.current_task_id,
                }
                for s in self.agents
            ],
            "knownTaskIds": sorted(self._known_task_ids),
            "queueDepth": self.task_queue.qsize(),
        }

    def _build_injected_task(self, body: dict) -> dict:
        """Translate a control-API POST body into a task-queue dict."""
        task_id = body.get("id") or body.get("taskId") or _gen_id("t-")
        task: dict = {
            "id": task_id,
            "worker_id": self.cfg.worker_id,
            "guild_id": self.cfg.guild_id,
            "name": body.get("name", ""),
            "description": body.get("description", ""),
            "tool": body.get("tool", "claude"),
            "phase": body.get("phase", "execute"),
            "issue_number": body.get("issueNumber"),
            "issue_repo": body.get("issueRepo"),
            "pr_number": body.get("prNumber"),
            "pr_repo": body.get("prRepo"),
            "pr_head_ref": body.get("branch"),
            "pr_url": body.get("prUrl"),
            "head_sha": body.get("headSha"),
            "repos": body.get("repos") or [],
        }
        if body.get("followupInstructions"):
            task["followup_instructions"] = body["followupInstructions"]
        if body.get("followupBranch"):
            task["followup_branch"] = body["followupBranch"]
        return task

    def _assignment_capacity_reason(self, task: dict) -> str | None:
        """Return None if a pushed assignment can run now, else the rejection reason."""
        task_id = task.get("id")
        target_agent_id = task.get("target_agent_id")
        queued = self.task_queue.qsize()
        active = sum(1 for slot in self.agents if slot.current_task_id is not None)
        if target_agent_id:
            slot = next((s for s in self.agents if s.agent_id == target_agent_id), None)
            if slot is None:
                return f"target agent {target_agent_id} is not part of this worker"
            if slot.current_task_id is not None or slot.state != "idle":
                return f"target agent {target_agent_id} is busy"
            if queued:
                return f"worker already has {queued} queued task(s)"
            return None
        capacity = len(self.agents)
        reserved = active + queued
        if reserved >= capacity:
            return f"all {capacity} agent slot(s) are busy or reserved ({active} active, {queued} queued)"
        if task_id in self._cancelled_tasks:
            return f"task {task_id} is cancelled"
        return None

    def _mark_cancelled(self, task_id: str) -> None:
        """Record *task_id* as cancelled, evicting the oldest entry past the cap."""
        self._cancelled_tasks.pop(task_id, None)
        self._cancelled_tasks[task_id] = None
        while len(self._cancelled_tasks) > _MAX_CANCELLED_TASKS:
            self._cancelled_tasks.pop(next(iter(self._cancelled_tasks)))

    def _clear_cancelled(self, task_id: str) -> None:
        """Drop *task_id*'s cancellation once it has been acted on.

        Cancellation applies to the dispatch in flight, not to the task id
        forever: leaving the entry in place made the worker refuse that task
        permanently, even on a fresh foreman re-assignment.
        """
        self._cancelled_tasks.pop(task_id, None)

    async def _reject_assignment(self, task_id: str, reason: str) -> None:
        logger.warning("Rejecting task %s: %s", task_id, reason)
        self._known_task_ids.discard(task_id)
        await self._send(
            {
                "type": "task-rejected",
                "workerId": self.cfg.worker_id,
                "taskId": task_id,
                "reason": reason,
            }
        )

    async def _inject_task(self, body: dict) -> dict:
        """Enqueue a task supplied over the control API (foreman bypass)."""
        if not body.get("description") and not body.get("followupInstructions"):
            return {"error": "description (or followupInstructions) is required"}
        task = self._build_injected_task(body)
        task_id = task["id"]
        if task_id in self._known_task_ids:
            return {"error": f"task {task_id!r} already known to this worker"}
        self._known_task_ids.add(task_id)
        await self.task_queue.put(task)
        logger.info("Control API injected task %s: %s", task_id, task["description"][:80])
        return {"ok": True, "taskId": task_id, "queueDepth": self.task_queue.qsize()}

    def _start_control_api(self) -> None:
        if self.cfg.api_port is None:
            return
        self._control_server = ControlServer(self, host=self.cfg.api_host, port=self.cfg.api_port)
        try:
            self._control_server.start()
        except OSError:
            self._control_server = None

    def _stop_control_api(self) -> None:
        if self._control_server is not None:
            self._control_server.stop()
            self._control_server = None

    async def _fetch_pending_tasks(self) -> list[dict]:
        async with await self._http() as client:
            resp = await client.get(
                f"/guilds/{self.cfg.guild_id}/workers/{self.cfg.worker_id}/tasks"
            )
            resp.raise_for_status()
            tasks = resp.json()
        return [t for t in tasks if t.get("state") in ("pending", "working")]

    # ------------------------------------------------------------------ WS helpers
    async def _send(self, payload: dict) -> None:
        await self.ws.send(payload)

    async def _emit(self, line: str, detail: dict | None = None, level: str = LEVEL_WORKER) -> None:
        """Emit a worker-level log line.

        ``level`` classifies the line semantically (see the ``LEVEL_*``
        constants) so the frontend can style it without parsing text prefixes.
        Worker-level lines default to ``LEVEL_WORKER``.
        """
        msg: dict = {
            "type": "terminal-output",
            "workerId": self.cfg.worker_id,
            "line": line,
            "timestamp": _now_iso(),
        }
        if level and level != LEVEL_INFO:
            msg["level"] = level
        if detail:
            msg["detail"] = detail
        await self._send(msg)

    def _task_emit(self, task_id: str, slot: Agent):
        """Return an emit function scoped to a task and agent slot."""

        async def _emit_task(
            line: str, detail: dict | None = None, level: str = LEVEL_INFO
        ) -> None:
            msg: dict = {
                "type": "terminal-output",
                "workerId": self.cfg.worker_id,
                "agentId": slot.agent_id,
                "taskId": task_id,
                "line": line,
                "timestamp": _now_iso(),
            }
            if level and level != LEVEL_INFO:
                msg["level"] = level
            if detail:
                msg["detail"] = detail
            await self._send(msg)
            # Emit a granular agent-state update when activity changes
            if detail:
                new_activity = detail.get("activity")
                if new_activity and new_activity != slot.activity:
                    slot.activity = new_activity
                    await self._emit_agent_state(slot)

        return _emit_task

    async def _inject_worker_message(self, text: str, task_id: str | None) -> None:
        """Write *text* to the stdin of the agent running *task_id*.

        A worker runs up to ``max_agents`` tasks concurrently, so "the running
        agent" is ambiguous. With a task id we target exactly that agent. Without
        one we deliver only when a single agent is running — picking arbitrarily
        would inject one task's instructions into an unrelated task's session,
        which is worse than not delivering at all.
        """
        if task_id and task_id in self._interactive_queues:
            await self._interactive_queues[task_id].put(text)
            await self._emit(f"Message queued for {task_id}")
            return

        running = [s for s in self.agents if s.current_claude]
        if task_id:
            target = next((s for s in running if s.current_task_id == task_id), None)
            if target is None:
                logger.info(
                    "worker-message for task %s: no agent running it here (running=%s); dropping",
                    task_id,
                    [s.current_task_id for s in running] or "none",
                )
                return
        elif len(running) == 1:
            target = running[0]
        elif not running:
            logger.debug("worker-message: no agent running; dropping")
            return
        else:
            tasks = ", ".join(str(s.current_task_id) for s in running)
            logger.warning(
                "worker-message without a taskId while %d agents are running (%s); dropping",
                len(running),
                tasks,
            )
            await self._emit(
                f"Message not delivered — {len(running)} tasks are running ({tasks}). "
                "Send it to a specific task."
            )
            return

        handle = target.current_claude
        if handle is None:
            return
        delivered = await handle.send_message(text)
        if delivered:
            await self._emit(f"Message delivered to {target.current_task_id}")
        else:
            logger.warning(
                "Failed to inject message into %s (stdin closed?)", target.current_task_id
            )

    async def _reply_pi_ui(self, task_id: str, response: dict) -> None:
        target = next((s for s in self.agents if s.current_task_id == task_id), None)
        if target is None or not isinstance(target.current_claude, pi_runner.PiProcess):
            return
        delivered = await target.current_claude.reply_ui(response)
        # Acknowledge without persisting potentially sensitive dialog input.
        event = {
            "type": "extension_ui_resolved",
            "id": response.get("id"),
            "status": "answered" if delivered else "unavailable",
        }
        await self._task_emit(task_id, target)(
            "[pi] Dialog answered" if delivered else "[pi] Dialog unavailable or expired",
            {"toolType": "pi_json", "event": event},
        )

    async def _emit_agent_state(self, slot: Agent) -> None:
        """Broadcast the slot's full identity + runtime state.

        Every ``agent-state`` frame carries workerId/agentId/taskId so the
        frontend can map a task row to the slot that owns it without
        falling back to ambiguous worker-level matching.
        """
        await self._send(
            {
                "type": "agent-state",
                "workerId": self.cfg.worker_id,
                "agentId": slot.agent_id,
                "taskId": slot.current_task_id,
                "state": slot.state,
                "activity": slot.activity,
            }
        )

    async def _set_state(self, state: str, agent: Agent) -> None:
        agent.state = state
        if state != "working":
            agent.activity = None
        # Idle/offline slots aren't working anything; drop the task link so the
        # frontend can match `agent.taskId === task.id` without picking up a
        # stale association from the previous run.
        if state in ("idle", "offline"):
            agent.current_task_id = None
        await self._emit_agent_state(agent)

    async def _join(self) -> None:
        for agent in self.agents:
            await self._send(
                {
                    "type": "join",
                    "agentId": agent.id,
                    "agentName": agent.name,
                    "agentType": "worker",
                    "workerId": self.cfg.worker_id,
                }
            )

    async def _emit_welcome(self) -> None:
        await self._emit("Online. Watching for tasks.")

    async def _send_worker_register(self) -> None:
        """Announce the worker; the backend fires the Foreman's worker-online
        trigger off this, so only send it once every slot can accept work."""
        # Derive primary tool from config or first detected tool.
        primary_tool = self.cfg.tool or (
            self._available_tools[0] if self._available_tools else None
        )
        msg: dict = {
            "type": "worker-register",
            "workerId": self.cfg.worker_id,
            "repos": self._broadcast_repos,
            "org": self.cfg.org,
            "tools": self._available_tools,
            "models": self._tool_models,
            "hostname": self._hostname(),
        }
        if self.cfg.user:
            msg["user"] = self.cfg.user
        if self.cfg.provider:
            msg["provider"] = self.cfg.provider
        if primary_tool:
            msg["tool"] = primary_tool
        await self._send(msg)

    async def _on_ws_reconnect(self) -> None:
        """Re-announce ourselves after the WebSocket reconnects.

        The backend marks every joined agent offline when the socket closes, so
        without this the frontend sees the worker as offline forever even though
        the worker is back online and listening.
        """
        if not self._joined:
            # Auth hasn't completed yet — don't expose agents to the backend.
            logger.info("WebSocket reconnected during pre-auth phase; skipping join")
            return
        logger.info("WebSocket reconnected — re-sending join and agent states")
        await self._join()
        if self._slots_ready:
            await self._send_worker_register()
        # `join` resets each agent to idle in the backend. Re-send the actual
        # state so a mid-task reconnect doesn't show us as idle while we work.
        for slot in self.agents:
            if slot.state and slot.state != "idle":
                await self._emit_agent_state(slot)
        # Do not pull tasks from REST here. The backend replays assigned
        # pending/working tasks as task-assigned messages during join, and the
        # worker should not maintain its own backlog source that can race WS
        # delivery and enqueue the same task twice.

    async def _task_update(
        self, task_id: str, *, agent: Agent | None = None, **fields: object
    ) -> None:
        payload: dict = {
            "type": "task-update",
            "workerId": self.cfg.worker_id,
            "taskId": task_id,
            **fields,
        }
        # Include the agent identity so the UI can map task→agent unambiguously
        # when a worker runs multiple concurrent agents (workerId is shared).
        if agent is not None:
            payload["agentId"] = agent.agent_id
        await self._send(payload)

    async def _initiate_shutdown(self, reason: str) -> None:
        """Begin a graceful shutdown.

        Idle agents wake up and exit; busy agents finish their current claude
        run and then return to idle (the post-task follow-up window is gone —
        the foreman now drives follow-ups by re-queueing the task). Safe to
        call multiple times.
        """
        if self._shutdown_event.is_set():
            return
        self._shutdown_event.set()
        self._shutdown_reason = reason
        logger.info("Graceful shutdown initiated: %s", reason)
        try:
            await self._emit(
                f"Shutdown requested ({reason}). Idle agents stopping; "
                "busy agents will finish their current task."
            )
        except Exception as exc:
            logger.debug("emit during shutdown failed (ignored): %s", exc)
        # Wake idle agents waiting on task_queue.get()
        for _ in self.agents:
            self.task_queue.put_nowait(_SHUTDOWN_SENTINEL)
        # Wake interactive sessions waiting for the next human message so they
        # pause (task stays open) instead of blocking shutdown forever (#1686).
        for iq in self._interactive_queues.values():
            iq.put_nowait(_SHUTDOWN_SENTINEL)

    def _install_signal_handlers(self) -> None:
        """Wire SIGINT/SIGTERM to graceful shutdown. Second signal force-exits."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._on_signal, sig)
            except NotImplementedError:
                logger.debug("Signal handler for %s not available on this platform", sig)

    def _on_signal(self, sig: signal.Signals) -> None:
        loop = asyncio.get_running_loop()
        if self._shutdown_event.is_set():
            # User pressed Ctrl-C twice — fall back to default handler.
            logger.warning("Received %s during shutdown — forcing exit", sig.name)
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)
            os.kill(os.getpid(), sig)
            return
        logger.info(
            "Received %s — initiating graceful shutdown (signal again to force)",
            sig.name,
        )
        loop.create_task(self._initiate_shutdown(f"signal {sig.name}"))

    async def _notify_offline(self) -> None:
        """Send an explicit worker-disconnect message before the WebSocket closes.

        Called from the run() finally block inside an anyio.CancelScope(shield=True)
        so the message is delivered even when the task is being cancelled.
        """
        try:
            await self._send(
                {
                    "type": "worker-disconnect",
                    "workerId": self.cfg.worker_id,
                    "reason": self._shutdown_reason,
                }
            )
        except Exception as exc:
            logger.debug("worker-disconnect send failed (ignored): %s", exc)

    # ------------------------------------------------------------------ Main loop
    async def run(self) -> None:
        with lock_worker_directories(self.cfg):
            await self._run()

    async def _run(self) -> None:
        logger.info(
            "Worker starting: guild=%s backend=%s repos=%s worker_id=%s",
            self.cfg.guild_id,
            self.cfg.backend_url,
            self.cfg.repos,
            self.cfg.worker_id or "<unregistered>",
        )
        logger.info(
            "Paths: repos_dir=%s work_dir=%s pull_interval=%.1fs max_turns=%s"
            " max_agents=%d claude=%s codex=%s codex_args=%s pi=%s",
            self.cfg.repos_dir,
            self.cfg.work_dir,
            self.cfg.pull_interval,
            self.cfg.claude_max_turns,
            self.cfg.max_agents,
            self.cfg.claude_path,
            self.cfg.codex_path,
            self.cfg.codex_args,
            self.cfg.pi_path,
        )

        self._loop = asyncio.get_running_loop()
        self._install_signal_handlers()
        self._start_control_api()
        self._apply_local_env_overrides()

        await self._register()
        assert self.cfg.worker_id, "worker_id must be set after registration"

        # Guarantee PIONEER_BACKEND_URL is in the environment even when
        # backend_url came from the config file rather than the env var —
        # skills (e.g. worker/skills/debug-query) rely on it being set for
        # every spawned claude subprocess.
        os.environ.setdefault("PIONEER_BACKEND_URL", self.cfg.backend_url)

        await self._fetch_github_token_if_needed()
        await self._fetch_guild_env_vars()
        # Log what this worker received, once every source has landed (container
        # env, config, fetched shared vars, per-tool overrides). Keys only —
        # never values — so credentials don't reach the logs.
        logger.info(
            "Worker received: tool=%s provider=%s pi_model=%s tools=%s max_agents=%d"
            " env_keys=%s tool_env_keys=%s",
            self.cfg.tool,
            self.cfg.provider,
            self.cfg.pi_model,
            self.cfg.tools,
            self.cfg.max_agents,
            sorted(os.environ.keys()),
            {tool: sorted(v.keys()) for tool, v in self._tool_env.items()},
        )
        await self._refresh_github_repos()
        await self._check_gh_auth()
        await self._ensure_tools_installed()
        await self._check_codex_doctor()

        logger.info("Connecting to backend WebSocket at %s", self.cfg.ws_url)
        self.ws.on_reconnect = self._on_ws_reconnect
        await self.ws.connect()

        # Detect tools after guild env vars are applied so credential-gated tools
        # (claude, codex) see their keys. A tool missing credentials is dropped
        # with a warning rather than launched per-task and failed.
        listener = asyncio.create_task(self._listen())
        await self._detect_available_tools()

        await self._join()
        self._joined = True
        logger.info(
            "Joined guild %s — worker_id=%s agents=%d",
            self.cfg.guild_id,
            self.cfg.worker_id,
            len(self.agents),
        )

        if self.cfg.repos:
            logger.info("Cloning/fetching %d configured repo(s) at startup", len(self.cfg.repos))
            read_tokens = {
                repo: await self._task_github_token(repo=repo, operation="read")
                for repo in self.cfg.repos
            }
            await asyncio.gather(
                *(
                    git_ops.ensure_repo(self.cfg.repos_dir, repo, read_tokens[repo])
                    for repo in self.cfg.repos
                )
            )

        # Reclaim any worktrees the previous incarnation of this worker left
        # behind. Tasks within the TTL window are re-registered so a follow-up
        # arriving for them can reuse the existing checkout.
        # Guard with a timeout: a git lock left by a crashed process can make
        # prune/remove hang indefinitely, blocking the entire startup sequence.
        try:
            await asyncio.wait_for(self._initial_worktree_sweep(), timeout=30.0)
        except TimeoutError:
            logger.warning("Worktree startup sweep timed out after 30s — skipping")

        await self._emit_welcome()
        for slot in self.agents:
            await self._set_state("idle", slot)

        # Task delivery is server-push only: the backend replays any already
        # assigned pending/working tasks during join. Avoid an initial REST pull
        # here; it can race the WS replay/assignment and duplicate work across
        # multiple local agent slots.
        runners = [asyncio.create_task(self._agent_loop(slot)) for slot in self.agents]
        self._slots_ready = True
        await self._send_worker_register()
        puller = asyncio.create_task(self._idle_puller())
        sweeper = asyncio.create_task(self._worktree_sweeper())
        s3_syncer = asyncio.create_task(self._s3_syncer()) if self.cfg.s3_bucket else None
        aux_tasks = [listener, puller, sweeper, *([] if s3_syncer is None else [s3_syncer])]
        try:
            # Wait for either: all runners exit (graceful shutdown), or one of
            # the auxiliary tasks crashes (unexpected).
            done, _pending = await asyncio.wait(
                [*aux_tasks, *runners],
                return_when=asyncio.FIRST_COMPLETED,
            )
            # Surface any non-cancellation exception that fired first.
            first_exc: BaseException | None = None
            for t in done:
                if t.cancelled():
                    continue
                exc = t.exception()
                if exc is not None and not isinstance(exc, asyncio.CancelledError):
                    first_exc = exc
                    break

            # Make sure shutdown is signalled so the rest of the loops drain.
            if not self._shutdown_event.is_set():
                reason = "task crashed" if first_exc else "task exited"
                await self._initiate_shutdown(reason)

            # The agent loops drain themselves: idle ones exit on the shutdown
            # sentinel, busy ones finish their current task first. Keep the
            # listener alive until they are done — it answers the backend's
            # liveness worker-ping (an unanswered probe marks the worker and
            # its working agents offline) and delivers task-cancel/redirect
            # messages for the tasks still running. Other aux loops exit on
            # their own via the shutdown event, so cancel only those.
            for t in aux_tasks:
                if t is not listener:
                    t.cancel()

            await asyncio.gather(*runners, return_exceptions=True)
            listener.cancel()
            await asyncio.gather(*aux_tasks, return_exceptions=True)

            if first_exc is not None:
                raise first_exc
        finally:
            if self.cfg.s3_bucket:
                with anyio.CancelScope(shield=True):
                    try:
                        logger.info("Running final S3 sync before shutdown")
                        await asyncio.wait_for(
                            s3_uploader.sync_paths(
                                bucket=self.cfg.s3_bucket,
                                prefix=self.cfg.s3_prefix,
                                paths=self.cfg.s3_paths,
                            ),
                            timeout=60.0,
                        )
                    except TimeoutError:
                        logger.warning("Final S3 sync timed out after 60s")
                    except Exception as exc:
                        logger.warning("Final S3 sync failed: %s", exc)
            with anyio.CancelScope(shield=True):
                await self._notify_offline()
            logger.info("Worker shutting down; closing WebSocket")
            await self.ws.close()
            self._stop_control_api()

    # ------------------------------------------------------------------ Listener
    async def _listen(self) -> None:
        logger.info("Listener started")
        # Message types safe to process before _join() completes. Everything else
        # (task assignments, follow-ups, redirects, etc.) must wait until we've
        # actually joined, otherwise we'd start work before the backend sees us
        # online.
        _PRE_JOIN_ALLOWED = {"pong", "worker-message", "task-assigned"}
        async for msg in self.ws.messages():
            mtype = msg.get("type")
            logger.debug("WS message: type=%s keys=%s", mtype, list(msg.keys()))

            try:
                if not self._joined and mtype not in _PRE_JOIN_ALLOWED:
                    logger.debug("Dropping %s message received before join", mtype)
                    continue

                if mtype == "pong":
                    # Generic ping reply from the backend; nothing to do.
                    continue

                if mtype == "worker-ping":
                    target = msg.get("workerId")
                    if target and target != self.cfg.worker_id:
                        continue
                    await self._send(
                        {
                            "type": "worker-pong",
                            "workerId": self.cfg.worker_id,
                            "timestamp": _now_iso(),
                        }
                    )
                    continue

                if mtype == "task-assigned":
                    if msg.get("workerId") != self.cfg.worker_id:
                        continue
                    task_id = msg.get("taskId")
                    if not task_id or task_id in self._known_task_ids:
                        continue
                    desc_preview = (msg.get("description") or "")[:80]
                    with contextlib.suppress(Exception):
                        await self._emit(f"Task assigned: {task_id} — {desc_preview}")
                    logger.info("Task assigned: %s — %s", task_id, desc_preview)
                    logger.info(
                        "Task %s metadata received: phase=%s issue_repo=%s pr_number=%s "
                        "pr_repo=%s branch=%s pr_url=%s head_sha=%s",
                        task_id,
                        msg.get("phase"),
                        msg.get("issueRepo"),
                        msg.get("prNumber"),
                        msg.get("prRepo"),
                        msg.get("branch"),
                        msg.get("prUrl"),
                        msg.get("headSha"),
                    )
                    task = {
                        "id": task_id,
                        "worker_id": self.cfg.worker_id,
                        "guild_id": self.cfg.guild_id,
                        "name": msg.get("name", ""),
                        "description": msg.get("description", ""),
                        "tool": msg.get("tool", "claude"),
                        "task_type": msg.get("taskType") or msg.get("task_type") or "standard",
                        "target_agent_id": msg.get("targetAgentId"),
                        "model": msg.get("model"),
                        "provider": msg.get("provider"),
                        "phase": msg.get("phase", "execute"),
                        "issue_number": msg.get("issueNumber"),
                        "issue_repo": msg.get("issueRepo"),
                        "pr_number": msg.get("prNumber"),
                        "pr_repo": msg.get("prRepo"),
                        # PR head ref/URL/SHA as known at assignment time — informational
                        # only. Review checkout still re-resolves the head branch live via
                        # pr_repo/pr_number (see _execute_task) rather than trusting these,
                        # since the PR may have moved since the webhook fired.
                        "pr_head_ref": msg.get("branch"),
                        "pr_url": msg.get("prUrl"),
                        "head_sha": msg.get("headSha"),
                        "repos": msg.get("repos") or [],
                        "guild_pre_agents_prompt": msg.get("guildPreAgentsPrompt"),
                    }
                    if reason := self._assignment_capacity_reason(task):
                        await self._reject_assignment(task_id, reason)
                        continue
                    self._known_task_ids.add(task_id)
                    await self.task_queue.put(task)

                elif mtype == "pi-ui-response":
                    if msg.get("workerId") == self.cfg.worker_id and msg.get("taskId"):
                        response = msg.get("response")
                        if isinstance(response, dict):
                            await self._reply_pi_ui(msg["taskId"], response)

                elif mtype == "worker-message":
                    if msg.get("workerId") != self.cfg.worker_id:
                        continue
                    text = msg.get("message", "")
                    if text:
                        await self._inject_worker_message(text, msg.get("taskId"))

                elif mtype == "worker-outdated":
                    if msg.get("workerId") not in (None, self.cfg.worker_id):
                        continue
                    # The backend noticed this worker is running an older version.
                    # Informational only — the worker keeps running its current work.
                    reason = msg.get("reason", "version mismatch")
                    with contextlib.suppress(Exception):
                        await self._emit(
                            f"Backend reports this worker is out of date ({reason}); continuing"
                        )
                    logger.info(
                        "Backend reports this worker is out of date (%s); continuing", reason
                    )

                elif mtype == "task-followup":
                    if msg.get("workerId") != self.cfg.worker_id:
                        continue
                    task_id = msg.get("taskId")
                    if not task_id:
                        continue
                    instructions = msg.get("instructions", "")
                    # The follow-up window inside _execute_task is gone — workers
                    # return to the idle pool right after task-complete. A
                    # follow-up is now a fresh enqueue: reuse the existing
                    # worktree if it's still on disk, otherwise attach one to the
                    # branch the original worker pushed.
                    with contextlib.suppress(Exception):
                        await self._emit(f"Follow-up received for {task_id}: {instructions[:80]}")
                    logger.info("Follow-up received for task %s: %s", task_id, instructions[:80])
                    task = {
                        "id": task_id,
                        "worker_id": self.cfg.worker_id,
                        "guild_id": self.cfg.guild_id,
                        "name": msg.get("name", ""),
                        "description": msg.get("description", "") or instructions,
                        "tool": msg.get("tool", "claude"),
                        "model": msg.get("model"),
                        "provider": msg.get("provider"),
                        "phase": msg.get("phase", "execute"),
                        "issue_number": msg.get("issueNumber"),
                        "issue_repo": msg.get("issueRepo"),
                        "pr_number": msg.get("prNumber"),
                        "pr_repo": msg.get("prRepo"),
                        "repos": msg.get("repos") or [],
                        "followup_instructions": instructions,
                        "followup_branch": msg.get("branch", ""),
                        "session_id": msg.get("sessionId"),
                        "create_pr": bool(msg.get("createPr")),
                    }
                    if reason := self._assignment_capacity_reason(task):
                        await self._reject_assignment(task_id, reason)
                        continue
                    self._known_task_ids.add(task_id)
                    await self.task_queue.put(task)

                elif mtype == "task-finalize":
                    if msg.get("workerId") != self.cfg.worker_id:
                        continue
                    task_id = msg.get("taskId")
                    if not task_id:
                        continue
                    removed = False
                    # A webhook can finalize a task while its runner still owns the checkout.
                    active = any(s.current_task_id == task_id for s in self.agents)
                    if msg.get("outcome") == "done" and not active and self.task_queue.empty():
                        try:
                            token = await self._task_github_token(task_id, operation="read")
                            removed = await self.worktrees.finalize(
                                task_id, branch=msg.get("branch") or "", token=token
                            )
                        except Exception:
                            logger.warning(
                                "Task %s: finalize cleanup failed", task_id, exc_info=True
                            )
                    action = "removed" if removed else "retained"
                    with contextlib.suppress(Exception):
                        await self._emit(f"Finalize signal for {task_id} — worktree {action}")
                    logger.info("Finalize signal for task %s — worktree %s", task_id, action)
                    self._clear_cancelled(task_id)

                elif mtype == "task-cancel":
                    if msg.get("workerId") != self.cfg.worker_id:
                        continue
                    task_id = msg.get("taskId")
                    if not task_id:
                        continue
                    with contextlib.suppress(Exception):
                        await self._emit(f"Cancel signal for {task_id}")
                    logger.info("Cancel signal for task %s", task_id)
                    self._mark_cancelled(task_id)
                    # Kill subprocess if this task is currently running
                    active = next((s for s in self.agents if s.current_task_id == task_id), None)
                    if active and active.current_claude:
                        await active.current_claude.terminate()
                        with contextlib.suppress(Exception):
                            await self._emit(f"Terminated subprocess for cancelled task {task_id}")
                        logger.info("Terminated subprocess for cancelled task %s", task_id)
                    # Wake the redirect/cancel-aware inner loop if the task is
                    # mid-run; finalize-time cleanup happens through task-finalize.
                    rq = self._redirect_queues.get(task_id)
                    if rq is not None:
                        await rq.put(_CANCEL_SENTINEL)
                        logger.info("Signalled redirect queue for cancelled task %s", task_id)
                    iq = self._interactive_queues.get(task_id)
                    if iq is not None:
                        await iq.put(_CANCEL_SENTINEL)
                        logger.info("Signalled interactive queue for cancelled task %s", task_id)

                elif mtype == "worker-shutdown":
                    # Targeted at a specific worker, or broadcast (no workerId) to all.
                    target = msg.get("workerId")
                    if target and target != self.cfg.worker_id:
                        continue
                    await self._initiate_shutdown("worker-shutdown message")

                elif mtype == "task-redirect":
                    if msg.get("workerId") != self.cfg.worker_id:
                        continue
                    task_id = msg.get("taskId")
                    instructions = msg.get("instructions", "")
                    if not task_id or not instructions:
                        continue
                    with contextlib.suppress(Exception):
                        await self._emit(f"Redirect for {task_id}: {instructions[:80]}")
                    logger.info("Redirect for task %s: %s", task_id, instructions[:80])
                    active = next((s for s in self.agents if s.current_task_id == task_id), None)
                    if active and active.current_claude:
                        # Subprocess running — SIGTERM it and queue redirect for the
                        # in-flight redirect loop, which resumes claude with the
                        # full prior session id.
                        await active.current_claude.terminate()
                        with contextlib.suppress(Exception):
                            await self._emit(
                                f"Terminated subprocess for redirect of task {task_id}"
                            )
                        logger.info("Terminated subprocess for redirect of task %s", task_id)
                        rq = self._redirect_queues.get(task_id)
                        if rq is not None:
                            await rq.put(instructions)
                    else:
                        rq = self._redirect_queues.get(task_id)
                        if rq is not None:
                            # Subprocess just exited — buffer; the redirect loop
                            # picks the buffered instructions up before returning
                            # the slot to idle.
                            await rq.put(instructions)
                            logger.info(
                                "task-redirect for %s: buffered for in-flight redirect loop",
                                task_id,
                            )
                        else:
                            # Without an existing target, execution would generate a new branch
                            # from the redirect instructions instead of continuing the task.
                            if not msg.get("branch"):
                                await self._reject_assignment(
                                    task_id, "Inactive redirect requires the existing task branch"
                                )
                                continue
                            logger.info(
                                "task-redirect for %s outside an active run — re-queueing as follow-up",
                                task_id,
                            )
                            await self.task_queue.put(
                                {
                                    "id": task_id,
                                    "worker_id": self.cfg.worker_id,
                                    "guild_id": self.cfg.guild_id,
                                    "name": msg.get("name", ""),
                                    "description": msg.get("description", "") or instructions,
                                    "tool": msg.get("tool", "claude"),
                                    "model": msg.get("model"),
                                    "provider": msg.get("provider"),
                                    "task_type": msg.get("taskType") or "standard",
                                    "phase": msg.get("phase", "execute"),
                                    "issue_number": msg.get("issueNumber"),
                                    "issue_repo": msg.get("issueRepo"),
                                    "pr_number": msg.get("prNumber"),
                                    "pr_repo": msg.get("prRepo"),
                                    "repos": msg.get("repos") or [],
                                    "followup_instructions": instructions,
                                    "followup_branch": msg.get("branch", ""),
                                    "session_id": msg.get("sessionId"),
                                }
                            )
            except Exception:
                logger.exception("Error handling WS message type=%s", mtype)

    # ------------------------------------------------------------------ Worktree bookkeeping
    # Thin delegates to self.worktrees, kept as overridable Worker methods:
    # MockWorker overrides the sweepers to no-ops, and tests patch these
    # directly to observe/stub cleanup without reaching into the registry.

    def _touch_task_worktrees(self, task_id: str) -> None:
        """Refresh the activity timestamp for a task's worktrees."""
        self.worktrees.touch(task_id)

    async def _refresh_github_repos(self) -> None:
        """Fetch the guild's repository catalog and update the registered list.

        Static config repos are always included. If cfg.org is set, org repos
        from the API are appended (case-insensitive prefix match on owner).
        Without cfg.org, no API repos are added — the broadcast list stays as
        the static config. If the merged set differs from the current broadcast
        list the backend is notified via worker-register.
        """
        orgs = self.cfg.orgs
        if not orgs:
            # No org configured — nothing to expand; static repos are already broadcast.
            self._last_repo_refresh = asyncio.get_event_loop().time()
            return
        try:
            async with await self._http(authed=True) as client:
                response = await client.get(f"/api/guilds/{self.cfg.guild_id}/repositories")
                response.raise_for_status()
                api_repos = [repo["full_name"] for repo in response.json()]
        except Exception as exc:
            logger.warning("GitHub repo refresh failed for org(s) %s: %s", ",".join(orgs), exc)
            if self._joined:
                await self._emit(f"⚠ GitHub repo list refresh failed for {','.join(orgs)}: {exc}")
            return
        if not api_repos:
            logger.debug("GitHub repo refresh returned empty list; skipping update")
            self._last_repo_refresh = asyncio.get_event_loop().time()
            return

        org_prefixes = tuple(org.lower() + "/" for org in orgs)
        merged = list(self.cfg.repos)
        for r in api_repos:
            if r not in merged and r.lower().startswith(org_prefixes):
                merged.append(r)

        prev_count = len(self._broadcast_repos)
        self._last_repo_refresh = asyncio.get_event_loop().time()

        if set(merged) == set(self._broadcast_repos) and len(merged) == prev_count:
            logger.debug("GitHub repo list unchanged (%d repos)", prev_count)
            return

        self._broadcast_repos = merged
        logger.info("GitHub repos refreshed: %d total (was %d)", len(merged), prev_count)
        if self._joined:
            with contextlib.suppress(Exception):
                await self._emit(f"GitHub repos refreshed: {len(merged)} total (was {prev_count})")
        if self.cfg.worker_id:
            await self._send_worker_register()

    def _known_repos(self) -> list[str]:
        """All repos this worker may have cloned: static list + org repos already on disk."""
        repos = list(self.cfg.repos)
        for org in self.cfg.orgs:
            org_dir = os.path.join(self.cfg.repos_dir, org)
            if not os.path.isdir(org_dir):
                continue
            try:
                entries = os.listdir(org_dir)
            except OSError:
                entries = []
            for entry in entries:
                repo_full = f"{org}/{entry}"
                if repo_full not in repos and os.path.isdir(os.path.join(org_dir, entry, ".git")):
                    repos.append(repo_full)
        return repos

    def _known_repo_paths(self) -> list[tuple[str, str]]:
        """``_known_repos()`` paired with each repo's local cache path."""
        return [
            (repo_full, git_ops.repo_cache_path(self.cfg.repos_dir, repo_full))
            for repo_full in self._known_repos()
        ]

    async def _initial_worktree_sweep(self) -> None:
        """At startup, prune any worktrees this worker left behind from a previous run.

        The previous process may have died mid-task; nothing in memory tracks
        those worktrees, so self.worktrees walks the work directory and
        removes anything under the shared guild work dir that's older than
        the TTL, re-registering anything still fresh.
        """
        try:
            await self.worktrees.reclaim_startup(self._known_repo_paths())
        except Exception as exc:
            logger.warning("Worktree startup sweep failed: %s", exc)

    async def _worktree_sweeper(self) -> None:
        """Periodically retire worktrees older than ``WORKTREE_TTL_SECONDS``."""
        logger.info(
            "Worktree sweeper started (TTL=%ds, interval=%ds)",
            WORKTREE_TTL_SECONDS,
            WORKTREE_SWEEP_INTERVAL_SECONDS,
        )
        while not self._shutdown_event.is_set():
            try:
                await asyncio.wait_for(
                    self._shutdown_event.wait(),
                    timeout=WORKTREE_SWEEP_INTERVAL_SECONDS,
                )
                return  # shutdown
            except TimeoutError:
                pass
            active_task_ids = {s.current_task_id for s in self.agents if s.current_task_id}
            for tid in await self.worktrees.sweep(active_task_ids):
                logger.info("Sweeper: retired worktrees for task %s", tid)

    # ------------------------------------------------------------------ S3 syncer
    async def _s3_syncer(self) -> None:
        """Periodically sync session-log directories to S3."""
        logger.info(
            "S3 syncer started (bucket=%s prefix=%r paths=%s interval=%.0fs)",
            self.cfg.s3_bucket,
            self.cfg.s3_prefix,
            self.cfg.s3_paths,
            self.cfg.s3_sync_interval,
        )
        bucket = self.cfg.s3_bucket
        if not bucket:
            return
        # Sync immediately at startup so the most recent session state is captured.
        await s3_uploader.sync_paths(
            bucket=bucket,
            prefix=self.cfg.s3_prefix,
            paths=self.cfg.s3_paths,
        )
        while not self._shutdown_event.is_set():
            try:
                await asyncio.wait_for(
                    self._shutdown_event.wait(),
                    timeout=self.cfg.s3_sync_interval,
                )
                break  # shutdown
            except TimeoutError as exc:
                logger.debug("s3 sync interval elapsed: %s", exc)
            await s3_uploader.sync_paths(
                bucket=bucket,
                prefix=self.cfg.s3_prefix,
                paths=self.cfg.s3_paths,
            )

    # ------------------------------------------------------------------ Idle puller
    async def _idle_puller(self) -> None:
        logger.info("Idle puller started (interval=%.1fs)", self.cfg.pull_interval)
        while not self._shutdown_event.is_set():
            try:
                await asyncio.wait_for(
                    self._shutdown_event.wait(),
                    timeout=self.cfg.pull_interval,
                )
                break  # shutdown event fired
            except TimeoutError as exc:
                logger.debug("idle pull interval elapsed: %s", exc)
            # Do not poll REST for tasks. Task assignment/replay is owned by
            # the backend over WebSocket; polling here creates a second queueing
            # path inside the worker and can duplicate assignments.
            now = asyncio.get_event_loop().time()
            if (
                self._github_token_dynamic
                and now - self._last_github_token_refresh > GITHUB_TOKEN_REFRESH_INTERVAL_SECONDS
            ):
                await self._refresh_github_token()
            if now - self._last_repo_refresh > REPO_REFRESH_INTERVAL_SECONDS:
                await self._refresh_github_repos()
            all_idle = all(s.current_claude is None for s in self.agents)
            if self.task_queue.empty() and all_idle:
                known = self._known_repos()
                if known:
                    try:
                        for repo in known:
                            token = await self._task_github_token(repo=repo, operation="read")
                            await git_ops.pull_repos(self.cfg.repos_dir, [repo], token, self._emit)
                    except Exception as exc:
                        logger.warning("Idle repo pull failed: %s", exc)

    # ------------------------------------------------------------------ Agent loop
    async def _agent_loop(self, slot: Agent) -> None:
        logger.info("Agent loop started for %s", slot.agent_id)
        while True:
            task = await self.task_queue.get()
            if task is _SHUTDOWN_SENTINEL:
                logger.info("Agent %s: shutdown sentinel received; exiting", slot.agent_id)
                break
            task = cast(dict, task)
            task_id = task.get("id")
            target_agent_id = task.get("target_agent_id")
            if target_agent_id and target_agent_id != slot.agent_id:
                await self.task_queue.put(task)
                await asyncio.sleep(0.1)
                continue
            if task_id in self._cancelled_tasks:
                # Dropping this silently left the backend's task in whatever
                # state it was dispatched in, with no task-rejected to tell the
                # foreman the work never started.
                with contextlib.suppress(Exception):
                    await self._emit(f"Skipping cancelled task {task_id}")
                logger.info("Skipping cancelled task %s", task_id)
                self._clear_cancelled(task_id)
                await self._reject_assignment(task_id, "task was cancelled before it started")
                continue

            queue_depth = self.task_queue.qsize()
            desc_preview = (task.get("description") or "")[:80]
            with contextlib.suppress(Exception):
                await self._emit(
                    f"Dequeued task {task_id} on {slot.agent_id} (queue depth {queue_depth}): "
                    f"{desc_preview}"
                )
            logger.info(
                "Dequeued task %s (agent=%s queue depth %d): %s",
                task_id,
                slot.agent_id,
                queue_depth,
                desc_preview,
            )
            slot.current_task_id = task_id
            try:
                await self._execute_task(task, slot)
            except Exception as exc:
                error = str(exc)
                if isinstance(exc, httpx.HTTPStatusError):
                    with contextlib.suppress(ValueError):
                        body = exc.response.json()
                        detail = body.get("detail") if isinstance(body, dict) else None
                        if isinstance(detail, dict):
                            detail = ": ".join(
                                detail[key]
                                for key in ("code", "message")
                                if isinstance(detail.get(key), str)
                            )
                        if isinstance(detail, str) and detail:
                            error += f": {' '.join(detail.split())[:500]}"
                error = redact_secrets(error)
                logger.exception("Task %s crashed: %s", task_id, error)
                await self._emit(f"✗ Internal error on task {task_id}: {error}")
                await self._task_update(
                    task["id"], agent=slot, state="failed", finishedAt=_now_iso(), lastText=error
                )
                slot.current_claude = None
                await self._set_state("error", slot)
                await self._set_state("idle", slot)
            finally:
                slot.current_task_id = None
        try:
            await self._set_state("offline", slot)
        except Exception as exc:
            logger.debug("Failed to send offline state for %s: %s", slot.agent_id, exc)
        logger.info("Agent loop exited for %s", slot.agent_id)

    # ------------------------------------------------------------------ Execution
    async def _execute_task(self, task: dict, agent: Agent) -> None:
        task_id = task["id"]
        desc = task.get("description") or ""
        issue_repo = task.get("issue_repo") or ""
        explicit_repos = task.get("repos") or []
        org_prefixes = tuple(f"{org}/" for org in self.cfg.orgs)
        if explicit_repos:
            repos = [
                r
                for r in explicit_repos
                if r in self.cfg.repos or (org_prefixes and r.startswith(org_prefixes))
            ] or list(self.cfg.repos)
        else:
            repos = list(self.cfg.repos)
        if issue_repo and issue_repo not in repos:
            if org_prefixes and issue_repo.startswith(org_prefixes):
                repos.insert(0, issue_repo)
        logger.info("Task %s: repos=%s", task_id, repos)
        followup_instructions = task.get("followup_instructions") or ""
        # When the idle puller picks up a follow-up task via REST, the task dict
        # contains `branch` (the DB column) but not `followup_branch` (a
        # WS-path key set only by the task-followup message handler).  Fall back
        # to `task.get("branch")` so we never generate a fresh branch name for a
        # task that already has an open PR.
        followup_branch = task.get("followup_branch") or task.get("branch") or ""
        # phase="followup" is the DB marker for tasks dispatched by send_followup.
        # The idle puller path has no followup_instructions (those lived only in
        # the WS message), so we must check phase as well.
        is_followup = bool(followup_instructions) or task.get("phase") == "followup"
        task_type = (task.get("task_type") or task.get("taskType") or "standard").lower()
        is_interactive = task_type == "interactive"
        phase = (task.get("phase") or "execute").lower()
        is_review = phase == "review"
        # Review tasks act on a PR, identified by the dedicated pr_number/pr_repo
        # fields. Fall back to issue_number/issue_repo for back-compat with the
        # deterministic Discord path (which mirrors the PR number into both).
        pr_repo = task.get("pr_repo") or issue_repo
        pr_number = task.get("pr_number") or task.get("issue_number")

        logger.info(
            "Executing task %s (agent=%s, followup=%s): %s",
            task_id,
            agent.agent_id,
            is_followup,
            desc[:120],
        )
        logger.info(
            "Task %s metadata at start: phase=%s issue_repo=%s pr_repo=%s pr_number=%s "
            "pr_head_ref=%s pr_url=%s head_sha=%s",
            task_id,
            phase,
            issue_repo,
            pr_repo,
            pr_number,
            task.get("pr_head_ref"),
            task.get("pr_url"),
            task.get("head_sha"),
        )
        await self._set_state("working", agent)
        await self._task_update(task_id, agent=agent, state="working")

        emit = self._task_emit(task_id, agent)

        # Resolve the tool to dispatch with. Never default to "claude" blindly —
        # fall back to this worker's own detected/configured tools instead, and
        # refuse outright if the foreman asked for a tool we don't actually have
        # (e.g. a worker with tools=["pi"] must never end up invoking claude).
        requested_tool = (task.get("tool") or "").lower()
        if requested_tool:
            tool = requested_tool
        elif self._available_tools:
            tool = self._available_tools[0]
        else:
            tool = (self.cfg.tool or "claude").lower()

        if self._available_tools and tool not in self._available_tools:
            logger.error(
                "Task %s: tool %r is not among this worker's available tools %s — aborting",
                task_id,
                tool,
                self._available_tools,
            )
            await emit(
                f"✗ Tool {tool!r} is not available on this worker "
                f"(available: {', '.join(self._available_tools)}) — aborting.",
                level=LEVEL_WORKER,
            )
            await self._task_update(task_id, agent=agent, state="failed", finishedAt=_now_iso())
            await self._set_state("error", agent)
            await self._set_state("idle", agent)
            return

        target_repo = pr_repo or issue_repo or (repos[0] if repos else None)
        token = await self._task_github_token(
            task_id, repo=target_repo, operation="review" if is_review else "write"
        )
        read_tokens: dict[str, str | None] = {}
        name = task.get("name") or desc
        targets_existing_branch = False
        if is_review:
            # Fail fast, before ever touching git, when the metadata handoff
            # from assign_task dropped pr_repo/pr_number — this is the
            # contract review tasks depend on, and a clear error here beats
            # a confusing later failure when checkout has nothing to act on.
            if not pr_repo or not pr_number:
                logger.error(
                    "Task %s: review task missing required metadata (pr_repo=%s pr_number=%s) "
                    "— aborting before checkout",
                    task_id,
                    pr_repo,
                    pr_number,
                )
                await emit(
                    "✗ Review task is missing pr_repo/pr_number — the assigning foreman must "
                    "pass both when calling assign_task(phase='review'). Aborting.",
                    level=LEVEL_WORKER,
                )
                await self._task_update(task_id, agent=agent, state="failed", finishedAt=_now_iso())
                await self._set_state("error", agent)
                await self._set_state("idle", agent)
                return
            # Review tasks must operate on the PR's own branch — never a
            # freshly generated ps/... branch — or the agent won't see
            # the actual PR diff. Never fall back to a generated name here:
            # doing so would silently review the wrong code. Always re-resolve
            # live via the GitHub API rather than trusting task.get("pr_head_ref"):
            # the PR may have been force-pushed since the webhook fired.
            read_tokens[pr_repo] = await self._task_github_token(
                task_id, repo=pr_repo, operation="read"
            )
            branch = await git_ops.get_pr_head_branch(pr_repo, pr_number, read_tokens[pr_repo])
            if not branch:
                logger.error(
                    "Task %s: could not resolve PR branch for review via GitHub API "
                    "(repo=%s pr=%s) — metadata was present but the API lookup failed",
                    task_id,
                    pr_repo,
                    pr_number,
                )
                await emit(
                    "✗ Could not resolve PR branch for review — aborting.", level=LEVEL_WORKER
                )
                await self._task_update(task_id, agent=agent, state="failed", finishedAt=_now_iso())
                await self._set_state("error", agent)
                await self._set_state("idle", agent)
                return
        else:
            # On follow-ups we must continue on the existing branch — the original
            # worker pushed it and the foreman wants the same PR updated.
            if followup_branch:
                branch = followup_branch
            elif (
                task.get("pr_number")
                and pr_repo
                and (
                    pr_head := await git_ops.get_pr_head_branch(
                        pr_repo,
                        task["pr_number"],
                        await self._task_github_token(task_id, repo=pr_repo, operation="read"),
                    )
                )
            ):
                # Task targets an existing PR: reuse its head branch rather than
                # generating a new name (which would fail to push to that PR).
                branch = pr_head
                targets_existing_branch = True
            else:
                # Prefer the linked GitHub issue number as the branch prefix
                # (e.g. "1158/...") so the branch is traceable to its issue at
                # a glance; fall back to the generic "ps/" prefix when the
                # task has no linked issue.
                issue_number = task.get("issue_number")
                branch_prefix = str(issue_number) if issue_number else "ps"
                branch = f"{branch_prefix}/{_slug(name)}-{task_id}"
        logger.info(
            "Task %s branch=%s work_dir=%s followup=%s",
            task_id,
            branch,
            self.worktrees.task_dir(task_id),
            is_followup,
        )

        if is_followup:
            await emit(f"Follow-up: {followup_instructions[:120]}", level=LEVEL_WORKER)
            await emit(f"Branch: {branch}", level=LEVEL_WORKER)
        else:
            await emit(f"Task: {desc}", level=LEVEL_WORKER)
            await emit(f"Branch: {branch}", level=LEVEL_WORKER)

        if is_review:
            # Never review a supporting repo when the PR repository is absent or fails.
            if not any(
                repo.lower() == pr_repo.lower() for repo in self.cfg.repos
            ) and not pr_repo.startswith(org_prefixes):
                await emit(
                    f"✗ Review repository {pr_repo} is not configured on this worker.",
                    level=LEVEL_WORKER,
                )
                await self._task_update(task_id, agent=agent, state="failed", finishedAt=_now_iso())
                await self._set_state("idle", agent)
                return
            repos = [pr_repo, *(repo for repo in repos if repo.lower() != pr_repo.lower())]

        # Clone/fetch the shared per-repo cache for each repo this task
        # touches. This is a worker-wide concern independent of the task —
        # TaskWorktree.acquire only deals with the per-task worktree layered
        # on top of an already-cloned repo.
        cloned_repos: list[tuple[str, str]] = []
        for repo_full in repos:
            logger.info("Task %s: preparing repo %s", task_id, repo_full)
            await emit(f"Preparing {repo_full}...", level=LEVEL_WORKER)
            # Surface the first-time clone (a slow op) so the UI isn't silent
            # while git fetches the repo; subsequent runs just fast-forward.
            repo_parts = repo_full.split("/", 1)
            already_cloned = len(repo_parts) == 2 and os.path.isdir(
                os.path.join(self.cfg.repos_dir, repo_parts[0], repo_parts[1], ".git")
            )
            if not already_cloned:
                await emit(
                    f"Cloning {repo_full} (first run, may take a moment)…", level=LEVEL_WORKER
                )
            if repo_full not in read_tokens:
                read_tokens[repo_full] = await self._task_github_token(
                    task_id, repo=repo_full, operation="read"
                )
            repo_path = await git_ops.ensure_repo(
                self.cfg.repos_dir, repo_full, read_tokens[repo_full]
            )
            if not repo_path:
                logger.error("Task %s: clone/fetch failed for %s", task_id, repo_full)
                await emit(f"✗ Clone failed: {repo_full}", level=LEVEL_WORKER)
                continue
            cloned_repos.append((repo_full, repo_path))

        mode = (
            "review_pr"
            if is_review
            else ("followup" if is_followup or targets_existing_branch else "fresh")
        )
        acquired = await self.worktrees.acquire(
            task_id,
            cloned_repos,
            mode=mode,
            branch=branch,
            repo_tokens=read_tokens,
            pr_repo=pr_repo,
            pr_number=pr_number,
            emit=emit,
        )
        primary_wt = acquired.primary
        if is_review:
            primary_wt = next(
                (
                    entry.wt_path
                    for entry in acquired.entries
                    if entry.repo_full.lower() == pr_repo.lower()
                ),
                None,
            )

        if not primary_wt:
            logger.error("Task %s: no worktrees created — aborting", task_id)
            await emit("✗ No worktrees — aborting.", level=LEVEL_WORKER)
            await self._task_update(task_id, agent=agent, state="failed", finishedAt=_now_iso())
            await self._set_state("error", agent)
            # Return the slot to idle like every other abort path. An agent left
            # in "error" is invisible to the backend's follow-up routing (it
            # selects on state == "idle"), and the only thing that would clear
            # the state is another task — which it can no longer be given. One
            # repo that reliably fails to clone would otherwise retire the
            # worker's slots one at a time.
            await self._set_state("idle", agent)
            return

        await self._task_update(task_id, agent=agent, branch=branch, worktreePath=primary_wt)
        author, committer = await self._task_commit_identity(task_id)
        publish_context = publish.PublishContext(
            self.cfg.http_url,
            self.cfg.guild_id,
            task_id,
            self.cfg.auth_token or "",
            branch,
            author=author,
            committer=committer,
        )
        if not is_review:
            for entry in acquired.entries:
                try:
                    await publish.check_access(entry.wt_path, publish_context)
                except publish.SigningUnavailable as exc:
                    await emit(
                        f"⚠ {entry.repo_full}: {exc}; checkpoints will use unsigned Git.",
                        level=LEVEL_WORKER,
                    )
                except (publish.PublishError, OSError) as exc:
                    await emit(f"✗ App publication rejected: {exc}", level=LEVEL_WORKER)
                    await self._task_update(
                        task_id, agent=agent, state="failed", finishedAt=_now_iso()
                    )
                    await self._set_state("error", agent)
                    await self._set_state("idle", agent)
                    return

        for entry in acquired.entries:
            if not await repo_setup.install_mise(entry.wt_path, emit):
                await emit(
                    f"⚠ mise setup failed for {entry.repo_full}; continuing without toolchain setup.",
                    level=LEVEL_WORKER,
                )

        # Toolchain env per worktree (mise-managed PATH etc.), shared by setup
        # commands and the agent so both see the same tools.
        toolchain_envs: dict[str, dict[str, str]] = {}
        for entry in acquired.entries:
            toolchain_envs[entry.wt_path] = await repo_setup.toolchain_env(entry.wt_path)
            setup_cfg = await repo_setup.fetch_setup_config(
                self.cfg.http_url, self.cfg.guild_id, self.cfg.auth_token or "", entry.repo_full
            )
            if not setup_cfg.commands:
                continue
            await emit(f"Running setup commands for {entry.repo_full}…", level=LEVEL_WORKER)
            setup_env = {
                **self._env_for_tool(tool),
                **git_ops.gh_token_env(token),
                **toolchain_envs[entry.wt_path],
            }
            setup_result = await repo_setup.run_setup_commands(
                entry.wt_path,
                setup_cfg,
                emit,
                env=setup_env,
                is_cancelled=lambda: task_id in self._cancelled_tasks,
            )
            if setup_result.cancelled:
                self._clear_cancelled(task_id)
                await self._task_update(
                    task_id, agent=agent, state="cancelled", finishedAt=_now_iso()
                )
                await self._set_state("idle", agent)
                return
            if not setup_result.ok:
                await emit(
                    f"⚠ setup failed for {entry.repo_full}; continuing — the agent may need "
                    "to bootstrap dependencies itself.",
                    level=LEVEL_WORKER,
                )

        # Tracks the last agent session ID so redirects and same-worker follow-ups
        # can resume with full context. Seeded from the task's saved session_id
        # when this is a follow-up dispatched back to the worker that ran it.
        resume_session_id: str | None = task.get("session_id") if is_followup else None

        # Queue for redirect instructions; listener puts new instructions here after SIGTERM
        redirect_q: asyncio.Queue = asyncio.Queue()
        self._redirect_queues[task_id] = redirect_q

        def _capture_session_and_clear() -> None:
            """Save session_id from the just-finished ClaudeProcess, then clear the slot."""
            nonlocal resume_session_id
            if agent.current_claude is not None:
                if agent.current_claude.session_id:
                    resume_session_id = agent.current_claude.session_id
                agent.current_claude = None

        def _on_proc(proc: ProcessHandle) -> None:
            agent.current_claude = proc

        # Per-API-call usage captured from the claude stream across all runs of
        # this task (the redirect loop may invoke claude more than once). Each
        # api_call gets a task-global call_index; reported to the backend once
        # the run finishes.
        usage_records: list[dict] = []
        _api_call_n = 0

        async def _collect_usage(rec: dict) -> None:
            nonlocal _api_call_n
            if rec.get("kind") == "api_call":
                rec = {**rec, "call_index": _api_call_n}
                _api_call_n += 1
            usage_records.append(rec)

        artifact_stop = asyncio.Event()
        artifact_watch = asyncio.create_task(
            artifact_upload.ArtifactSync(
                self.cfg.http_url, self.cfg.guild_id, self.cfg.auth_token, task_id
            ).watch(artifact_stop),
            name=f"artifacts:{task_id}",
        )
        try:
            # ── Main execution with redirect loop ──────────────────────────
            if is_followup:
                if is_review:
                    current_desc = (
                        f"You are continuing a review of branch `{branch}` for task {task_id}.\n\n"
                        f"Original review task:\n{desc}\n\n"
                        f"Follow-up instructions:\n{followup_instructions}\n\n"
                        "Post updated findings via `gh pr review` — do NOT commit changes, "
                        "push, or open a new PR."
                    )
                else:
                    issue_ref = (
                        f"#{task['issue_number']} in {issue_repo}"
                        if task.get("issue_number") and issue_repo
                        else "the linked GitHub issue, if any"
                    )
                    current_desc = (
                        f"You are continuing existing work on branch `{branch}` for task {task_id}.\n\n"
                        f"Original task:\n{desc}\n\n"
                        f"Follow-up instructions:\n{followup_instructions}\n\n"
                        "Before acting on any reviewer comment above:\n"
                        f"1. Re-read {issue_ref} — it is the source of truth for this work's intent.\n"
                        "2. If a comment contradicts the issue's stated goal, do NOT implement it. "
                        'Instead post a reply on the PR: "Declining this suggestion — it contradicts '
                        "the intent of issue #NNN which requires [quote the relevant part]. The "
                        'current implementation is correct." Resolve/dismiss the review comment via '
                        "the GitHub API if it allows it.\n"
                        "3. A minor nit unrelated to intent (style, naming, whitespace) may be accepted "
                        "at your discretion, but you are not obligated to.\n"
                        "4. Never silently invert this feature's behaviour because a reviewer asked for "
                        "it without checking the issue first. Use assertive language in commit messages "
                        'and PR replies ("Keeping X as required by issue #NNN"), not apologetic '
                        'language ("I\'ve decided not to change this").\n\n'
                        "If a PR already exists for this branch, no new PR is needed."
                    )
            else:
                current_desc = desc
                if is_review:
                    # Review-phase tasks must post findings as GitHub PR review
                    # comments — NEVER by committing files and opening a new PR.
                    if pr_repo and pr_number:
                        _pr_ref = f"https://github.com/{pr_repo}/pull/{pr_number}"
                        _api_ref = f"repos/{pr_repo}/pulls/{pr_number}"
                    else:
                        _pr_ref = "<PR-URL>"
                        _api_ref = "repos/OWNER/REPO/pulls/NUMBER"
                    current_desc = (
                        f"{desc}\n\n"
                        "IMPORTANT — this is a review-phase architecture task, not a build-verification pass.\n"
                        "If you are reviewing a pull request:\n"
                        "  - Decide whether this code should exist at all: does it fit the linked issue/epic,\n"
                        "    is it simpler than the existing alternatives, and does it avoid duplicating code already in the system?\n"
                        "  - Search nearby code before accepting a new helper, route, store, model, prompt, or worker path.\n"
                        "  - Post your findings directly as a GitHub PR review using the gh CLI or API.\n"
                        "  - NEVER create a new branch, commit review findings to files, or open a new PR.\n"
                        "  - The review is complete when you post it, for example:\n"
                        f"      gh pr review {_pr_ref} --comment --body '<your findings>'\n"
                        "    or for APPROVE/REQUEST_CHANGES:\n"
                        f"      gh pr review {_pr_ref} --approve --body '<comment>'\n"
                        f"      gh pr review {_pr_ref} --request-changes --body '<what needs fixing>'\n"
                        "    or via the API for inline comments:\n"
                        f"      gh api {_api_ref}/reviews \\\n"
                        "        -f body='...' -f event='COMMENT|APPROVE|REQUEST_CHANGES' \\\n"
                        "        -f 'comments[][path]=file.py' -f 'comments[][line]=42' \\\n"
                        "        -f 'comments[][body]=inline comment'\n"
                        "Do NOT push any commits or open a PR as part of this review.\n"
                    )
            if not is_review:
                current_desc += artifact_upload.prompt_note(task_id)
                current_desc += (
                    "\n\nIMPORTANT — publish progress after each meaningful checkpoint, "
                    "from each repository you change:\n"
                    '  pioneer publish -m "<concise checkpoint message>"\n'
                    "This stages all non-ignored work. When App signing is configured, "
                    "it publishes one verified checkpoint combining unpublished local commits. "
                    "If App signing is unavailable or GitHub does not verify the App commit, "
                    "it logs a warning and uses normal unsigned Git. "
                    "Use local Git commands, including git commit and git merge, as needed "
                    "to prepare work and resolve conflicts; the publisher preserves merge ancestry. "
                    "Use pioneer publish instead of git push to publish task work. "
                    "Report authorization, identity/tree verification, or branch-conflict errors; "
                    "do not bypass them."
                )
            result = RunResult(False, StopReason.NO_EVENTS)
            success = result.success
            stop_reason = result.stop_reason
            last_msg = result.final_message
            runner = self._runners[tool]
            # Scoped environment for this tool: shared vars + this tool's own set,
            # with the other tools' credentials deliberately excluded.
            tool_env = self._env_for_tool(tool)
            # Pin gh (and anything reading GITHUB_TOKEN) in the agent subprocess
            # to this task's token, not the process-wide ambient one.
            tool_env.update(toolchain_envs.get(primary_wt, {}))
            tool_env.update(git_ops.gh_token_env(token))
            if not is_review:
                tool_env.update(publish_context.environment())

            async def _run_current_desc() -> RunResult:
                logger.info(
                    "Task %s GitHub runner credentials phase=%s review=%s "
                    "GH_TOKEN_present=%s GITHUB_TOKEN_present=%s "
                    "GH_TOKEN_matches_task=%s GITHUB_TOKEN_matches_task=%s",
                    task_id,
                    phase,
                    is_review,
                    bool(tool_env.get("GH_TOKEN")),
                    bool(tool_env.get("GITHUB_TOKEN")),
                    bool(token) and tool_env.get("GH_TOKEN") == token,
                    bool(token) and tool_env.get("GITHUB_TOKEN") == token,
                )
                await _collect_usage({"kind": "run_start"})
                return await runner.run(
                    RunRequest(
                        description=apply_pre_agents(
                            current_desc, task, self.cfg.pre_agents_prompt
                        ),
                        cwd=primary_wt,
                        emit=emit,
                        env=tool_env,
                        on_usage=_collect_usage,
                        on_proc=_on_proc,
                        resume_session_id=resume_session_id,
                        model=task.get("model") or None,
                        provider=task.get("provider") or None,
                    )
                )

            def _apply_result(run_result: RunResult) -> None:
                nonlocal result, success, stop_reason, last_msg, resume_session_id
                result = run_result
                success = run_result.success
                stop_reason = run_result.stop_reason
                last_msg = run_result.final_message
                resume_session_id = run_result.session_id

            if is_interactive:
                interactive_q: asyncio.Queue = asyncio.Queue()
                self._interactive_queues[task_id] = interactive_q
                await emit(
                    f"Interactive {tool} session. Send messages in this task window; "
                    "cancel to close.",
                    level=LEVEL_WORKER,
                )
                try:
                    while True:
                        _apply_result(await _run_current_desc())
                        _capture_session_and_clear()

                        await self._task_update(
                            task_id,
                            agent=agent,
                            state="working",
                            workerId=self.cfg.worker_id,
                            agentId=agent.agent_id,
                            stopReason=stop_reason,
                            branch=branch,
                            worktreePath=primary_wt,
                            sessionId=resume_session_id or "",
                            lastText=last_msg,
                        )
                        if task_id in self._cancelled_tasks:
                            self._clear_cancelled(task_id)
                            break
                        if self._shutdown_event.is_set():
                            next_msg = _SHUTDOWN_SENTINEL
                        else:
                            await emit(
                                f"[{tool}] Waiting for your next message…", level=LEVEL_WORKER
                            )
                            next_msg = await interactive_q.get()
                        if next_msg is _SHUTDOWN_SENTINEL:
                            # Worker exit is not the human closing the session:
                            # leave the task open (no terminal state, no
                            # finishedAt) so it stays listed with its history.
                            # The idle transition in ``finally`` lets the
                            # backend park it as awaiting-review and release
                            # its lock; a redirect can resume it later (#1686).
                            await emit(
                                "Worker shutting down — interactive session paused. "
                                "History is preserved.",
                                level=LEVEL_WORKER,
                            )
                            return
                        if next_msg is _CANCEL_SENTINEL:
                            self._clear_cancelled(task_id)
                            break
                        current_desc = str(next_msg)

                    await emit("Interactive session closed.", level=LEVEL_WORKER)
                    await self._task_update(
                        task_id, agent=agent, state="cancelled", finishedAt=_now_iso()
                    )
                finally:
                    self._interactive_queues.pop(task_id, None)
                    agent.current_claude = None
                    await self._set_state("idle", agent)
                return

            while True:
                model = task.get("model") or None
                provider = task.get("provider") or None
                await emit(
                    f"Launching {tool} (model={model or 'default'} provider={provider or 'default'} "
                    f"resume={'yes' if resume_session_id else 'no'})",
                    level=LEVEL_WORKER,
                )
                logger.info(
                    "Task %s: launching %s in %s (model=%s provider=%s resume=%s)",
                    task_id,
                    tool,
                    primary_wt,
                    model,
                    provider,
                    resume_session_id,
                )
                _apply_result(await _run_current_desc())
                _capture_session_and_clear()
                await emit(
                    f"Run done: success={success} stop={stop_reason} session={resume_session_id or '-'}",
                    level=LEVEL_WORKER,
                )
                logger.info(
                    "Task %s: run done success=%s stop=%s session=%s",
                    task_id,
                    success,
                    stop_reason,
                    resume_session_id,
                )

                if task_id in self._cancelled_tasks:
                    self._clear_cancelled(task_id)
                    await emit("Task cancelled.", level=LEVEL_WORKER)
                    await self._task_update(
                        task_id, agent=agent, state="cancelled", finishedAt=_now_iso()
                    )
                    await self._set_state("idle", agent)
                    return

                try:
                    redirect_instr = redirect_q.get_nowait()
                except asyncio.QueueEmpty:
                    redirect_instr = None

                if redirect_instr is _CANCEL_SENTINEL:
                    self._clear_cancelled(task_id)
                    await emit("Task cancelled.", level=LEVEL_WORKER)
                    await self._task_update(
                        task_id, agent=agent, state="cancelled", finishedAt=_now_iso()
                    )
                    await self._set_state("idle", agent)
                    return

                if redirect_instr is not None and not self._shutdown_event.is_set():
                    await emit(f"↩ Redirected: {redirect_instr[:120]}", level=LEVEL_WORKER)
                    current_desc = redirect_instr
                    await self._task_update(task_id, agent=agent, state="working")
                    continue

                break  # normal exit from redirect loop

            await emit(f"Final result: success={success} stop={stop_reason}", level=LEVEL_WORKER)
            logger.info(
                "Task %s: final success=%s stop_reason=%s",
                task_id,
                success,
                stop_reason,
            )

            # Report captured per-API-call usage. Best-effort.
            if usage_records:
                await self._report_usage(
                    task_id=task_id,
                    tool=tool,
                    session_id=resume_session_id,
                    repo=repos[0] if repos else None,
                    records=usage_records,
                )

            if is_review:
                # Review tasks only read the PR and post a `gh pr review` —
                # never push commits or auto-commit stray local changes. Preserve
                # the explicit PR metadata assigned by the foreman instead of
                # relying on branch lookup (which can fail for checked-out PR refs).
                await emit("Review phase — skipping push (read-only task).", level=LEVEL_WORKER)
                pr_url = task.get("pr_url") or (
                    f"https://github.com/{pr_repo}/pull/{pr_number}"
                    if pr_repo and pr_number
                    else None
                )
                if not pr_url:
                    read_token = await self._task_github_token(
                        task_id, repo=pr_repo, operation="read"
                    )
                    pr_url = await github_pr.find_existing_pr(
                        branch=branch, worktree_path=primary_wt, token=read_token
                    )
            else:
                # PR authentication remains human-scoped; checkpoint publication is App-only.
                primary_repo = next(
                    entry.repo_full for entry in acquired.entries if entry.wt_path == primary_wt
                )
                push_token = await self._task_github_token(
                    task_id, repo=primary_repo, operation="write"
                )
                # Push the branch so partial work is visible and a follow-up can
                # build on it. push_branch returns "pushed" | "nothing" | "failed".
                publication_results = {
                    entry.wt_path: await github_pr.push_branch(
                        worktree_path=entry.wt_path,
                        context=publish_context,
                        emit=emit,
                        token=push_token,
                    )
                    for entry in acquired.entries
                }
                push_result = (
                    "failed"
                    if "failed" in publication_results.values()
                    else publication_results[primary_wt]
                )
                if push_result == "failed" and success:
                    # A genuine push failure (e.g. git permission denied) after an
                    # agent "success" must not surface as a reviewable result.
                    logger.warning(
                        "Task %s: agent reported success but push failed — marking error",
                        task_id,
                    )
                    _apply_result(result.with_stop_reason(StopReason.PUSH_FAILED))
                elif push_result == "nothing" and success:
                    # "nothing" just means this call had no new commits to push —
                    # that's expected when the agent already committed and pushed
                    # earlier in the task (per the commit-often guidance in its
                    # instructions), and isn't itself a failure (#1259). The only
                    # real signal of an incomplete task is a dirty work tree:
                    # uncommitted changes that push_branch's auto-commit couldn't
                    # clean up.
                    rc_dirty, dirty_out, _ = await git_ops.run_git(
                        ["status", "--porcelain"], cwd=primary_wt
                    )
                    if rc_dirty == 0 and dirty_out.strip():
                        logger.warning(
                            "Task %s: agent reported success but work tree is dirty — "
                            "marking error",
                            task_id,
                        )
                        await emit(
                            "Uncommitted changes remain in the work tree — flagging for review.",
                            level=LEVEL_WORKER,
                        )
                        _apply_result(result.with_stop_reason(StopReason.NO_CHANGES))

                pr_url = await github_pr.find_existing_pr(
                    branch=branch, worktree_path=primary_wt, token=push_token
                )
                if not pr_url and push_result == "pushed" and task.get("create_pr"):
                    # PR creation is no longer automatic (#1095) — the branch is
                    # pushed and the task parks in awaiting-foreman-review. A PR
                    # is only opened here when the foreman explicitly requests
                    # one via send_followup(create_pr=true).
                    pr_url = await github_pr.open_pr(
                        task=task,
                        branch=branch,
                        worktree_path=primary_wt,
                        token=push_token,
                        emit=emit,
                    )

            if pr_url:
                label = "Reviewed PR" if is_review else "✓ PR"
                await emit(f"{label}: {pr_url}", level=LEVEL_WORKER)

            logger.info("Task %s: pr_url=%s", task_id, pr_url)
            artifact_stop.set()
            await artifact_watch
            msg = {
                "workerId": self.cfg.worker_id,
                "agentId": agent.agent_id,
                "taskId": task_id,
                "stopReason": stop_reason,
                "branch": branch,
                "worktreePath": primary_wt,
                "sessionId": resume_session_id or "",
                "prUrl": pr_url or "",
                "lastText": last_msg,
            }

            if success:
                # A PR only exists here if one was already open (find_existing_pr)
                # or the foreman explicitly requested one for this follow-up
                # (create_pr=true) — see the open_pr call above (#1095). With a
                # PR open, GitHub-webhook-driven review takes over; without one,
                # the task parks for the foreman to decide the next step.
                await self._task_update(
                    task_id,
                    success=True,
                    type="task-followup-done" if is_followup else "task-complete",
                    agent=agent,
                    state="awaiting-review" if pr_url else "awaiting-foreman-review",
                    **msg,
                )

            else:
                logger.warning("Task %s failed: %s", task_id, stop_reason)
                if stop_reason == StopReason.NEEDS_INPUT:
                    # Human-escalation path: a dedicated message type so the
                    # backend can surface it distinctly (handle_needs_input).
                    await self._task_update(
                        task_id, agent=agent, type="needs-input", state="error", **msg
                    )
                else:
                    # Plain task-update (default type) so this reaches
                    # handle_task_update, which persists state="error", posts
                    # a Discord notification, and triggers the foreman (#1171)
                    # — a bare type="error" override used to have no backend
                    # handler at all and was silently dropped.
                    await self._task_update(task_id, agent=agent, state="error", **msg)
                await self._set_state("error", agent)

            # The slot returns to idle here. Worktrees stay on disk so the
            # foreman can dispatch a follow-up to this same worker without
            # paying for a re-clone; the deferred sweeper reclaims them
            # after WORKTREE_TTL_SECONDS.
            await self._set_state("idle", agent)

        finally:
            artifact_stop.set()
            try:
                await artifact_watch
            finally:
                self._redirect_queues.pop(task_id, None)
                # Refresh the worktree-registry timestamp so the sweeper holds
                # off on this task for another full TTL window.
                self._touch_task_worktrees(task_id)
