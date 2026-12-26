"""Exclude concurrent workers from shared credentials and mutable Git storage."""

from __future__ import annotations

import fcntl
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .config import Config


@contextmanager
def lock_worker_directories(config: Config):
    config_dir = config.config_path.parent if config.config_path.name else Path(config.work_dir)
    directories = {Path(path).resolve() for path in (config_dir, config.work_dir, config.repos_dir)}
    with ExitStack() as stack:
        for directory in sorted(directories):
            directory.mkdir(parents=True, exist_ok=True)
            lock = stack.enter_context((directory / ".pioneer-worker.lock").open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError(
                    f"Another worker is using {directory}; use separate config, work and repo "
                    "directories for independent workers"
                ) from exc
        # Keep the files in place: unlinking a held lock would let another process bypass it.
        yield
