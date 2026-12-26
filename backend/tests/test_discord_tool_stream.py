"""Discord previews use Pi's full bash snapshots without posting each update."""

from unittest.mock import AsyncMock

import discord_notifier as notifier
import pytest


def bash_entry(kind, output="", *, call_id="call-1", error=False):
    detail = {"toolCallId": call_id, "name": "bash"}
    if kind == "start":
        detail.update(toolType="tool_use", input={"command": "pytest -v"})
    elif kind == "end":
        detail.update(toolType="tool_result", output=output, is_error=error)
    else:
        detail.update(
            toolType="pi_json",
            output=output,
            event={"type": "tool_execution_update", "toolName": "bash", "toolCallId": call_id},
        )
    return notifier._StreamEntry(f"[pi] bash {kind}", detail)


@pytest.fixture
def discord_requests(monkeypatch):
    monkeypatch.setattr(notifier, "_resolve_channel_for_guild", AsyncMock(return_value="channel"))
    monkeypatch.setattr(notifier, "_ensure_task_thread", AsyncMock(return_value="thread"))
    monkeypatch.setattr(
        notifier, "_lookup_foreman_thread_for_user", AsyncMock(return_value="conversation-thread")
    )
    request = AsyncMock(return_value={"id": "message"})
    monkeypatch.setattr(notifier, "_bot_request", request)
    return request


@pytest.mark.parametrize("conversation_id", [None, 42])
async def test_ui_requests_never_enter_discord_buffer(monkeypatch, conversation_id):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    monkeypatch.setenv("DISCORD_STREAM_TASKS", "1")
    monkeypatch.setattr(notifier, "_stream_buffers", {})
    await notifier.notify_task_stream(
        "guild",
        "task",
        "[pi-json] extension_ui_request",
        {"toolType": "pi_json", "event": {"type": "extension_ui_request", "method": "confirm"}},
        conversation_id=conversation_id,
    )
    assert not notifier._stream_buffers


@pytest.mark.parametrize("conversation_id", [None, 42])
async def test_bash_snapshots_edit_one_message(discord_requests, conversation_id):
    buf = notifier._StreamBuffer("guild", conversation_id=conversation_id)
    for entries in (
        [bash_entry("start"), bash_entry("update", "collecting")],
        [bash_entry("update", "collecting\ntest_one PASSED")],
        [bash_entry("end", "collecting\ntest_one PASSED\n1 passed")],
    ):
        buf.lines.extend(entries)
        await notifier._drain_and_post(buf, "task")

    calls = discord_requests.call_args_list
    assert [call.args[0] for call in calls] == ["post", "patch", "patch"]
    thread = "conversation-thread" if conversation_id else "thread"
    assert calls[1].args[1] == f"/channels/{thread}/messages/message"
    assert "pytest -v" in calls[0].args[2]["content"]
    final = calls[-1].args[2]
    assert "test_one PASSED\n1 passed" in final["content"]
    assert "✓" in final["content"]
    assert final["allowed_mentions"] == {"parse": []}
    assert final["flags"] == notifier._SILENT_FLAG
    assert ("Worker · `task`" in final["content"]) == bool(conversation_id)


@pytest.mark.parametrize("conversation_id", [None, 42])
async def test_bash_update_is_bounded_deduplicated_and_keeps_failure(
    discord_requests, conversation_id
):
    buf = notifier._StreamBuffer("guild", conversation_id=conversation_id)
    buf.lines = [bash_entry("start"), bash_entry("update", "old\n" + "x" * 5000 + "\nlatest")]
    await notifier._drain_and_post(buf, "task")
    content = discord_requests.call_args.args[2]["content"]
    assert len(content) <= notifier._MAX_MESSAGE_LENGTH
    assert "latest" in content
    buf.lines = [bash_entry("update", "old\n" + "x" * 5000 + "\nlatest")]
    await notifier._drain_and_post(buf, "task")
    assert discord_requests.await_count == 1
    buf.lines = [bash_entry("end", "FAILED: permission denied", error=True)]
    await notifier._drain_and_post(buf, "task")
    assert "✗" in discord_requests.call_args.args[2]["content"]
    assert "permission denied" in discord_requests.call_args.args[2]["content"]
    assert not buf.tool_messages


async def test_separate_tool_calls_do_not_overwrite_each_other(discord_requests):
    buf = notifier._StreamBuffer("guild")
    discord_requests.side_effect = [{"id": "one"}, {"id": "two"}, {"id": "one"}]
    buf.lines = [bash_entry("start", call_id="one"), bash_entry("start", call_id="two")]
    await notifier._drain_and_post(buf, "task")
    buf.lines = [bash_entry("end", "done", call_id="one")]
    await notifier._drain_and_post(buf, "task")
    assert [call.args[0] for call in discord_requests.call_args_list] == ["post", "post", "patch"]
    assert discord_requests.call_args.args[1] == "/channels/thread/messages/one"
    assert "two" in buf.tool_messages
    assert "one" not in buf.tool_messages


async def test_bash_preserves_surrounding_chat_order(discord_requests):
    buf = notifier._StreamBuffer("guild")
    buf.lines = [
        notifier._StreamEntry("before"),
        bash_entry("start"),
        bash_entry("end", "done"),
        notifier._StreamEntry("after"),
    ]
    await notifier._drain_and_post(buf, "task")
    contents = [call.args[2]["content"] for call in discord_requests.call_args_list]
    assert contents[0] == "before"
    assert "done" in contents[1]
    assert contents[2] == "after"
    assert len(contents) == 3


async def test_overlapping_flushes_do_not_create_duplicate_tool_messages(discord_requests):
    import asyncio

    entered, release = asyncio.Event(), asyncio.Event()

    async def request(method, path, payload):
        if method == "post":
            entered.set()
            await release.wait()
        return {"id": "message"}

    discord_requests.side_effect = request
    buf = notifier._StreamBuffer("guild", lines=[bash_entry("start")])
    first = asyncio.create_task(notifier._drain_and_post(buf, "task"))
    await entered.wait()
    buf.lines = [bash_entry("update", "new output")]
    second = asyncio.create_task(notifier._drain_and_post(buf, "task"))
    release.set()
    await asyncio.gather(first, second)
    assert [call.args[0] for call in discord_requests.call_args_list] == ["post", "patch"]


@pytest.mark.parametrize("output", ["````\ntext", "``````\ntext"])
async def test_bash_output_cannot_close_its_code_fence(discord_requests, output):
    buf = notifier._StreamBuffer("guild", lines=[bash_entry("end", output)])
    await notifier._drain_and_post(buf, "task")
    content = discord_requests.call_args.args[2]["content"]
    assert content.count("```") == 2
    assert "text" in content


async def test_malformed_pi_event_does_not_drop_neighboring_lines(discord_requests):
    buf = notifier._StreamBuffer(
        "guild",
        lines=[
            notifier._StreamEntry("before"),
            notifier._StreamEntry("unknown", {"toolType": "pi_json", "event": "unknown"}),
            notifier._StreamEntry("after"),
        ],
    )
    await notifier._drain_and_post(buf, "task")
    assert discord_requests.call_args.args[2]["content"] == "before\nunknown\nafter"


async def test_failed_edit_falls_back_to_post(discord_requests):
    buf = notifier._StreamBuffer("guild")
    buf.lines = [bash_entry("start")]
    await notifier._drain_and_post(buf, "task")
    discord_requests.side_effect = [None, {"id": "replacement"}]
    buf.lines = [bash_entry("update", "new output")]
    await notifier._drain_and_post(buf, "task")
    assert [call.args[0] for call in discord_requests.call_args_list] == ["post", "patch", "post"]
