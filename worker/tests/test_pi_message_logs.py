import json
import os
import sys

from pioneer_worker.pi_runner import run_pi_auto


async def test_pi_stream_preserves_response_boundaries_and_markdown(tmp_path):
    answer = "**Yes—all three.**\n\n| Environment | Count |\n|---|---:|\n| Development | 6106 |\n\nZero backlog."
    events = []
    for text in [answer, "A separate response."]:
        events.append({"type": "message_start", "message": {"role": "assistant"}})
        for delta in text:
            events.append(
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": delta},
                }
            )
        events.append(
            {
                "type": "message_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
            }
        )
    events.append({"type": "agent_end"})
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        f"#!{sys.executable}\nimport json\n"
        f"events = json.loads({json.dumps(events)!r})\n"
        "for event in events:\n    print(json.dumps(event), flush=True)\n"
    )
    fake_pi.chmod(0o755)
    emitted = []

    async def emit(line, detail=None):
        emitted.append((line, detail))

    success, _, last_text, _ = await run_pi_auto(
        "check queues", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi)
    )
    assert success
    chunks = [
        detail for _, detail in emitted if detail and detail.get("toolType") == "assistant_message"
    ]
    assert chunks
    messages = {}
    for chunk in chunks:
        messages.setdefault(chunk["messageId"], []).append(chunk["text"])
    assert ["".join(parts) for parts in messages.values()] == [answer, "A separate response."]
    assert last_text == "A separate response."
    assert len(chunks) > 2


async def test_pi_final_only_message_has_response_metadata(tmp_path):
    fake_pi = tmp_path / "fake-pi"
    events = [
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "One\n\nTwo"}],
            },
        },
        {"type": "agent_end"},
    ]
    fake_pi.write_text(
        f"#!{sys.executable}\nimport json\n"
        f"events = json.loads({json.dumps(events)!r})\n"
        "for event in events:\n    print(json.dumps(event), flush=True)\n"
    )
    fake_pi.chmod(0o755)
    emitted = []

    async def emit(line, detail=None):
        emitted.append((line, detail))

    await run_pi_auto("check", str(tmp_path), emit=emit, pi_path=os.fspath(fake_pi))
    assert any(
        detail and detail.get("toolType") == "assistant_message" and detail["text"] == "One\n\nTwo"
        for _, detail in emitted
    )
