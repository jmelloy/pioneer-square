"""Private, backend-scoped worker credentials for restarting without enrollment."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .config import Config


def _path(config: Config) -> Path:
    directory = config.config_path.parent if config.config_path.name else Path(config.work_dir)
    return directory / "pioneer-worker.state.json"


def load_registration(config: Config) -> dict | None:
    path = _path(config)
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ValueError(f"Invalid worker state at {path}; restore it before restarting") from exc
    if not isinstance(state, dict) or any(
        not isinstance(state.get(key), str) or not state[key]
        for key in ("backend_url", "guild_id", "worker_id", "auth_token")
    ):
        raise ValueError(f"Incomplete worker state at {path}; restore it before restarting")
    if state["backend_url"] != config.http_url or state["guild_id"] != config.guild_id:
        raise ValueError(
            f"Worker state at {path} belongs to another backend or guild; use a separate config directory"
        )
    if config.worker_id and state["worker_id"] != config.worker_id:
        raise ValueError(
            f"Worker state at {path} does not match configured worker_id; use a separate config directory"
        )
    if config.dnsid_domain and state.get("dnsid_domain") not in (None, config.dnsid_domain):
        raise ValueError(f"Worker state at {path} does not match configured dnsid_domain")
    return state


def save_registration(config: Config, name: str) -> None:
    path = _path(config)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = {
        "backend_url": config.http_url,
        "guild_id": config.guild_id,
        "worker_id": config.worker_id,
        "dnsid_domain": config.dnsid_domain,
        "auth_token": config.auth_token,
        "name": name,
    }
    # mkstemp keeps credentials private even when the process has a permissive umask.
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".pioneer-worker-")
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(state, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)
