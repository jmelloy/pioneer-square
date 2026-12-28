"""Unit tests for pioneer_worker.pi_runner."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from unittest.mock import patch

import pytest
from pioneer_worker.pi_runner import (
    parse_pi_event,
    parse_pi_model_rows,
    pi_models_glob,
    pi_provider_arg,
    run_pi_auto,
)

# ---------------------------------------------------------------------------
# pi_provider_arg — pioneer provider id -> pi CLI provider name
# ---------------------------------------------------------------------------


def test_pi_provider_arg_maps_bedrock():
    # pi rejects "bedrock"; it must become "amazon-bedrock".
    assert pi_provider_arg("bedrock") == "amazon-bedrock"


def test_pi_provider_arg_passes_through_unmapped():
    assert pi_provider_arg("anthropic") == "anthropic"
    assert pi_provider_arg("openai") == "openai"


def test_pi_provider_arg_none():
    assert pi_provider_arg(None) is None


# ---------------------------------------------------------------------------
# pi_models_glob — provider-only runs must not land on Amazon Nova
# ---------------------------------------------------------------------------


def test_pi_models_glob_bedrock_without_model_avoids_nova():
    """A bare `amazon-bedrock/*` glob makes pi pick amazon.nova-2-lite-v1:0."""
    glob = pi_models_glob("bedrock")
    assert glob == "amazon-bedrock/us.anthropic.claude-sonnet*"
    assert "nova" not in glob


def test_pi_models_glob_bedrock_with_model_stays_wide():
    # An explicit --model decides the model; the glob only switches provider.
    assert pi_models_glob("bedrock", "us.anthropic.claude-haiku-4-5-20251001-v1:0") == (
        "amazon-bedrock/*"
    )


def test_pi_models_glob_unmapped_provider_passes_through():
    assert pi_models_glob("anthropic") == "anthropic/*"
    assert pi_models_glob("openai", "gpt-5.5") == "openai/*"


# ---------------------------------------------------------------------------
# parse_pi_model_rows
# ---------------------------------------------------------------------------


def test_parse_pi_model_rows_current_table():
    output = """provider        model                         context  max-out  thinking  images
amazon-bedrock  us.anthropic.claude-haiku     200K     64K      yes       yes
openai-codex    gpt-5.5                       272K     128K     yes       yes
Warning: ignored
"""
    assert parse_pi_model_rows(output) == [
        {
            "provider": "amazon-bedrock",
            "id": "us.anthropic.claude-haiku",
            "name": "us.anthropic.claude-haiku",
            "context": "200K",
            "maxOutput": "64K",
            "thinking": True,
            "images": True,
        },
        {
            "provider": "openai-codex",
            "id": "gpt-5.5",
            "name": "gpt-5.5",
            "context": "272K",
            "maxOutput": "128K",
            "thinking": True,
            "images": True,
        },
    ]


# ---------------------------------------------------------------------------
# parse_pi_event
# ---------------------------------------------------------------------------


def test_parse_agent_start():
    text, _, last = parse_pi_event({"type": "agent_start"}, "")
    assert text == "[pi] agent started"
    assert last == ""


def test_parse_message_update_full_text():
    event = {
        "type": "message_update",
        "message": {"content": [{"type": "text", "text": "Hello world"}]},
    }
    text, _, last = parse_pi_event(event, "")
    assert text == "Hello world"
    assert last == "Hello world"


def test_parse_message_update_current_rpc_text_delta():
    event = {
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "delta": "Hello"},
    }
    text, _, last = parse_pi_event(event, "")
    assert text == "Hello"
    assert last == "Hello"


def test_parse_message_end_current_rpc_final_text_no_duplicate():
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "Hello"}]},
    }
    text, _, last = parse_pi_event(event, "Hello")
    assert text is None
    assert last == "Hello"


def test_parse_message_update_delta_only():
    event = {
        "type": "message_update",
        "message": {"content": [{"type": "text", "text": "Hello world extended"}]},
    }
    text, _, last = parse_pi_event(event, "Hello world")
    # delta = " extended" (stripped) which has content
    assert text is not None
    assert "extended" in text
    assert last == "Hello world extended"


def test_parse_message_update_whitespace_delta_returns_none():
    event = {
        "type": "message_update",
        "message": {"content": [{"type": "text", "text": "Hello world  "}]},
    }
    # delta is only whitespace → None
    text, _, last = parse_pi_event(event, "Hello world  ")
    assert text is None


def test_parse_tool_execution_start_bash():
    event = {
        "type": "tool_execution_start",
        "toolName": "bash",
        "args": {"command": "ls -la"},
    }
    text, _, _ = parse_pi_event(event, "")
    assert text == "▶ bash: ls -la"


def test_parse_tool_execution_start_read():
    event = {
        "type": "tool_execution_start",
        "toolName": "read",
        "args": {"path": "/tmp/foo.py"},
    }
    text, _, _ = parse_pi_event(event, "")
    assert text == "▶ read: /tmp/foo.py"


def test_parse_tool_execution_start_edit():
    event = {
        "type": "tool_execution_start",
        "toolName": "edit",
        "args": {"file_path": "/tmp/bar.py"},
    }
    text, _, _ = parse_pi_event(event, "")
    assert text == "▶ edit: /tmp/bar.py"


def test_parse_tool_execution_start_read_strips_worktree_prefix():
    event = {
        "type": "tool_execution_start",
        "toolName": "read",
        "args": {"path": "/work/dnsid/w-4de676/t-vdfpj3/dnsid-infra/envs/dev/main.tf"},
    }
    text, _, _ = parse_pi_event(event, "")
    assert text == "▶ read: dnsid-infra/envs/dev/main.tf"


def test_parse_tool_execution_start_unknown():
    event = {
        "type": "tool_execution_start",
        "toolName": "custom_tool",
        "args": {"key": "val"},
    }
    text, _, _ = parse_pi_event(event, "")
    assert text is not None
    assert "custom_tool" in text


def test_parse_tool_execution_end_success():
    event = {
        "type": "tool_execution_end",
        "result": {"content": [{"type": "text", "text": "output text"}]},
        "isError": False,
    }
    text, _, _ = parse_pi_event(event, "")
    assert text == "  → output text"


def test_parse_tool_execution_end_error():
    event = {
        "type": "tool_execution_end",
        "result": {"content": [{"type": "text", "text": "command failed"}]},
        "isError": True,
    }
    text, _, _ = parse_pi_event(event, "")
    assert text == "  ✗ command failed"


def test_parse_tool_execution_end_empty_preserves_completion():
    event = {
        "type": "tool_execution_end",
        "result": {"content": []},
        "isError": False,
    }
    text, detail, _ = parse_pi_event(event, "")
    assert text == "  → (no output)"
    assert detail["is_error"] is False
    assert detail["result"] == {"content": []}


@pytest.mark.parametrize("is_error", [False, True])
def test_parse_tool_execution_end_preserves_structured_result(is_error):
    result = {
        "content": [
            {"type": "text", "text": "  first line\nsecond line  "},
            {"type": "image", "data": "aW1hZ2U=", "mimeType": "image/png"},
            {"type": "custom", "payload": {"items": [1, None, False]}},
        ],
        "details": {"kind": "tool.snapshot", "version": 1, "runs": [{"id": "run-1"}]},
        "structuredContent": {"status": "complete"},
    }
    event = {
        "type": "tool_execution_end",
        "toolCallId": "call-1",
        "toolName": "custom_tool",
        "result": result,
        "isError": is_error,
    }
    text, detail, last = parse_pi_event(event, "answer")
    prefix = "  ✗ " if is_error else "  → "
    assert text == f"{prefix}first line (+1 lines)"
    assert detail == {
        "toolType": "tool_result",
        "output": "first line\nsecond line",
        "is_error": is_error,
        "toolCallId": "call-1",
        "name": "custom_tool",
        "result": result,
    }
    assert last == "answer"


@pytest.mark.parametrize(
    "result_fields",
    [{}, {"result": {"details": {"items": []}, "structuredContent": {"count": 0}}}],
)
def test_parse_tool_execution_end_without_text_preserves_result(result_fields):
    text, detail, last = parse_pi_event({"type": "tool_execution_end", **result_fields}, "")
    assert text == "  → (no output)"
    assert detail == {
        "toolType": "tool_result",
        "output": "(no output)",
        "is_error": False,
        "result": result_fields.get("result", {}),
    }
    assert last == ""


def test_parse_tool_execution_end_multiline_shows_count():
    event = {
        "type": "tool_execution_end",
        "result": {"content": [{"type": "text", "text": "line1\nline2\nline3"}]},
        "isError": False,
    }
    text, _, _ = parse_pi_event(event, "")
    assert text is not None
    assert "+2 lines" in text


def test_parse_tool_execution_end_preserves_full_output_in_detail():
    """The display line is truncated to the first line, but detail carries the full output (#781)."""
    long_output = "\n".join(f"line{i}" for i in range(100))
    event = {
        "type": "tool_execution_end",
        "result": {"content": [{"type": "text", "text": long_output}]},
        "isError": False,
    }
    text, detail, _ = parse_pi_event(event, "")
    assert text == "  → line0 (+99 lines)"
    assert detail == {
        "toolType": "tool_result",
        "output": long_output,
        "is_error": False,
        "result": event["result"],
    }


def test_parse_tool_execution_start_preserves_full_input_in_detail():
    event = {
        "type": "tool_execution_start",
        "toolName": "bash",
        "args": {"command": "ls -la"},
    }
    _, detail, _ = parse_pi_event(event, "")
    assert detail == {"toolType": "tool_use", "name": "bash", "input": {"command": "ls -la"}}


def test_parse_unknown_event_preserves_payload():
    event = {"type": "unknown_type", "custom": "value"}
    text, detail, last = parse_pi_event(event, "existing")
    assert text == "[pi-json] unknown_type"
    assert detail == {"toolType": "pi_json", "event": event}
    assert last == "existing"


def test_parse_tool_progress_preserves_partial_result():
    event = {
        "type": "tool_execution_update",
        "toolName": "bash",
        "toolCallId": "call-1",
        "partialResult": {"content": [{"type": "text", "text": "Running tests"}]},
    }
    text, detail, last = parse_pi_event(event, "answer")
    assert text == "[pi] bash running"
    assert detail == {"toolType": "pi_json", "event": event, "output": "Running tests"}
    assert last == "answer"


def test_parse_thinking_end_preserves_full_thought_without_changing_answer():
    thinking = "Consider the edge cases. " * 20
    text, detail, last = parse_pi_event(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_end", "content": thinking},
        },
        "answer",
    )
    assert text.startswith("[thinking] ")
    assert detail["toolType"] == "thinking"
    assert detail["fullText"] == thinking.strip()
    assert last == "answer"


@pytest.mark.parametrize(
    "event_type", ["turn_start", "turn_end", "message_start", "agent_end", "response"]
)
def test_parse_bookkeeping_stays_quiet(event_type):
    assert parse_pi_event({"type": event_type}, "answer") == (None, None, "answer")


def test_parse_empty_event_returns_none():
    text, _, last = parse_pi_event({}, "abc")
    assert text is None
    assert last == "abc"


# ---------------------------------------------------------------------------
# run_pi_auto — integration with fake pi scripts
# ---------------------------------------------------------------------------


async def test_run_pi_auto_success(tmp_path) -> None:
    """Happy path: pi emits agent_start → message_update → agent_end and exits."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{"type": "agent_start"}}), flush=True)
print(json.dumps({{"type": "message_update", "message": {{"content": [{{"type": "text", "text": "Task done"}}]}}}}), flush=True)
print(json.dumps({{"type": "agent_end"}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    assert success is True
    assert stop_reason == "success"
    assert "[pi] agent started" in emitted
    assert last_text == "Task done"
    assert session_id is None  # no session event emitted by this fake
    for line in emitted:
        assert not line.endswith("\n"), f"trailing newline in emitted line: {line!r}"


async def test_run_pi_auto_emits_thinking_and_progress_details(tmp_path) -> None:
    events = [
        {"type": "agent_start"},
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "Answer"},
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_end", "content": "Check edge cases"},
        },
        {
            "type": "tool_execution_update",
            "toolName": "bash",
            "partialResult": {"content": [{"type": "text", "text": "Tests running"}]},
        },
        {"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3},
        {"type": "agent_end"},
    ]
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"#!{sys.executable}\nimport json\n"
        + f"events = json.loads({json.dumps(events)!r})\n"
        + "for event in events:\n    print(json.dumps(event), flush=True)\n",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)
    emitted = []

    async def emit(line, detail=None):
        emitted.append((line, detail))

    success, _, last_text, _ = await run_pi_auto(
        "work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )
    assert success
    assert last_text == "Answer"
    thinking_index = next(
        i for i, (_, d) in enumerate(emitted) if d and d.get("toolType") == "thinking"
    )
    answer, detail = emitted[thinking_index - 1]
    assert answer == "Answer"
    assert detail["toolType"] == "assistant_message"
    assert detail["text"] == "Answer"
    assert emitted[thinking_index][1]["fullText"] == "Check edge cases"
    assert any(d and d.get("output") == "Tests running" for _, d in emitted)
    assert any(d and d.get("event", {}).get("type") == "auto_retry_start" for _, d in emitted)


async def test_run_pi_auto_current_rpc_text_delta_success(tmp_path) -> None:
    """Current pi RPC streams text in assistantMessageEvent.text_delta, not message.content."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{"type": "response", "command": "prompt", "success": True}}), flush=True)
print(json.dumps({{"type": "agent_start"}}), flush=True)
print(json.dumps({{"type": "message_start", "message": {{"role": "assistant", "content": []}}}}), flush=True)
print(json.dumps({{"type": "message_update", "assistantMessageEvent": {{"type": "text_delta", "delta": "Task "}}}}), flush=True)
print(json.dumps({{"type": "message_update", "assistantMessageEvent": {{"type": "text_delta", "delta": "done"}}}}), flush=True)
print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "Task done"}}]}}}}), flush=True)
print(json.dumps({{"type": "agent_end"}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, last_text, _session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    assert success is True
    assert stop_reason == "success"
    assert "Task done" in "".join(emitted)
    assert last_text == "Task done"


async def test_run_pi_auto_current_rpc_message_error_is_failure(tmp_path) -> None:
    """Current pi RPC reports provider failures as assistant messages with stopReason=error."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
msg = {{"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "provider exploded"}}
print(json.dumps({{"type": "response", "command": "prompt", "success": True}}), flush=True)
print(json.dumps({{"type": "agent_start"}}), flush=True)
print(json.dumps({{"type": "message_start", "message": msg}}), flush=True)
print(json.dumps({{"type": "message_end", "message": msg}}), flush=True)
print(json.dumps({{"type": "agent_end", "messages": [msg]}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, _last_text, _session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    assert success is False
    assert stop_reason == "error_during_execution"
    assert any("provider exploded" in line for line in emitted)


async def test_run_pi_auto_publishes_proc_handle(tmp_path) -> None:
    """on_proc receives a live, terminate-capable handle for the pi subprocess."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{"type": "agent_end"}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    handles: list[object] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        pass

    await run_pi_auto(
        "do the work",
        str(tmp_path),
        emit=emit,
        pi_path=os.fspath(fake_pi),
        on_proc=handles.append,
    )

    assert len(handles) == 1
    handle = handles[0]
    assert hasattr(handle, "terminate")
    assert hasattr(handle, "send_message")
    # terminate() on an already-exited proc is a no-op, not a crash.
    await handle.terminate()


async def test_run_pi_auto_not_found(tmp_path) -> None:
    """Missing pi binary → FileNotFoundError → returns (False, 'no_events', '', None)."""
    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path="/nonexistent/pi-binary-xyz"
    )

    assert success is False
    assert stop_reason == "no_events"
    assert session_id is None
    assert any("not found" in line for line in emitted)


async def test_run_pi_auto_prompt_rejected(tmp_path) -> None:
    """Pi sends a failed response event → saw_error=True, stop_reason='error_during_execution'."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{"type": "response", "command": "prompt", "success": False, "error": "auth failure"}}), flush=True)
sys.exit(1)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    assert success is False
    assert stop_reason == "error_during_execution"
    assert any("auth failure" in line for line in emitted)


async def test_run_pi_auto_non_json_stdout(tmp_path) -> None:
    """Non-JSON stdout lines are emitted verbatim and don't crash the runner."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print("plain text line", flush=True)
print(json.dumps({{"type": "agent_end"}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, _, _sid = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    assert "plain text line" in emitted
    assert stop_reason == "success"


async def test_run_pi_auto_message_update_error(tmp_path) -> None:
    """assistantMessageEvent error in message_update sets saw_error."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
event = {{
    "type": "message_update",
    "assistantMessageEvent": {{"type": "error", "reason": "context_limit"}},
    "message": {{"content": []}}
}}
print(json.dumps(event), flush=True)
sys.exit(1)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, _, _sid = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    assert success is False
    assert stop_reason == "error_during_execution"
    assert any("context_limit" in line for line in emitted)


async def test_run_pi_auto_hung_process_is_killed(tmp_path, monkeypatch) -> None:
    """Pi doesn't exit after agent_end + stdin close → timeout fires, SIGKILL sent."""
    import pioneer_worker.pi_runner as pi_runner_mod

    monkeypatch.setattr(pi_runner_mod, "_WAIT_TIMEOUT", 0.1)

    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys, signal, time

print(json.dumps({{"type": "agent_end"}}), flush=True)

# Ignore SIGTERM so only SIGKILL (proc.kill()) will stop us.
signal.signal(signal.SIGTERM, signal.SIG_IGN)
while True:
    time.sleep(0.05)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    # Should complete (not hang) even though pi refuses to exit on its own.
    success, stop_reason, _, _sid = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    # agent_end was received, so stop_reason should be success regardless of
    # how the process was ultimately reaped.
    assert stop_reason == "success"


async def test_run_pi_auto_large_line_does_not_crash(tmp_path) -> None:
    """A stdout line larger than the default 64 KB limit must not crash the runner."""
    fake_pi = tmp_path / "fake-pi"
    # Write a line that is 2 MB long (well above asyncio's default 64 KB limit but
    # within the 10 MB _STREAM_LIMIT, so it succeeds cleanly).
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print("x" * 2 * 1024 * 1024, flush=True)
print(json.dumps({{"type": "agent_end"}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    # Should complete without raising — either success or graceful error.
    success, stop_reason, _, _sid = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    # The 2 MB line is below the 10 MB _STREAM_LIMIT, so the runner completes cleanly.
    assert stop_reason == "success"


async def test_run_pi_auto_limit_overrun_skips_and_continues() -> None:
    """LimitOverrunError on the first readline is logged and skipped; the
    following agent_end line is still processed and stop_reason is success.
    Uses a fully-mocked subprocess so no real process is spawned."""
    from unittest.mock import AsyncMock, MagicMock, patch

    # --- stdout behaviour ---
    # readline: first call raises LimitOverrunError; second returns agent_end; third is EOF.
    readline_queue = [
        asyncio.LimitOverrunError("line too long", 0),
        b'{"type":"agent_end"}\n',
        b"",
    ]
    readline_pos = [0]

    async def _readline() -> bytes:
        idx = readline_pos[0]
        readline_pos[0] += 1
        val = readline_queue[idx] if idx < len(readline_queue) else b""
        if isinstance(val, BaseException):
            raise val
        return val

    # read(1): drain loop reads two bytes — 'x' then '\n' — to simulate the
    # tail of the oversized line, stopping exactly at the newline.
    read_queue = [b"x", b"\n"]
    read_pos = [0]

    async def _read(n: int) -> bytes:
        idx = read_pos[0]
        read_pos[0] += 1
        return read_queue[idx] if idx < len(read_queue) else b""

    fake_stdout = MagicMock()
    fake_stdout.readline = _readline
    fake_stdout.read = _read

    # --- stderr: empty async generator ---
    async def _empty_stderr():
        return
        yield  # make it an async generator

    # --- stdin ---
    fake_stdin = MagicMock()
    fake_stdin.write = MagicMock()
    fake_stdin.drain = AsyncMock()
    fake_stdin.close = MagicMock()
    fake_stdin.is_closing = MagicMock(return_value=False)

    # --- process ---
    fake_proc = MagicMock()
    fake_proc.pid = 99999
    fake_proc.returncode = 0  # already exited — finally block skips kill
    fake_proc.stdout = fake_stdout
    fake_proc.stderr = _empty_stderr()
    fake_proc.stdin = fake_stdin
    fake_proc.wait = AsyncMock(return_value=0)

    async def _fake_create(*args: object, **kwargs: object):
        return fake_proc

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    with patch("asyncio.create_subprocess_exec", new=_fake_create):
        success, stop_reason, _, _sid = await run_pi_auto("/tmp", "/tmp", emit=emit)

    # The oversized-line error must have been reported.
    assert any("too large" in line for line in emitted)
    # agent_end was processed → success is True (not merely exit_code==0).
    assert success is True
    assert stop_reason == "success"
    # No emitted line should carry a spurious trailing newline.
    for line in emitted:
        assert not line.endswith("\n"), f"trailing newline in emitted line: {line!r}"


async def test_run_pi_auto_stderr_forwarded(tmp_path) -> None:
    """Stderr lines from pi are forwarded to emit with [stderr] prefix."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print("warning from pi", file=sys.stderr, flush=True)
print(json.dumps({{"type": "agent_end"}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    await run_pi_auto("do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi))

    assert any("[stderr]" in line and "warning from pi" in line for line in emitted)


# ---------------------------------------------------------------------------
# Goal 1: Error & Crash Reporting
# ---------------------------------------------------------------------------


async def test_run_pi_auto_nonzero_exit_emits_error(tmp_path) -> None:
    """Pi exits non-zero without agent_end → error chunk emitted, success=False."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{"type": "agent_start"}}), flush=True)
print(json.dumps({{"type": "message_update", "message": {{"content": [{{"type": "text", "text": "partial"}}]}}}}), flush=True)
sys.exit(2)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    assert success is False
    assert stop_reason == "error_during_execution"
    # Partial text should be preserved
    assert last_text == "partial"
    # An explicit error message about the exit code must be emitted
    assert any("non-zero" in line and "2" in line for line in emitted), emitted


async def test_run_pi_auto_crash_with_stderr(tmp_path) -> None:
    """Pi crashes (non-zero + stderr) → both stderr and exit-code error are surfaced."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print("fatal: segfault", file=sys.stderr, flush=True)
sys.exit(139)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    assert success is False
    assert stop_reason == "error_during_execution"
    # Stderr forwarded
    assert any("[stderr]" in line and "fatal" in line for line in emitted), emitted
    # Non-zero exit explicitly reported
    assert any("non-zero" in line for line in emitted), emitted


async def test_run_pi_auto_zero_exit_no_agent_end(tmp_path) -> None:
    """Pi exits 0 but never emits agent_end → not treated as success (no clean agent_end)."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{"type": "agent_start"}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    # exit_code == 0 but agent_ended_ok is False → success must be False
    assert success is False
    # stop_reason is "success" because exit_code==0 path sets it, but agent_ended_ok
    # gate prevents returning success=True
    assert stop_reason in ("success", "no_events")


# ---------------------------------------------------------------------------
# Goal 2: No "no-session" mode — session_id extraction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("session_data", [{"sessionId": "pi-session"}, {}, {"sessionId": 123}])
async def test_run_pi_auto_captures_rpc_session_id(tmp_path, session_data) -> None:
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
assert json.loads(sys.stdin.readline()) == {{"type": "get_state"}}
print(json.dumps({{"type": "response", "command": "get_state", "success": True,
                  "data": {session_data!r}}}), flush=True)
assert json.loads(sys.stdin.readline())["type"] == "prompt"
print(json.dumps({{"type": "agent_start"}}), flush=True)
print(json.dumps({{"type": "agent_end"}}), flush=True)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)
    handles = []

    async def emit(line: str, detail: dict | None = None) -> None:
        pass

    success, _, _, session_id = await run_pi_auto(
        "do the work",
        str(tmp_path),
        emit=emit,
        pi_path=os.fspath(fake_pi),
        on_proc=handles.append,
    )

    expected = "pi-session" if session_data.get("sessionId") == "pi-session" else None
    assert success is True
    assert session_id == expected
    assert handles[0].session_id == expected


async def test_run_pi_auto_extracts_session_id_from_agent_start(tmp_path) -> None:
    """Session ID in agent_start is returned from run_pi_auto."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{"type": "agent_start", "session_id": "sess-abc123"}}), flush=True)
print(json.dumps({{"type": "agent_end"}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    assert success is True
    assert session_id == "sess-abc123"


async def test_run_pi_auto_extracts_session_id_camel_case(tmp_path) -> None:
    """sessionId (camelCase) in agent_start is also accepted."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{"type": "agent_start", "sessionId": "sess-xyz999"}}), flush=True)
print(json.dumps({{"type": "agent_end"}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    assert success is True
    assert session_id == "sess-xyz999"


async def test_run_pi_auto_no_session_flag_absent(tmp_path) -> None:
    """The --no-session flag must NOT appear in the pi command invocation."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
# Fail if --no-session is passed so the test catches regression
if "--no-session" in sys.argv:
    print(json.dumps({{"type": "response", "command": "prompt", "success": False,
                       "error": "--no-session flag was passed"}}), flush=True)
    sys.exit(1)
print(json.dumps({{"type": "agent_end"}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    assert success is True, f"emitted: {emitted}"
    assert not any("--no-session" in line for line in emitted)


# ---------------------------------------------------------------------------
# Goal 3: Cost Tracking via on_usage callback
# ---------------------------------------------------------------------------


async def test_run_pi_auto_usage_from_agent_end(tmp_path) -> None:
    """Usage data in agent_end is forwarded to on_usage as a 'result' record."""
    fake_pi = tmp_path / "fake-pi"
    usage = {"inputTokens": 100, "outputTokens": 50}
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{"type": "agent_end", "usage": {json.dumps(usage)}, "cost_usd": 0.0042, "model": "pi-1"}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []
    usage_records: list[dict] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    async def on_usage(rec: dict) -> None:
        usage_records.append(rec)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi), on_usage=on_usage
    )

    assert success is True
    assert len(usage_records) == 1
    rec = usage_records[0]
    assert rec["kind"] == "result"
    assert rec["input_tokens"] == 100
    assert rec["output_tokens"] == 50
    assert rec["cost_usd"] == pytest.approx(0.0042)
    assert rec["model"] == "pi-1"


async def test_run_pi_auto_ignores_partial_message_update_usage(tmp_path) -> None:
    """Partial counters without final messages cannot establish per-call usage."""
    fake_pi = tmp_path / "fake-pi"
    usage = {"inputTokens": 20, "outputTokens": 10}
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{
    "type": "message_update",
    "usage": {json.dumps(usage)},
    "model": "pi-1",
    "message": {{"content": [{{"type": "text", "text": "hello"}}]}}
}}), flush=True)
print(json.dumps({{"type": "agent_end"}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []
    usage_records: list[dict] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    async def on_usage(rec: dict) -> None:
        usage_records.append(rec)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi), on_usage=on_usage
    )

    assert success is True
    assert len(usage_records) == 1
    assert usage_records[0]["kind"] == "result"
    assert usage_records[0]["stop_reason"] == "usage_incomplete"
    assert "input_tokens" not in usage_records[0]


async def test_run_pi_auto_no_usage_callback_still_works(tmp_path) -> None:
    """Passing no on_usage callback is fine — runner completes without error."""
    fake_pi = tmp_path / "fake-pi"
    usage = {"inputTokens": 5, "outputTokens": 3}
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{"type": "agent_end", "usage": {json.dumps(usage)}}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )
    assert success is True


async def test_parse_pi_usage_zero_input_tokens_not_ignored() -> None:
    """inputTokens=0 must not fall through to input_tokens via or-chaining."""
    from pioneer_worker.pi_runner import _parse_pi_usage

    # If or-chaining is used, 0 (falsy) would cause fallthrough to input_tokens=99.
    event = {"usage": {"inputTokens": 0, "input_tokens": 99, "outputTokens": 5}}
    result = _parse_pi_usage(event)
    assert result is not None
    assert result["input_tokens"] == 0
    assert result["output_tokens"] == 5


async def test_parse_pi_usage_current_rpc_fields() -> None:
    """Current pi RPC uses input/output/cacheRead/cacheWrite inside usage."""
    from pioneer_worker.pi_runner import _parse_pi_usage

    event = {"usage": {"input": 10, "output": 3, "cacheRead": 2, "cacheWrite": 1}}
    result = _parse_pi_usage(event)
    assert result == {
        "input_tokens": 10,
        "output_tokens": 3,
        "cache_read_input_tokens": 2,
        "cache_creation_input_tokens": 1,
    }


async def test_run_pi_auto_no_double_error_when_saw_error(tmp_path) -> None:
    """When a message_update error is already forwarded, a non-zero exit must not
    emit a second error chunk (double-error bug)."""
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
event = {{
    "type": "message_update",
    "assistantMessageEvent": {{"type": "error", "reason": "context_limit"}},
    "message": {{"content": []}}
}}
print(json.dumps(event), flush=True)
sys.exit(1)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    success, stop_reason, _, _sid = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )

    assert success is False
    assert stop_reason == "error_during_execution"
    assert any("context_limit" in line for line in emitted)
    # No second error chunk about the non-zero exit code.
    assert not any("non-zero" in line for line in emitted), emitted


async def test_run_pi_auto_snake_case_usage_fields(tmp_path) -> None:
    """Snake_case usage fields (input_tokens/output_tokens) are parsed correctly."""
    fake_pi = tmp_path / "fake-pi"
    usage = {"input_tokens": 77, "output_tokens": 33}
    fake_pi.write_text(
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{"type": "agent_end", "usage": {json.dumps(usage)}}}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)

    emitted: list[str] = []
    usage_records: list[dict] = []

    async def emit(line: str, detail: dict | None = None) -> None:
        emitted.append(line)

    async def on_usage(rec: dict) -> None:
        usage_records.append(rec)

    success, stop_reason, last_text, session_id = await run_pi_auto(
        "do the work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi), on_usage=on_usage
    )

    assert success is True
    assert len(usage_records) == 1
    assert usage_records[0]["input_tokens"] == 77
    assert usage_records[0]["output_tokens"] == 33


@pytest.mark.parametrize(
    "aggregate,second_cost,expected_cost",
    [
        ({}, 0.02, 0.03),
        ({}, None, None),
        ({"cost_usd": 0.0, "costUsd": 9.0}, 0.02, 0.0),
        ({"costUsd": 0.0}, None, 0.0),
        ({"usage": {"input": 99, "output": 88, "cost": {"total": 0.0}}}, 0.02, 0.0),
    ],
)
async def test_run_pi_auto_agent_end_final_messages_usage(
    tmp_path, aggregate, second_cost, expected_cost
) -> None:
    """Count mixed-model final messages once, not each repeated streaming snapshot."""
    messages = [
        {
            "role": "assistant",
            "model": "model-a",
            "usage": {
                "input": 10,
                "output": 2,
                "cacheRead": 3,
                "cacheWrite": 4,
                "cost": {"total": 0.01},
            },
        },
        {
            "role": "toolResult",
            "model": "not-an-assistant",
            "usage": {"input": 999, "cost": {"total": 99.0}},
        },
        {
            "role": "assistant",
            "model": "model-b",
            "usage": {"input": 20, "output": 5, "cacheRead": 6, "cacheWrite": 7},
        },
    ]
    if second_cost is not None:
        messages[2]["usage"]["cost"] = {"total": second_cost}
    partial = {
        "type": "message_update",
        "model": "model-a",
        "usage": {"input": 7},
        "message": messages[0],
    }
    events = [
        partial,
        partial,
        {"type": "message_end", "message": messages[0]},
        {"type": "agent_end", "messages": messages, **aggregate},
    ]
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"#!{sys.executable}\nimport json\n"
        f"for event in json.loads({json.dumps(events)!r}):\n"
        "    print(json.dumps(event), flush=True)\n",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)
    records: list[dict] = []

    async def on_usage(record: dict) -> None:
        records.append(record)

    async def emit(*args) -> None:
        pass

    success, _, _, _ = await run_pi_auto(
        "work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi), on_usage=on_usage
    )
    assert success is True
    assert [record["kind"] for record in records] == ["api_call", "api_call", "result"]
    calls, result = records[:2], records[-1]
    assert [call["model"] for call in calls] == ["model-a", "model-b"]
    assert sum(call["input_tokens"] for call in calls) == 30
    assert sum(call["output_tokens"] for call in calls) == 7
    assert sum(call["cache_read_input_tokens"] for call in calls) == 9
    assert sum(call["cache_creation_input_tokens"] for call in calls) == 11
    assert result["model"] is None
    assert result["stop_reason"] == "success"
    if "usage" in aggregate:
        assert result["input_tokens"] == 99
        assert result["output_tokens"] == 88
    else:
        assert result["input_tokens"] == 30
        assert result["output_tokens"] == 7
        assert result["cache_read_input_tokens"] == 9
        assert result["cache_creation_input_tokens"] == 11
    if expected_cost is None:
        assert result["cost_usd"] is None
    else:
        assert result["cost_usd"] == pytest.approx(expected_cost)


@pytest.mark.parametrize("aggregate_usage", [None, {"input": 100, "output": 20}])
async def test_run_pi_auto_agent_end_missing_message_usage(tmp_path, aggregate_usage):
    event = {
        "type": "agent_end",
        "messages": [
            {
                "role": "assistant",
                "model": "model-a",
                "usage": {"input": 10, "output": 2},
                "cost_usd": 0.01,
            },
            {"role": "assistant", "model": "model-b", "cost_usd": 0.02},
        ],
    }
    if aggregate_usage is not None:
        event["usage"] = aggregate_usage
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"#!{sys.executable}\nprint({json.dumps(event)!r}, flush=True)\n", encoding="utf-8"
    )
    fake_pi.chmod(0o755)
    records: list[dict] = []

    async def on_usage(record):
        records.append(record)

    async def emit(*args):
        pass

    success, _, _, _ = await run_pi_auto(
        "work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi), on_usage=on_usage
    )
    assert success is True  # Usage incompleteness does not make the actual task fail.
    result = records[-1]
    assert result["kind"] == "result"
    assert result["cost_usd"] == pytest.approx(0.03)
    if aggregate_usage is None:
        assert [record["kind"] for record in records] == ["api_call", "result"]
        assert result["stop_reason"] == "usage_incomplete"
        assert result["input_tokens"] == 10
    else:
        assert [record["kind"] for record in records] == ["result"]
        assert result["stop_reason"] == "success"
        assert result["input_tokens"] == 100
        assert result["output_tokens"] == 20


@pytest.mark.parametrize("usage", [None, {"input": 0, "output": 0}])
async def test_run_pi_auto_zero_cost_requires_explicit_usage(tmp_path, usage):
    event = {"type": "agent_end", "cost_usd": 0.0}
    if usage is not None:
        event["usage"] = usage
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"#!{sys.executable}\nprint({json.dumps(event)!r}, flush=True)\n", encoding="utf-8"
    )
    fake_pi.chmod(0o755)
    records: list[dict] = []

    async def on_usage(record):
        records.append(record)

    async def emit(*args):
        pass

    success, _, _, _ = await run_pi_auto(
        "work", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi), on_usage=on_usage
    )
    assert success is True
    assert len(records) == 1
    assert records[0]["kind"] == "result"
    assert records[0]["cost_usd"] == 0.0
    assert records[0]["stop_reason"] == ("usage_incomplete" if usage is None else "success")
    if usage is not None:
        assert records[0]["input_tokens"] == records[0]["output_tokens"] == 0


async def test_run_pi_auto_resume_fallback_marks_fresh_invocation(tmp_path):
    records: list[dict] = []
    sessions: list[str | None] = []

    async def on_usage(record):
        records.append(record)

    async def emit(*args):
        pass

    async def run_once(*args, **kwargs):
        sessions.append(kwargs["resume_session_id"])
        await kwargs["on_usage"]({"kind": "api_call", "input_tokens": len(sessions)})
        if len(sessions) == 1:
            return False, "error_during_execution", "resume failed", "old-session"
        await kwargs["on_usage"]({"kind": "result", "cost_usd": 0.2})
        return True, "success", "done", "new-session"

    with patch("pioneer_worker.pi_runner._run_pi_once", side_effect=run_once):
        result = await run_pi_auto(
            "work",
            str(tmp_path),
            emit=emit,
            on_usage=on_usage,
            resume_session_id="old-session",
        )
    assert result == (True, "success", "done", "new-session")
    assert sessions == ["old-session", None]
    # Worker already marks the initial call; only the internal fresh retry adds a marker.
    assert [record["kind"] for record in records] == ["api_call", "run_start", "api_call", "result"]
