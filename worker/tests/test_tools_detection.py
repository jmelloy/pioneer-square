"""Tests for --tools CLI flag and _detect_available_tools() path validation."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pioneer_worker import cli, tool_installer
from pioneer_worker.config import Config
from pioneer_worker.worker import Worker


def _make_cfg(**kwargs) -> Config:
    defaults: dict = dict(
        backend_url="ws://localhost:8000",
        guild_id="g12345",
        repos=["owner/repo"],
    )
    defaults.update(kwargs)
    return Config(**defaults)


class TestDetectAvailableTools:
    """Unit tests for Worker._detect_available_tools PATH probing.

    Credentials are stubbed present here so these focus purely on the binary
    PATH logic; credential gating is covered by TestCredentialGating below.
    """

    @pytest.fixture(autouse=True)
    def _creds_present(self):
        with patch.object(Worker, "_tool_has_credentials", AsyncMock(return_value=True)):
            yield

    async def test_tool_on_path_is_included(self):
        """A tool whose binary is found on PATH must appear in _available_tools."""
        cfg = _make_cfg(tools=["claude"], claude_path="claude")
        worker = Worker(cfg)
        with patch("shutil.which", side_effect=lambda x: x if x == "claude" else None):
            await worker._detect_available_tools()
        assert "claude" in worker._available_tools

    async def test_tool_not_on_path_is_excluded(self):
        """A tool whose binary is absent from PATH must be excluded, not raise."""
        cfg = _make_cfg(tools=["codex"], codex_path="codex")
        worker = Worker(cfg)
        with patch("shutil.which", return_value=None):
            await worker._detect_available_tools()
        assert "codex" not in worker._available_tools

    async def test_tool_not_on_path_logs_warning(self, caplog):
        """Absence from PATH must produce a warning log."""
        import logging

        cfg = _make_cfg(tools=["pi"], pi_path="pi")
        worker = Worker(cfg)
        with caplog.at_level(logging.WARNING, logger="pioneer_worker.worker"):
            with patch("shutil.which", return_value=None):
                await worker._detect_available_tools()
        assert any("pi" in r.message and "not found" in r.message for r in caplog.records)

    async def test_only_specified_tools_are_checked(self):
        """When cfg.tools is set, unlisted tools are not probed even if on PATH."""
        cfg = _make_cfg(tools=["claude"], claude_path="claude", codex_path="codex")
        worker = Worker(cfg)
        checked: list[str] = []

        def _fake_which(path: str):
            checked.append(path)
            return path  # pretend everything is present

        with patch("shutil.which", side_effect=_fake_which):
            await worker._detect_available_tools()

        assert "claude" in worker._available_tools
        assert "codex" not in worker._available_tools
        assert "codex" not in checked

    async def test_auto_detect_checks_all_known_tools(self):
        """When cfg.tools is None all known tool binaries must be probed."""
        cfg = _make_cfg(tools=None, claude_path="claude", codex_path="codex", pi_path="pi")
        worker = Worker(cfg)
        checked: list[str] = []

        def _fake_which(path: str):
            checked.append(path)
            return path

        with patch("shutil.which", side_effect=_fake_which):
            await worker._detect_available_tools()

        assert "claude" in checked
        assert "codex" in checked
        assert "pi" in checked
        assert worker._available_tools == ["claude", "codex", "pi"]

    async def test_unknown_tool_name_logs_warning_and_is_skipped(self, caplog):
        """An unrecognised tool name in cfg.tools must be skipped with a warning."""
        import logging

        cfg = _make_cfg(tools=["magic_tool"])
        worker = Worker(cfg)
        with caplog.at_level(logging.WARNING, logger="pioneer_worker.worker"):
            with patch("shutil.which", return_value="/usr/bin/magic_tool"):
                await worker._detect_available_tools()

        assert "magic_tool" not in worker._available_tools
        assert any("magic_tool" in r.message for r in caplog.records)

    async def test_mixed_present_and_absent_tools(self):
        """Only tools actually present on PATH are included; absent ones are silently dropped."""
        cfg = _make_cfg(
            tools=["claude", "codex", "pi"],
            claude_path="claude",
            codex_path="codex",
            pi_path="pi",
        )
        worker = Worker(cfg)

        def _fake_which(path: str):
            return path if path in ("claude", "pi") else None

        with patch("shutil.which", side_effect=_fake_which):
            await worker._detect_available_tools()

        assert worker._available_tools == ["claude", "pi"]
        assert "codex" not in worker._available_tools

    async def test_absolute_path_detected_via_file_check(self, tmp_path):
        """An absolute path to an executable must be detected even when shutil.which returns None."""
        exe = tmp_path / "my-claude"
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)

        cfg = _make_cfg(tools=["claude"], claude_path=str(exe))
        worker = Worker(cfg)
        with patch("shutil.which", return_value=None):
            await worker._detect_available_tools()

        assert "claude" in worker._available_tools

    async def test_absolute_path_nonexistent_excluded(self, tmp_path):
        """An absolute path that doesn't exist must be excluded."""
        cfg = _make_cfg(tools=["claude"], claude_path=str(tmp_path / "no-such-binary"))
        worker = Worker(cfg)
        with patch("shutil.which", return_value=None):
            await worker._detect_available_tools()

        assert "claude" not in worker._available_tools

    async def test_absolute_path_non_executable_excluded(self, tmp_path):
        """An absolute path to a non-executable file must be excluded."""
        non_exe = tmp_path / "claude-data"
        non_exe.write_text("not a script")
        non_exe.chmod(0o644)

        cfg = _make_cfg(tools=["claude"], claude_path=str(non_exe))
        worker = Worker(cfg)
        with patch("shutil.which", return_value=None):
            await worker._detect_available_tools()

        assert "claude" not in worker._available_tools


class TestCredentialGating:
    """A tool present on PATH but missing its credentials is dropped with a warning.

    Credentials now live in the guild env vars (applied before detection);
    the worker no longer runs an interactive login to obtain them.
    """

    async def test_claude_without_credentials_is_excluded(self, caplog, monkeypatch):
        import logging

        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        cfg = _make_cfg(tools=["claude"], claude_path="claude")
        worker = Worker(cfg)
        # No env creds and not locally logged in.
        worker._runners["claude"].probe_credentials = AsyncMock(return_value=False)
        with caplog.at_level(logging.WARNING, logger="pioneer_worker.worker"):
            with patch("shutil.which", return_value="claude"):
                await worker._detect_available_tools()

        assert "claude" not in worker._available_tools
        assert any("credentials" in r.message.lower() for r in caplog.records)

    async def test_claude_with_env_key_is_included(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
        cfg = _make_cfg(tools=["claude"], claude_path="claude")
        worker = Worker(cfg)
        with patch("shutil.which", return_value="claude"):
            await worker._detect_available_tools()
        assert "claude" in worker._available_tools

    async def test_codex_env_key_skips_cli_check(self, monkeypatch):
        # An env OPENAI_API_KEY is a fast-path: codex is included without
        # running `codex doctor`. Asserted against the spawn itself rather than
        # a mocked-out probe method, so the fast path is verified where it now
        # lives — inside CodexRunner.probe_credentials.
        monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
        worker = Worker(_make_cfg(tools=["codex"], codex_path="codex"))
        spawn = AsyncMock()
        with (
            patch("shutil.which", return_value="codex"),
            patch("asyncio.create_subprocess_exec", spawn),
        ):
            await worker._detect_available_tools()
        assert "codex" in worker._available_tools
        spawn.assert_not_awaited()

    async def test_codex_without_key_falls_back_to_cli(self, monkeypatch):
        # No env key → gated on `codex doctor` auth status.
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        cfg = _make_cfg(tools=["codex"], codex_path="codex")
        worker = Worker(cfg)
        worker._runners["codex"].probe_credentials = AsyncMock(return_value=False)
        with patch("shutil.which", return_value="codex"):
            await worker._detect_available_tools()
        assert "codex" not in worker._available_tools

        worker2 = Worker(cfg)
        worker2._runners["codex"].probe_credentials = AsyncMock(return_value=True)
        with patch("shutil.which", return_value="codex"):
            await worker2._detect_available_tools()
        assert "codex" in worker2._available_tools

    async def test_pi_without_models_is_excluded(self):
        # `pi --list-models` returns nothing → dropped.
        cfg = _make_cfg(tools=["pi"], pi_path="pi")
        worker = Worker(cfg)
        worker._runners["pi"].list_models = AsyncMock(return_value=[])
        with patch("shutil.which", return_value="pi"):
            await worker._detect_available_tools()
        assert "pi" not in worker._available_tools

    async def test_pi_with_models_is_included(self):
        # `pi --list-models` returns at least one model → configured.
        cfg = _make_cfg(tools=["pi"], pi_path="pi")
        worker = Worker(cfg)
        worker._runners["pi"].list_models = AsyncMock(return_value=[{"id": "model"}])
        with patch("shutil.which", return_value="pi"):
            await worker._detect_available_tools()
        assert "pi" in worker._available_tools


@pytest.mark.parametrize("result", ["models", "empty", "failure", "timeout", "missing"])
async def test_pi_discovery_reaches_worker_registration(result):
    worker = Worker(_make_cfg(tools=["pi"], pi_path="/custom/pi"))
    worker._tool_env = {"pi": {"PI_TEST_KEY": "test-key"}}
    worker._tool_models["pi"] = [{"provider": "stale", "id": "old-model"}]
    worker._emit = AsyncMock()
    proc = Mock(returncode=1 if result == "failure" else 0)
    output = b"provider model context max-out thinking images\nopenai gpt-5.5 272K 128K yes yes\n"
    proc.communicate = AsyncMock(return_value=(b"" if result == "empty" else output, None))
    proc.wait = AsyncMock()
    if result == "timeout":
        proc.communicate.side_effect = TimeoutError
    spawn = AsyncMock(return_value=proc)
    if result == "missing":
        spawn.side_effect = FileNotFoundError
    worker._send = AsyncMock()

    with (
        patch("shutil.which", return_value="/custom/pi"),
        patch("asyncio.create_subprocess_exec", spawn),
    ):
        await worker._detect_available_tools()
        await worker._emit_welcome()
        await worker._send_worker_register()

    worker._emit.assert_awaited_once_with("Online. Watching for tasks.")
    assert spawn.await_args.args == ("/custom/pi", "--list-models")
    assert spawn.await_args.kwargs["env"]["PI_TEST_KEY"] == "test-key"
    registration = worker._send.await_args.args[0]
    assert registration["type"] == "worker-register"
    if result == "models":
        assert registration["models"]["pi"][0]["id"] == "gpt-5.5"
        assert registration["models"]["pi"][0]["provider"] == "openai"
        assert registration["tools"] == ["pi"]
    else:
        assert registration["models"] == {}
        assert registration["tools"] == []
    if result == "timeout":
        proc.kill.assert_called()
        proc.wait.assert_awaited()


class TestPerToolEnvScoping:
    """Per-tool env vars reach only their own tool and gate credentials without
    leaking into os.environ or the other tools."""

    async def test_env_for_tool_isolates_scoped_vars(self, monkeypatch):
        monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        monkeypatch.setenv("SHARED_VAR", "shared")
        worker = Worker(_make_cfg(env={"LOCAL_SHARED": "local"}))
        worker._tool_env = {
            "claude": {"CLAUDE_CODE_OAUTH_TOKEN": "claude-tok"},
            "pi": {"AWS_BEARER_TOKEN_BEDROCK": "pi-bedrock"},
        }

        claude_env = worker._env_for_tool("claude")
        pi_env = worker._env_for_tool("pi")

        # Each tool sees its own scoped var plus shared env...
        assert claude_env["CLAUDE_CODE_OAUTH_TOKEN"] == "claude-tok"
        assert claude_env["SHARED_VAR"] == "shared"
        assert claude_env["LOCAL_SHARED"] == "local"
        assert pi_env["AWS_BEARER_TOKEN_BEDROCK"] == "pi-bedrock"
        # ...but never the other tool's scoped var.
        assert "AWS_BEARER_TOKEN_BEDROCK" not in claude_env
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in pi_env
        # Scoped vars must not have leaked into the real process environment.
        assert "AWS_BEARER_TOKEN_BEDROCK" not in os.environ
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ

    async def test_bedrock_role_profile_reaches_claude_and_pi_only(self, monkeypatch, tmp_path):
        for key in ("AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_BEARER_TOKEN_BEDROCK"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr("pioneer_worker.bedrock_role._config_dir", lambda: tmp_path / "roles")
        # A guild cannot choose where the profile is written.
        monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "guild-chosen"))
        worker = Worker(_make_cfg())
        worker._tool_env = {
            "claude": {"BEDROCK_ROLE_ARN": "arn:aws:iam::123456789012:role/a"},
            "pi": {"BEDROCK_ROLE_ARN": "arn:aws:iam::210987654321:role/b"},
        }

        claude_env = worker._env_for_tool("claude")
        pi_env = worker._env_for_tool("pi")

        assert claude_env["AWS_PROFILE"] == pi_env["AWS_PROFILE"] == "pioneer-bedrock"
        # One private file per role: two roles never share or overwrite a profile.
        claude_file, pi_file = Path(claude_env["AWS_CONFIG_FILE"]), Path(pi_env["AWS_CONFIG_FILE"])
        assert claude_file != pi_file
        assert claude_file.parent == tmp_path / "roles"
        assert "role/a" in claude_file.read_text() and "role/b" in pi_file.read_text()
        assert oct(claude_file.stat().st_mode & 0o777) == "0o600"
        assert not (tmp_path / "guild-chosen").exists()
        assert "AWS_PROFILE" not in worker._env_for_tool("codex")
        # The worker's own AWS calls (S3 session-log sync) keep the task role.
        assert "AWS_PROFILE" not in os.environ

    async def test_tool_bearer_token_beats_bedrock_role(self, monkeypatch, tmp_path):
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        monkeypatch.setattr("pioneer_worker.bedrock_role._config_dir", lambda: tmp_path)
        monkeypatch.setenv("BEDROCK_ROLE_ARN", "arn:aws:iam::123456789012:role/bedrock")
        worker = Worker(_make_cfg())
        worker._tool_env = {"pi": {"AWS_BEARER_TOKEN_BEDROCK": "pi-bedrock"}}
        assert "AWS_PROFILE" not in worker._env_for_tool("pi")

    async def test_local_tool_env_overrides_fetched_env(self):
        worker = Worker(_make_cfg(tool_env={"pi": {"PI_MODEL": "local-model"}}))
        worker._tool_env = {"pi": {"PI_MODEL": "guild-model"}}
        worker._tool_env.setdefault("pi", {}).update(worker.cfg.tool_env["pi"])
        assert worker._env_for_tool("pi")["PI_MODEL"] == "local-model"

    async def test_scoped_credential_gates_tool_availability(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        cfg = _make_cfg(tools=["claude"], claude_path="claude")
        worker = Worker(cfg)
        worker._runners["claude"].is_authenticated = AsyncMock(return_value=False)
        # Credential present only in the claude-scoped env (never os.environ).
        worker._tool_env = {"claude": {"CLAUDE_CODE_OAUTH_TOKEN": "claude-tok"}}
        with patch("shutil.which", return_value="claude"):
            await worker._detect_available_tools()
        assert "claude" in worker._available_tools


class TestToolsCLIFlag:
    """Tests for the --tools CLI flag wiring through cli.main()."""

    def _write_toml(self, tmp_path, body: str):
        p = tmp_path / "pioneer-worker.toml"
        p.write_text(body)
        return p

    def test_tools_flag_passed_to_config(self, tmp_path, monkeypatch):
        """--tools claude,codex must arrive in cfg.tools as a list."""
        toml_path = self._write_toml(
            tmp_path,
            'backend_url = "ws://x:1"\nguild_id = "g"\n[github]\nrepos = ["owner/repo"]\n',
        )
        captured = {}

        class _FakeWorker:
            def __init__(self, cfg):
                captured["tools"] = cfg.tools

            async def run(self):
                return None

        monkeypatch.setattr(cli, "Worker", _FakeWorker)
        rc = cli.main(["--config", str(toml_path), "--tools", "claude,codex"])
        assert rc == 0
        assert captured["tools"] == ["claude", "codex"]

    def test_no_tools_flag_gives_none(self, tmp_path, monkeypatch):
        """Omitting --tools must leave cfg.tools as None (auto-detect mode)."""
        monkeypatch.delenv("PIONEER_TOOLS", raising=False)
        toml_path = self._write_toml(
            tmp_path,
            'backend_url = "ws://x:1"\nguild_id = "g"\n[github]\nrepos = ["owner/repo"]\n',
        )
        captured = {}

        class _FakeWorker:
            def __init__(self, cfg):
                captured["tools"] = cfg.tools

            async def run(self):
                return None

        monkeypatch.setattr(cli, "Worker", _FakeWorker)
        rc = cli.main(["--config", str(toml_path)])
        assert rc == 0
        assert captured["tools"] is None

    def test_tools_flag_strips_whitespace(self, tmp_path, monkeypatch):
        """Spaces around commas in --tools must be stripped."""
        toml_path = self._write_toml(
            tmp_path,
            'backend_url = "ws://x:1"\nguild_id = "g"\n[github]\nrepos = ["owner/repo"]\n',
        )
        captured = {}

        class _FakeWorker:
            def __init__(self, cfg):
                captured["tools"] = cfg.tools

            async def run(self):
                return None

        monkeypatch.setattr(cli, "Worker", _FakeWorker)
        rc = cli.main(["--config", str(toml_path), "--tools", " claude , pi "])
        assert rc == 0
        assert captured["tools"] == ["claude", "pi"]


class TestInstallToolsCLIFlag:
    """Tests for the --install-tools CLI flag wiring through cli.main()."""

    def _write_toml(self, tmp_path, body: str):
        p = tmp_path / "pioneer-worker.toml"
        p.write_text(body)
        return p

    def test_install_tools_flag_passed_to_config(self, tmp_path, monkeypatch):
        toml_path = self._write_toml(
            tmp_path,
            'backend_url = "ws://x:1"\nguild_id = "g"\n[github]\nrepos = ["owner/repo"]\n',
        )
        captured = {}

        class _FakeWorker:
            def __init__(self, cfg):
                captured["install_tools"] = cfg.install_tools

            async def run(self):
                return None

        monkeypatch.setattr(cli, "Worker", _FakeWorker)
        rc = cli.main(["--config", str(toml_path), "--install-tools", "claude,codex"])
        assert rc == 0
        assert captured["install_tools"] == ["claude", "codex"]

    def test_no_install_tools_flag_gives_none(self, tmp_path, monkeypatch):
        toml_path = self._write_toml(
            tmp_path,
            'backend_url = "ws://x:1"\nguild_id = "g"\n[github]\nrepos = ["owner/repo"]\n',
        )
        captured = {}

        class _FakeWorker:
            def __init__(self, cfg):
                captured["install_tools"] = cfg.install_tools

            async def run(self):
                return None

        monkeypatch.setattr(cli, "Worker", _FakeWorker)
        rc = cli.main(["--config", str(toml_path)])
        assert rc == 0
        assert captured["install_tools"] is None

    def test_empty_install_tools_flag_disables(self, tmp_path, monkeypatch):
        toml_path = self._write_toml(
            tmp_path,
            'backend_url = "ws://x:1"\nguild_id = "g"\n[github]\nrepos = ["owner/repo"]\n',
        )
        captured = {}

        class _FakeWorker:
            def __init__(self, cfg):
                captured["install_tools"] = cfg.install_tools

            async def run(self):
                return None

        monkeypatch.setattr(cli, "Worker", _FakeWorker)
        rc = cli.main(["--config", str(toml_path), "--install-tools", ""])
        assert rc == 0
        assert captured["install_tools"] == []


class TestEnsureToolsInstalled:
    """Tests for Worker._ensure_tools_installed's target-list resolution."""

    async def test_uses_install_tools_when_set(self):
        cfg = _make_cfg(install_tools=["claude"], tools=["claude", "codex"])
        worker = Worker(cfg)
        with patch.object(tool_installer, "ensure_tools_installed", AsyncMock()) as ensure:
            await worker._ensure_tools_installed()
        ensure.assert_awaited_once()
        assert ensure.await_args is not None
        assert ensure.await_args.args[0] == ["claude"]

    async def test_falls_back_to_tools_when_install_tools_unset(self):
        cfg = _make_cfg(install_tools=None, tools=["codex"])
        worker = Worker(cfg)
        with patch.object(tool_installer, "ensure_tools_installed", AsyncMock()) as ensure:
            await worker._ensure_tools_installed()
        assert ensure.await_args is not None
        assert ensure.await_args.args[0] == ["codex"]

    async def test_falls_back_to_all_tools_when_both_unset(self):
        cfg = _make_cfg(install_tools=None, tools=None)
        worker = Worker(cfg)
        with patch.object(tool_installer, "ensure_tools_installed", AsyncMock()) as ensure:
            await worker._ensure_tools_installed()
        assert ensure.await_args is not None
        assert ensure.await_args.args[0] == list(tool_installer.ALL_TOOLS)

    async def test_empty_install_tools_skips_installation(self):
        cfg = _make_cfg(install_tools=[], tools=None)
        worker = Worker(cfg)
        with patch.object(tool_installer, "ensure_tools_installed", AsyncMock()) as ensure:
            await worker._ensure_tools_installed()
        ensure.assert_not_awaited()
