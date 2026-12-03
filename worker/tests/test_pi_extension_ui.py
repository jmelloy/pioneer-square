"""Pi extension dialogs must target a pending request in the exact live process."""

import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
from pioneer_worker.config import Config
from pioneer_worker.pi_runner import PiProcess, run_pi_auto
from pioneer_worker.worker import Worker


def make_process():
    proc = MagicMock(returncode=None)
    proc.stdin.is_closing.return_value = False
    proc.stdin.drain = AsyncMock()
    return PiProcess(proc)


@pytest.mark.parametrize(
    ("method", "answer"),
    [
        ("confirm", {"confirmed": True}),
        ("confirm", {"confirmed": False}),
        ("select", {"value": "Allow"}),
        ("input", {"value": ""}),
        ("editor", {"value": "line one\nline two"}),
        ("input", {"cancelled": True}),
    ],
)
async def test_reply_ui_sends_exact_rpc_response_once(method, answer):
    handle = make_process()
    handle.register_ui_request({"id": "req", "method": method, "options": ["Allow", "Block"]})
    assert await handle.reply_ui({"id": "req", **answer})
    payload = json.loads(handle.proc.stdin.write.call_args.args[0])
    assert payload == {"type": "extension_ui_response", "id": "req", **answer}
    assert not await handle.reply_ui({"id": "req", **answer})
    assert handle.proc.stdin.write.call_count == 1


@pytest.mark.parametrize("answer", [{"value": "not an option"}, {"confirmed": True}, {}])
async def test_invalid_answers_do_not_consume_request(answer):
    handle = make_process()
    handle.register_ui_request({"id": "req", "method": "select", "options": ["Allow"]})
    assert not await handle.reply_ui({"id": "req", **answer})
    handle.proc.stdin.write.assert_not_called()
    assert await handle.reply_ui({"id": "req", "cancelled": True})


async def test_expired_unknown_and_closed_process_replies_are_not_sent():
    handle = make_process()
    handle.register_ui_request({"id": "old", "method": "input", "timeout": 0})
    assert not await handle.reply_ui({"id": "old", "value": "no"})
    assert not await handle.reply_ui({"id": "unknown", "cancelled": True})
    handle.register_ui_request({"id": "closed", "method": "input"})
    handle.proc.returncode = 0
    assert not await handle.reply_ui({"id": "closed", "value": "no"})
    handle.proc.stdin.write.assert_not_called()


async def test_broken_pipe_is_reported_as_undelivered():
    handle = make_process()
    handle.register_ui_request({"id": "req", "method": "confirm"})
    handle.proc.stdin.drain.side_effect = BrokenPipeError
    assert not await handle.reply_ui({"id": "req", "confirmed": True})


async def test_worker_targets_task_and_acknowledges_without_logging_input():
    worker = Worker(Config(backend_url="ws://localhost:8000", guild_id="test", max_agents=2))
    worker._send = AsyncMock()
    first, second = worker.agents
    first.current_task_id, second.current_task_id = "t-one", "t-two"
    first.current_claude, second.current_claude = make_process(), make_process()
    for slot in worker.agents:
        slot.current_claude.register_ui_request({"id": "req", "method": "input"})
    await worker._reply_pi_ui("t-two", {"id": "req", "value": "private answer"})
    first.current_claude.proc.stdin.write.assert_not_called()
    second.current_claude.proc.stdin.write.assert_called_once()
    ack = worker._send.call_args.args[0]
    assert ack["taskId"] == "t-two"
    assert ack["agentId"] == second.agent_id
    assert ack["detail"]["event"]["status"] == "answered"
    assert "private answer" not in json.dumps(ack)
    await worker._reply_pi_ui("t-two", {"id": "req", "value": "duplicate"})
    assert worker._send.call_args.args[0]["detail"]["event"]["status"] == "unavailable"


async def test_listener_routes_only_valid_replies_for_this_worker():
    worker = Worker(Config(backend_url="ws://localhost:8000", guild_id="test", worker_id="w-ui"))
    worker._joined = True
    worker._reply_pi_ui = AsyncMock()
    reply = {"id": "req", "confirmed": True}

    async def messages():
        yield {"type": "pi-ui-response", "workerId": "w-other", "taskId": "t-ui", "response": reply}
        yield {"type": "pi-ui-response", "workerId": "w-ui", "taskId": "t-ui", "response": "bad"}
        yield {"type": "pi-ui-response", "workerId": "w-ui", "taskId": "t-ui", "response": reply}

    worker.ws.messages = messages
    await worker._listen()
    worker._reply_pi_ui.assert_awaited_once_with("t-ui", reply)


async def test_real_runner_registers_dialog_before_emitting_and_accepts_stdin_reply(tmp_path):
    fake_pi = tmp_path / "pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
assert json.loads(sys.stdin.readline()) == {{"type": "get_state"}}
print(json.dumps({{"type": "response", "command": "get_state", "success": True,
                  "data": {{"sessionId": "pi-dialog-session"}}}}), flush=True)
assert json.loads(sys.stdin.readline())["type"] == "prompt"
print(json.dumps({{"type": "extension_ui_request", "id": "req", "method": "confirm"}}), flush=True)
reply = json.loads(sys.stdin.readline())
assert reply == {{"type": "extension_ui_response", "id": "req", "confirmed": True}}
print(json.dumps({{"type": "agent_end"}}), flush=True)
"""
    )
    fake_pi.chmod(0o755)
    handles = []

    async def emit(line, detail=None):
        if detail and detail.get("event", {}).get("type") == "extension_ui_request":
            assert await handles[0].reply_ui({"id": "req", "confirmed": True})

    result = await run_pi_auto(
        "confirm", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi), on_proc=handles.append
    )
    assert result[0] is True
