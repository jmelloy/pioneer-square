"""Tests for pioneer_worker.tool_installer.ensure_tools_installed."""

from __future__ import annotations

from unittest.mock import AsyncMock, call, patch

import pytest
from pioneer_worker import tool_installer


class _FakeProc:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.killed = False

    async def communicate(self):
        return (b"", b"")

    def kill(self) -> None:
        self.killed = True


def _tool_paths(**overrides) -> dict[str, str]:
    paths = {"claude": "claude", "codex": "codex", "pi": "pi"}
    paths.update(overrides)
    return paths


async def test_already_present_tool_is_not_installed():
    with (
        patch("shutil.which", return_value="/usr/bin/codex"),
        patch("asyncio.create_subprocess_exec", AsyncMock()) as create,
    ):
        await tool_installer.ensure_tools_installed(["codex"], tool_paths=_tool_paths())
    create.assert_not_called()


async def test_missing_tool_is_installed_via_npm():
    with (
        patch("shutil.which", return_value=None),
        patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_FakeProc())) as create,
    ):
        await tool_installer.ensure_tools_installed(["codex"], tool_paths=_tool_paths())
    create.assert_awaited_once_with(
        "npm",
        "install",
        "-g",
        "@openai/codex",
        stdout=-1,
        stderr=-2,
    )


@pytest.mark.parametrize("present", [False, True])
async def test_pi_sets_up_integrations_even_when_already_installed(present, monkeypatch, tmp_path):
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))
    with (
        patch.object(tool_installer, "_is_executable", return_value=present),
        patch.object(tool_installer, "_run_logged", AsyncMock(return_value=True)) as run,
    ):
        await tool_installer.ensure_tools_installed(["pi"], tool_paths=_tool_paths(pi="custom-pi"))
    expected = [] if present else [call("npm", "install", "-g", "@earendil-works/pi-coding-agent")]
    expected.extend(
        [
            call("custom-pi", "install", "npm:pi-subagents"),
            call("custom-pi", "install", "npm:pi-playwright"),
            call(
                "npm", "--prefix", str(tmp_path / "npm/node_modules/pi-playwright"), "run", "setup"
            ),
        ]
    )
    assert run.await_args_list == expected


async def test_failed_playwright_package_install_skips_browser_download():
    with (
        patch.object(tool_installer, "_is_executable", return_value=True),
        patch.object(tool_installer, "_run_logged", AsyncMock(side_effect=[True, False])) as run,
    ):
        await tool_installer.ensure_tools_installed(["pi"], tool_paths=_tool_paths())
    assert run.await_count == 2


@pytest.mark.parametrize("chromium", [None, "/usr/bin/chromium"])
async def test_claude_registers_missing_playwright_server(chromium):
    with (
        patch.object(tool_installer, "_is_executable", return_value=True),
        patch("shutil.which", return_value=chromium),
        patch.object(tool_installer, "_run_logged", AsyncMock(side_effect=[False, True])) as run,
    ):
        await tool_installer.ensure_tools_installed(["claude"], tool_paths=_tool_paths())
    args = ["npx", "-y", "@playwright/mcp@latest", "--headless"]
    if chromium:
        args.extend(["--executable-path", chromium])
    assert run.await_args_list == [
        call("claude", "mcp", "get", "playwright"),
        call("claude", "mcp", "add", "--scope", "user", "playwright", "--", *args),
    ]


async def test_failed_pi_install_skips_subagents():
    with (
        patch("shutil.which", return_value=None),
        patch(
            "asyncio.create_subprocess_exec",
            AsyncMock(return_value=_FakeProc(returncode=1)),
        ) as create,
    ):
        await tool_installer.ensure_tools_installed(["pi"], tool_paths=_tool_paths())
    create.assert_awaited_once()


async def test_unknown_tool_name_is_skipped(caplog):
    import logging

    with (
        caplog.at_level(logging.WARNING, logger="pioneer_worker.tool_installer"),
        patch("shutil.which", return_value=None),
        patch("asyncio.create_subprocess_exec", AsyncMock()) as create,
    ):
        await tool_installer.ensure_tools_installed(["magic_tool"], tool_paths=_tool_paths())
    create.assert_not_called()
    assert any("magic_tool" in r.message for r in caplog.records)


async def test_configured_absolute_path_is_respected(tmp_path):
    exe = tmp_path / "my-claude"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)

    with (
        patch("shutil.which", return_value=None),
        patch.object(tool_installer, "_run_logged", AsyncMock(return_value=True)) as run,
    ):
        await tool_installer.ensure_tools_installed(
            ["claude"], tool_paths=_tool_paths(claude=str(exe))
        )
    run.assert_awaited_once_with(str(exe), "mcp", "get", "playwright")


async def test_npm_not_found_returns_gracefully():
    with (
        patch("shutil.which", return_value=None),
        patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError())),
    ):
        # Should not raise even when npm itself is missing.
        await tool_installer.ensure_tools_installed(["claude"], tool_paths=_tool_paths())


async def test_install_timeout_is_handled(monkeypatch):
    import asyncio

    proc = _FakeProc()

    async def _hang(*args, **kwargs):
        await asyncio.sleep(3600)

    proc.communicate = _hang

    async def fake_wait_for(coro, timeout):
        coro.close()
        raise TimeoutError()

    with (
        patch("shutil.which", return_value=None),
        patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)),
        patch("asyncio.wait_for", fake_wait_for),
    ):
        await tool_installer.ensure_tools_installed(["claude"], tool_paths=_tool_paths())
    assert proc.killed is True
