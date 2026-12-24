import json
import os
import sys

import pytest
from pioneer_worker.pi_runner import parse_pi_event, run_pi_auto


@pytest.mark.parametrize("is_error", [True, False])
def test_tool_call_ids_and_completion_are_preserved(is_error):
    _, start, _ = parse_pi_event(
        {
            "type": "tool_execution_start",
            "toolCallId": "call-1",
            "toolName": "bash",
            "args": {"command": "echo hello"},
        },
        "",
    )
    _, end, _ = parse_pi_event(
        {
            "type": "tool_execution_end",
            "toolCallId": "call-1",
            "toolName": "bash",
            "isError": is_error,
            "result": {"content": []},
        },
        "",
    )
    assert start["toolCallId"] == end["toolCallId"] == "call-1"
    assert end["name"] == "bash"
    assert end["is_error"] is is_error
    assert end["output"] == "(no output)"


@pytest.mark.parametrize("is_error", [False, True])
async def test_widget_and_tool_result_payloads_survive_rpc_capture_unchanged(tmp_path, is_error):
    result = {
        "content": [
            {"type": "text", "text": "  Finished\n"},
            {"type": "image", "data": "aW1hZ2U=", "mimeType": "image/png"},
            {"type": "custom", "payload": {"items": [1, None, False]}},
        ],
        "details": {"kind": "tool.snapshot", "version": 1, "runs": [{"id": "run-1"}]},
        "structuredContent": {"status": "complete"},
    }
    events = [
        {
            "type": "extension_ui_request",
            "id": "widget-set",
            "method": "setWidget",
            "widgetKey": "subagent-async",
            "widgetLines": ["First", "  indented"],
            "widgetPlacement": "belowEditor",
            "futureField": {"preserve": True},
        },
        {
            "type": "extension_ui_request",
            "id": "widget-clear",
            "method": "setWidget",
            "widgetKey": "subagent-async",
        },
        {
            "type": "tool_execution_end",
            "toolName": "custom_tool",
            "toolCallId": "call-1",
            "isError": is_error,
            "result": result,
        },
    ]
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"#!{sys.executable}\nimport json\n"
        f"events = json.loads({json.dumps(events + [{'type': 'agent_end'}])!r})\n"
        "for event in events:\n    print(json.dumps(event), flush=True)\n"
    )
    fake_pi.chmod(0o755)
    captured = []

    async def emit(line, detail=None):
        if detail:
            captured.append(detail)

    success, _, _, _ = await run_pi_auto(
        "probe payloads", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )
    assert success
    assert captured == [
        *({"toolType": "pi_json", "event": event} for event in events[:-1]),
        {
            "toolType": "tool_result",
            "name": "custom_tool",
            "toolCallId": "call-1",
            "is_error": is_error,
            "output": "Finished",
            "result": result,
        },
    ]
