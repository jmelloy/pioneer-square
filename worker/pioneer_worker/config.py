"""Configuration for the Pioneer Square worker.

Reads a TOML file (default: ``./pioneer-worker.toml``).
"""

from __future__ import annotations

import logging
import os
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse, urlunparse

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_NAME = "pioneer-worker.toml"
DEFAULT_DNSID_SERVER = "https://app.dnsid.ai"


@dataclass
class Config:
    backend_url: str
    guild_id: str
    repos: list[str] = field(default_factory=list)
    # GitHub org name(s), comma-separated (e.g. "jmelloy" or "org1,org2"). When
    # set, the worker is eligible for any task targeting <org>/* and will clone
    # repos lazily on first use. Can be used alongside repos or instead of it.
    org: str | None = None
    # Persistent backend identity. With auth_token, skip registration; with
    # saved DNSid keys, reclaim only the enrollment bound to this worker ID.
    worker_id: str | None = None
    # DNSid domain whose signed proof must map to this worker, not a local state filename.
    dnsid_domain: str | None = None
    dnsid_server: str | None = None
    dnsid_api_key: str | None = field(default=None, repr=False)
    worker_name: str | None = None
    # Bearer token issued by the backend at registration; required for fetching
    # guild secrets (Claude credentials, GitHub token). Populated by Worker.run
    # after _register and saved privately for restart. Also supplied via
    # PIONEER_AUTH_TOKEN when the foreman pre-registers the worker. Without a
    # worker_id, this is an optional bootstrap credential; legacy registration
    # does not validate or require it until the separate authentication change.
    auth_token: str | None = None
    github_token: str | None = None
    # Legacy registration attribution hint (GitHub id/login). DNSid enrollment
    # attributes the worker to its approving owner, never this hint.
    user: str | None = None
    repos_dir: str = "src"
    work_dir: str = "worktrees"
    claude_path: str = "claude"
    codex_path: str = "codex"
    # Empty selects task-scoped workspace/network/Git permissions; non-empty replaces them.
    codex_args: list[str] = field(default_factory=list)
    codex_doctor: bool = True
    # OpenAI API key for Codex tasks. Falls back to OPENAI_API_KEY env var at
    # startup; set here to avoid exposing the secret in the process environment
    # before the worker has a chance to forward it.
    openai_api_key: str | None = None
    # AI provider this worker communicates with. Used to advertise to the backend
    # so the foreman can filter the model catalog to only provider-compatible models.
    # e.g. 'anthropic', 'bedrock', 'openai'. NULL = not configured.
    provider: str | None = None
    # Primary tool runner this worker is intended for. Auto-derived from the first
    # detected tool if not explicitly set. e.g. 'claude', 'pi', 'codex'.
    tool: str | None = None
    pi_path: str = "pi"
    pi_model: str | None = None
    pi_provider: str | None = None
    # Local environment overrides. `env` is shared by all subprocesses; `tool_env`
    # is scoped to one harness (claude/codex/pi) and wins over shared env.
    env: dict[str, str] = field(default_factory=dict)
    tool_env: dict[str, dict[str, str]] = field(default_factory=dict)
    pull_interval: float = 300.0
    claude_max_turns: int | None = None
    max_agents: int = 4
    # Prompt prepended to every task description (before AGENTS.md is read).
    pre_agents_prompt: str | None = None
    # Optional public-facing backend URL used when registering GitHub webhooks.
    # ``backend_url`` may point at an internal address GitHub can't reach
    # (e.g. ``http://backend:8000`` in Docker); set ``public_backend_url`` to
    # the externally-reachable URL (e.g. an ngrok / Cloudflare tunnel) and
    # webhook registration will target it. Defaults to ``backend_url``.
    public_backend_url: str | None = None

    # Optional HTTP control API for driving/inspecting a live worker without a
    # frontend or the foreman. Disabled unless ``api_port`` is set (via
    # [api].port, --api-port, or PIONEER_API_PORT). Bind to localhost only.
    api_port: int | None = None
    api_host: str = "127.0.0.1"

    # Explicit allow-list of tool runners to report.  When None (default) the worker
    # auto-detects by probing every known tool binary.  When set to a list the worker
    # only checks the listed names and warns about any that are absent from PATH.
    tools: list[str] | None = None

    # Which tool runners to install (via `npm install -g`) at startup if missing
    # from PATH. None (default) falls back to `tools` if set, else installs every
    # known tool (claude, codex, pi) — the worker image no longer bakes any of
    # them in. Set to an empty list to disable dynamic installation entirely
    # (e.g. a custom image that already provides its own tool binaries).
    install_tools: list[str] | None = None

    # Optional S3 session-log sync. Disabled unless s3_bucket is set.
    # Periodically runs `aws s3 sync` for each path in s3_paths.
    s3_bucket: str | None = None
    s3_prefix: str = ""
    s3_sync_interval: float = 600.0
    s3_paths: list[str] = field(default_factory=lambda: ["~/.codex", "~/.claude", "~/.pi"])

    config_path: Path = field(default_factory=Path)

    @property
    def orgs(self) -> list[str]:
        return [org.strip() for org in (self.org or "").split(",") if org.strip()]

    @property
    def http_url(self) -> str:
        """Backend HTTP URL derived from backend_url."""
        parsed = urlparse(self.backend_url)
        scheme = {"ws": "http", "wss": "https"}.get(parsed.scheme, parsed.scheme or "http")
        return urlunparse((scheme, parsed.netloc, parsed.path.rstrip("/"), "", "", ""))

    @property
    def webhook_target_url(self) -> str:
        """Public URL GitHub should POST webhook deliveries to for this guild."""
        base = (self.public_backend_url or self.http_url).rstrip("/")
        return f"{base}/webhooks/github/{self.guild_id}"

    @property
    def ws_url(self) -> str:
        """Backend WebSocket URL for this guild."""
        parsed = urlparse(self.backend_url)
        scheme = {"http": "ws", "https": "wss"}.get(parsed.scheme, parsed.scheme or "ws")
        base = urlunparse((scheme, parsed.netloc, parsed.path.rstrip("/"), "", "", ""))
        return f"{base}/ws/{self.guild_id}"


def _resolve_config_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    return Path.cwd() / DEFAULT_CONFIG_NAME


def load(explicit_path: str | None = None, overrides: dict | None = None) -> Config:
    """Load config from TOML layered with env vars and overrides.

    *overrides* keys map directly to Config field names and take highest priority.
    If the config file is missing but overrides supply backend_url and guild_id,
    the file is treated as empty (all other values fall back to defaults).
    """
    overrides = overrides or {}
    cfg_path = _resolve_config_path(explicit_path)

    raw: dict = {}
    if cfg_path.exists():
        with cfg_path.open("rb") as fh:
            raw = tomllib.load(fh)
    else:
        has_url = overrides.get("backend_url") or os.environ.get("PIONEER_BACKEND_URL")
        has_sid = overrides.get("guild_id") or os.environ.get("PIONEER_GUILD_ID")
        if not (has_url and has_sid):
            raise FileNotFoundError(
                f"Worker config not found at {cfg_path}. "
                "Create one (see pioneer-worker.toml.example), pass --config, "
                "or supply --backend-url and --guild-id."
            )

    backend_url = (
        overrides.get("backend_url")
        or raw.get("backend_url")
        or os.environ.get("PIONEER_BACKEND_URL")
    )
    guild_id = (
        overrides.get("guild_id") or raw.get("guild_id") or os.environ.get("PIONEER_GUILD_ID")
    )
    if not backend_url:
        raise ValueError(
            "backend_url is required (in config, --backend-url, or PIONEER_BACKEND_URL)."
        )
    if not guild_id:
        raise ValueError("guild_id is required (in config, --guild-id, or PIONEER_GUILD_ID).")

    github_block = raw.get("github") or {}
    paths_block = raw.get("paths") or {}
    claude_block = raw.get("claude") or {}
    codex_block = raw.get("codex") or {}
    api_block = raw.get("api") or {}
    pi_block = raw.get("pi") or {}
    s3_block = raw.get("s3") or {}

    _api_port = (
        overrides.get("api_port")
        if overrides.get("api_port") is not None
        else api_block.get("port")
        if api_block.get("port") is not None
        else os.environ.get("PIONEER_API_PORT")
    )
    _api_port = int(_api_port) if _api_port is not None and _api_port != "" else None
    _api_host = (
        overrides.get("api_host")
        or api_block.get("host")
        or os.environ.get("PIONEER_API_HOST")
        or "127.0.0.1"
    )

    token = overrides.get("github_token")
    if token is None:
        token = github_block.get("token")
        if isinstance(token, str) and token.startswith("env:"):
            token = os.environ.get(token[4:].strip()) or None
        elif token is None:
            # GITHUB_TOKEN fallback supports backend-spawned containers, which
            # mount no TOML and inherit the var verbatim from the backend env.
            token = os.environ.get("PIONEER_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN")

    cfg_dir = cfg_path.parent

    def _resolve(p: str) -> str:
        """Resolve *p* relative to the config file's directory if not absolute."""
        path = Path(p)
        return str(path if path.is_absolute() else cfg_dir / path)

    _repos_env = os.environ.get("PIONEER_REPOS", "")
    _repos_from_env = [r.strip() for r in _repos_env.split(",") if r.strip()] if _repos_env else []
    _codex_args_env = os.environ.get("PIONEER_CODEX_ARGS", "")
    _codex_args = (
        overrides.get("codex_args")
        if overrides.get("codex_args") is not None
        else codex_block.get("args")
        if codex_block.get("args") is not None
        else shlex.split(_codex_args_env)
        if _codex_args_env
        else []
    )
    if isinstance(_codex_args, str):
        _codex_args = shlex.split(_codex_args)
    if not isinstance(_codex_args, list) or not all(isinstance(arg, str) for arg in _codex_args):
        raise ValueError("codex args must be a list of strings.")

    _openai_api_key = overrides.get("openai_api_key")
    if _openai_api_key is None:
        raw_key = codex_block.get("api_key")
        if isinstance(raw_key, str) and raw_key.startswith("env:"):
            _var_name = raw_key[4:].strip()
            if not _var_name:
                raise ValueError("env: directive has a blank variable name")
            _env_val = os.environ.get(_var_name)
            if _env_val == "":
                logger.warning(
                    "[codex] api_key references env:%r but the variable is set to an empty"
                    " string; treating as absent",
                    _var_name,
                )
            else:
                _openai_api_key = _env_val  # None if var is absent, key string if present
        elif isinstance(raw_key, str) and raw_key.strip():
            _openai_api_key = raw_key.strip()
    if _openai_api_key is None:
        _env_val = os.environ.get("OPENAI_API_KEY")
        if _env_val == "":
            raise ValueError(
                "OPENAI_API_KEY is set to an empty string. "
                "Provide a valid key or unset the variable to skip Codex support."
            )
        _openai_api_key = _env_val  # None if var is absent, key string if present

    def _env_value(value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("env values must be strings")
        if value.startswith("env:"):
            name = value[4:].strip()
            if not name:
                raise ValueError("env: directive has a blank variable name")
            return os.environ.get(name, "")
        return value

    def _env_block(block: object, *, section: str) -> dict[str, str]:
        if block is None:
            return {}
        if not isinstance(block, dict):
            raise ValueError(f"{section} must be a table")
        return {str(k): _env_value(v) for k, v in block.items() if not isinstance(v, dict)}

    _shared_env = _env_block(raw.get("env"), section="[env]")
    _tool_env = {
        tool: env
        for tool, env in {
            "claude": _env_block(claude_block.get("env"), section="[claude.env]"),
            "codex": _env_block(codex_block.get("env"), section="[codex.env]"),
            "pi": _env_block(pi_block.get("env"), section="[pi.env]"),
        }.items()
        if env
    }

    _max_agents_env = os.environ.get("PIONEER_MAX_AGENTS")
    if _max_agents_env:
        try:
            _default_max_agents: int = int(_max_agents_env)
        except ValueError:
            logger.warning("Invalid PIONEER_MAX_AGENTS=%r, using default 4", _max_agents_env)
            _default_max_agents = 4
    else:
        _default_max_agents = 4

    _max_agents_val = (
        overrides.get("max_agents")
        if overrides.get("max_agents") is not None
        else raw.get("max_agents", _default_max_agents)
    )

    # tools: override list > TOML list > PIONEER_TOOLS env var (comma-separated) > None (auto-detect)
    _tools_override = overrides.get("tools")
    _tools_raw = raw.get("tools")
    _tools_env = os.environ.get("PIONEER_TOOLS", "").strip()
    if _tools_override is not None:
        _tools_val: list[str] | None = list(_tools_override)
    elif _tools_raw is not None:
        _tools_val = list(_tools_raw)
    elif _tools_env:
        _tools_val = [t.strip() for t in _tools_env.split(",") if t.strip()]
    else:
        _tools_val = None

    # install_tools: override list > TOML list > PIONEER_INSTALL_TOOLS env var
    # (comma-separated) > None (falls back to `tools`, then to installing all).
    _install_tools_override = overrides.get("install_tools")
    _install_tools_raw = raw.get("install_tools")
    _install_tools_env = os.environ.get("PIONEER_INSTALL_TOOLS", "").strip()
    if _install_tools_override is not None:
        _install_tools_val: list[str] | None = list(_install_tools_override)
    elif _install_tools_raw is not None:
        _install_tools_val = list(_install_tools_raw)
    elif _install_tools_env:
        _install_tools_val = [t.strip() for t in _install_tools_env.split(",") if t.strip()]
    else:
        _install_tools_val = None

    _dnsid_api_key = overrides.get("dnsid_api_key")
    if _dnsid_api_key is None:
        _dnsid_api_key = raw.get("dnsid_api_key")
    if _dnsid_api_key is None:
        _dnsid_api_key = _shared_env.get("DNSID_API_KEY")
    if _dnsid_api_key is None:
        _dnsid_api_key = os.environ.get("DNSID_API_KEY") or None
    _dnsid_server = _env_value(
        overrides.get("dnsid_server")
        or raw.get("dnsid_server")
        or _shared_env.get("DNSID_SERVER")
        or os.environ.get("DNSID_SERVER")
        or DEFAULT_DNSID_SERVER
    ).rstrip("/")
    if not _dnsid_server:
        raise ValueError("dnsid_server must not be empty")

    _repos = overrides.get("repos")
    if _repos is None:
        _repos = github_block.get("repos", raw.get("repos", _repos_from_env))
    _org = overrides.get("org")
    if _org is None:
        _org = github_block.get("org", os.environ.get("PIONEER_ORG"))

    return Config(
        backend_url=backend_url.rstrip("/"),
        guild_id=guild_id,
        provider=overrides.get("provider")
        or raw.get("provider")
        or os.environ.get("PIONEER_PROVIDER")
        or None,
        tool=overrides.get("tool") or raw.get("tool") or os.environ.get("PIONEER_TOOL") or None,
        repos=list(_repos),
        org=_org or None,
        worker_id=overrides.get("worker_id")
        or raw.get("worker_id")
        or os.environ.get("PIONEER_WORKER_ID")
        or None,
        dnsid_domain=_env_value(
            overrides.get("dnsid_domain")
            or raw.get("dnsid_domain")
            or os.environ.get("PIONEER_DNSID_DOMAIN")
            or ""
        )
        .strip()
        .rstrip(".")
        .lower()
        or None,
        dnsid_server=_dnsid_server,
        dnsid_api_key=_env_value(_dnsid_api_key) if _dnsid_api_key is not None else None,
        auth_token=_env_value(
            overrides.get("auth_token")
            or raw.get("auth_token")
            or os.environ.get("PIONEER_AUTH_TOKEN")
            or ""
        )
        or None,
        worker_name=overrides.get("worker_name")
        or raw.get("worker_name")
        or os.environ.get("PIONEER_WORKER_NAME"),
        user=overrides.get("user")
        or raw.get("user")
        or os.environ.get("WORKER_USER")
        or os.environ.get("PIONEER_WORKER_USER"),
        github_token=token,
        repos_dir=(
            os.path.abspath(overrides["repos_dir"])
            if overrides.get("repos_dir")
            else _resolve(paths_block.get("repos_dir", "/tmp/pioneer-repos"))
        ),
        work_dir=(
            os.path.abspath(overrides["work_dir"])
            if overrides.get("work_dir")
            else _resolve(paths_block.get("work_dir", "/tmp/pioneer-work"))
        ),
        claude_path=overrides.get("claude_path") or paths_block.get("claude", "claude"),
        codex_path=overrides.get("codex_path") or paths_block.get("codex", "codex"),
        codex_args=list(_codex_args),
        codex_doctor=bool(
            overrides.get("codex_doctor")
            if overrides.get("codex_doctor") is not None
            else codex_block.get("doctor", True)
        ),
        openai_api_key=_openai_api_key,
        pi_path=overrides.get("pi_path") or paths_block.get("pi", "pi"),
        pi_model=overrides.get("pi_model")
        or pi_block.get("model")
        or os.environ.get("PIONEER_PI_MODEL")
        or None,
        pi_provider=overrides.get("pi_provider")
        or pi_block.get("provider")
        or os.environ.get("PIONEER_PI_PROVIDER")
        or None,
        env=dict(overrides.get("env") if overrides.get("env") is not None else _shared_env),
        tool_env={
            k: dict(v)
            for k, v in (
                overrides.get("tool_env") if overrides.get("tool_env") is not None else _tool_env
            ).items()
        },
        pull_interval=float(
            overrides.get("pull_interval")
            if overrides.get("pull_interval") is not None
            else raw.get("pull_interval", 300.0)
        ),
        claude_max_turns=(
            int(overrides["claude_max_turns"])
            if overrides.get("claude_max_turns") is not None
            else (
                int(claude_block["max_turns"])
                if claude_block.get("max_turns") is not None
                else None
            )
        ),
        # Floor at 1: the agent pool is sized from this, so a 0 (or negative)
        # produces a worker that connects, announces no agents, and silently
        # never runs anything.
        max_agents=max(1, int(_max_agents_val)),
        pre_agents_prompt=(
            overrides.get("pre_agents_prompt") or raw.get("pre_agents_prompt") or None
        ),
        public_backend_url=overrides.get("public_backend_url")
        or raw.get("public_backend_url")
        or os.environ.get("PIONEER_FRONTEND_URL"),
        api_port=_api_port,
        api_host=_api_host,
        tools=_tools_val,
        install_tools=_install_tools_val,
        s3_bucket=overrides.get("s3_bucket")
        or s3_block.get("bucket")
        or os.environ.get("PIONEER_S3_BUCKET")
        or None,
        s3_prefix=overrides.get("s3_prefix")
        or s3_block.get("prefix")
        or os.environ.get("PIONEER_S3_PREFIX")
        or "",
        s3_sync_interval=float(
            overrides.get("s3_sync_interval")
            if overrides.get("s3_sync_interval") is not None
            else s3_block.get("interval", 600.0)
        ),
        s3_paths=list(
            overrides.get("s3_paths") or s3_block.get("paths") or ["~/.codex", "~/.claude", "~/.pi"]
        ),
        config_path=cfg_path,
    )
