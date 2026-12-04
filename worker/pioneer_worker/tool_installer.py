"""Dynamic installation of AI coding CLIs (claude, codex, pi) at worker startup.

Worker images no longer bake these in (see the `worker` stage in the root
Dockerfile) so tool versions can be bumped without an image rebuild. Each tool
is installed here the first time it's missing from PATH in a given container.
Existing CLIs are left in place; optional browser integrations are reconciled
at startup so existing containers get them too.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

# npm package installed for each tool name via `npm install -g <package>`.
TOOL_PACKAGES: dict[str, str] = {
    "claude": "@anthropic-ai/claude-code",
    "codex": "@openai/codex",
    "pi": "@earendil-works/pi-coding-agent",
}

ALL_TOOLS: tuple[str, ...] = tuple(TOOL_PACKAGES)

INSTALL_TIMEOUT_SECONDS = 300.0


def _is_executable(path: str) -> bool:
    """Same PATH/absolute-path resolution as Worker._detect_available_tools."""
    if shutil.which(path):
        return True
    if os.sep in path or (os.altsep and os.altsep in path):
        return os.path.isfile(path) and os.access(path, os.X_OK)
    return False


async def _run_logged(*args: str, timeout: float = INSTALL_TIMEOUT_SECONDS) -> bool:
    """Run a subprocess to completion, logging output. Return True on rc==0."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except FileNotFoundError:
        logger.error("%s not found — cannot run %r", args[0], list(args))
        return False

    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        logger.error("%r timed out after %.0fs", list(args), timeout)
        return False

    output = stdout.decode(errors="replace").strip()
    if proc.returncode == 0:
        logger.info("%r: ok", list(args))
        return True
    logger.error("%r failed (rc=%d)\n%s", list(args), proc.returncode, output)
    return False


async def ensure_tools_installed(tools: list[str], *, tool_paths: dict[str, str]) -> None:
    """Install missing CLIs and set up their optional browser integrations.

    *tool_paths* maps tool name -> configured binary path/name (cfg.claude_path
    etc.) so a custom path is honoured the same way detection honours it.
    Unknown tool names are skipped; _detect_available_tools logs its own
    warning for those later.
    """
    for name in tools:
        package = TOOL_PACKAGES.get(name)
        if package is None:
            logger.warning("Unknown tool %r in install list; skipping", name)
            continue
        binary = tool_paths.get(name, name)
        if not _is_executable(binary):
            logger.info("Installing %s (%s) via npm...", name, package)
            if not await _run_logged("npm", "install", "-g", package):
                continue

        # Integrations are best-effort; a failed setup must not disable the CLI.
        if name == "pi":
            await _run_logged(binary, "install", "npm:pi-subagents")
            if await _run_logged(binary, "install", "npm:pi-playwright"):
                agent_dir = Path(os.environ.get("PI_CODING_AGENT_DIR", "~/.pi/agent")).expanduser()
                await _run_logged(
                    "npm",
                    "--prefix",
                    str(agent_dir / "npm/node_modules/pi-playwright"),
                    "run",
                    "setup",
                )
        elif name == "claude":
            if not await _run_logged(binary, "mcp", "get", "playwright"):
                args = ["npx", "-y", "@playwright/mcp@latest", "--headless"]
                chromium = shutil.which("chromium")
                if chromium:
                    args.extend(["--executable-path", chromium])
                await _run_logged(
                    binary, "mcp", "add", "--scope", "user", "playwright", "--", *args
                )
