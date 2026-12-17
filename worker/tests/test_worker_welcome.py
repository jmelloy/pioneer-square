"""The welcome discovers Pi models rather than relying on startup's cached catalog."""

import sys
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pioneer_worker.config import Config
from pioneer_worker.worker import Worker


@pytest.mark.parametrize("result", ["models", "empty", "failure", "timeout", "missing"])
async def test_welcome_runs_configured_pi_and_includes_fresh_models(result):
    worker = Worker(
        Config(
            backend_url="ws://localhost:8000", guild_id="test", tools=["pi"], pi_path="/custom/pi"
        )
    )
    worker._tool_env = {"pi": {"PI_TEST_KEY": "welcome-key"}}
    worker._tool_models["pi"] = [{"provider": "stale", "id": "old-model"}]
    worker._emit = AsyncMock()
    worker._send = AsyncMock()
    proc = Mock(returncode=1 if result == "failure" else 0)
    output = b"provider model context max-out thinking images\nopenai gpt-5.5 272K 128K yes yes\n"
    proc.communicate = AsyncMock(return_value=(b"" if result == "empty" else output, None))
    proc.wait = AsyncMock()
    if result == "timeout":
        proc.communicate.side_effect = TimeoutError
    spawn = AsyncMock(return_value=proc)
    if result == "missing":
        spawn.side_effect = FileNotFoundError

    with patch("asyncio.create_subprocess_exec", spawn):
        await worker._emit_welcome()
    await worker._send_worker_register()

    spawn.assert_awaited_once()
    assert spawn.await_args.args == ("/custom/pi", "--list-models")
    assert spawn.await_args.kwargs["env"]["PI_TEST_KEY"] == "welcome-key"
    message = worker._emit.await_args.args[0]
    assert message.startswith("Online. Watching for tasks.")
    assert "old-model" not in message
    registration = worker._send.await_args.args[0]
    if result == "models":
        assert "Available Pi models:\n- openai/gpt-5.5" in message
        assert registration["models"]["pi"][0]["id"] == "gpt-5.5"
    else:
        assert "Pi models unavailable." in message
        assert "pi" not in registration["models"]
    if result == "timeout":
        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()


async def test_welcome_executes_pi_binary(tmp_path):
    pi = tmp_path / "configured-pi"
    pi.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "assert sys.argv[1:] == ['--list-models']\n"
        "assert os.environ['PI_TEST_KEY'] == 'welcome-key'\n"
        "print('provider model context max-out thinking images')\n"
        "print('openai gpt-5.5 272K 128K yes yes')\n"
    )
    pi.chmod(0o755)
    worker = Worker(
        Config(backend_url="ws://localhost:8000", guild_id="test", tools=["pi"], pi_path=str(pi))
    )
    worker._tool_env = {"pi": {"PI_TEST_KEY": "welcome-key"}}
    worker._emit = AsyncMock()
    await worker._emit_welcome()
    worker._emit.assert_awaited_once_with(
        "Online. Watching for tasks.\nAvailable Pi models:\n- openai/gpt-5.5"
    )


async def test_welcome_does_not_probe_pi_when_disabled():
    worker = Worker(Config(backend_url="ws://localhost:8000", guild_id="test", tools=["claude"]))
    worker._emit = AsyncMock()
    with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
        await worker._emit_welcome()
    spawn.assert_not_awaited()
    worker._emit.assert_awaited_once_with("Online. Watching for tasks.")
