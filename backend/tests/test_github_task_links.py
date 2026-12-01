"""GitHub backlinks and direct entity binding regression coverage."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from foreman import tools
from github_task_links import sync_task_links
from helpers import _sync_session, insert_conversation, insert_guild
from models import ConversationTask, GithubEvent, Message, Task
from sqlalchemy import select
from test_github_webhooks import _pr_payload, _set_webhook_secret, _signed_headers


@pytest.mark.parametrize(
    "body", [None, "User text", "User text\n<!-- FOREMAN_TASK_ID: t-links -->"]
)
async def test_backlinks_are_idempotent_and_preserve_body(body):
    task = Task(
        id="t-links",
        guild_id=1,
        issue_repo="o/r",
        issue_number=1,
        pr_url="https://github.com/o/r/pull/2",
    )
    with (
        patch.object(tools, "_guild_github_token", AsyncMock(return_value=("token", "bot"))),
        patch.object(tools, "_gh_api", return_value={"body": body}),
        patch.object(tools, "_gh_api_post") as write,
    ):
        await sync_task_links(task, "guild")
        marker = "<!-- FOREMAN_TASK_ID: t-links -->"
        if body and marker in body:
            write.assert_not_called()
        else:
            assert write.call_count == 2
            assert {call.args[0] for call in write.call_args_list} == {
                "/repos/o/r/issues/1",
                "/repos/o/r/issues/2",
            }
            assert write.call_args.args[2]["body"] == (body + "\n\n" if body else "") + marker
            assert write.call_args.kwargs == {"method": "PATCH"}


async def test_backlink_cleanup_only_removes_own_marker():
    task = Task(id="t-links", guild_id=1, pr_repo="o/r", pr_number=1)
    other = "<!-- FOREMAN_TASK_ID: t-other -->"
    with (
        patch.object(tools, "_guild_github_token", AsyncMock(return_value=("token", "bot"))),
        patch.object(
            tools,
            "_gh_api",
            return_value={"body": f"User text\n{other}\n<!-- FOREMAN_TASK_ID: t-links -->"},
        ),
        patch.object(tools, "_gh_api_post") as write,
    ):
        await sync_task_links(task, "guild", remove=True)
        assert write.call_args.args[2]["body"] == f"User text\n{other}\n"


async def test_backlink_failure_does_not_abort_other_targets():
    task = Task(
        id="t-links", guild_id=1, issue_repo="o/r", issue_number=1, pr_repo="o/r", pr_number=2
    )
    with (
        patch.object(tools, "_guild_github_token", AsyncMock(return_value=("token", "bot"))),
        patch.object(tools, "_gh_api", side_effect=[RuntimeError("unavailable"), {"body": ""}]),
        patch.object(tools, "_gh_api_post") as write,
    ):
        await sync_task_links(task, "guild")
        assert write.call_count == 1
        assert write.call_args.args[0] == "/repos/o/r/issues/2"


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("kind", ["pr", "issue"])
def test_webhook_uses_and_creates_direct_entity_binding(client, existing, kind):
    test_client, db_url = client
    slug = f"g-direct-binding-{kind}-{existing}"
    insert_guild(db_url, slug)
    conversation_id = insert_conversation(db_url, slug)
    _set_webhook_secret(db_url, slug, "secret")
    with _sync_session(db_url) as db:
        if existing:
            db.add(
                ConversationTask(
                    conversation_id=conversation_id,
                    repo="o/direct",
                    **{"pr_number" if kind == "pr" else "issue_number": 42},
                )
            )
        elif kind == "pr":
            # Cache ownership is an existing routing fallback; persist it as a binding.
            from models import GithubPullRequest

            db.add(
                GithubPullRequest(
                    repo="o/direct",
                    number=43,
                    title="PR",
                    state="open",
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                    conversation_id=conversation_id,
                )
            )
        db.commit()
    number = 42 if existing else 43
    if kind == "issue" and not existing:
        from models import GithubIssue

        with _sync_session(db_url) as db:
            db.add(
                GithubIssue(
                    repo="o/direct",
                    number=43,
                    title="Issue",
                    state="open",
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                    conversation_id=conversation_id,
                )
            )
            db.commit()
    payload = _pr_payload(action="edited", repo="o/direct", number=number)
    event_type = "pull_request"
    if kind == "issue":
        payload["issue"] = payload.pop("pull_request")
        event_type = "issues"
    body = json.dumps(payload).encode()
    response = test_client.post(
        f"/webhooks/github/{slug}",
        content=body,
        headers=_signed_headers("secret", body, event=event_type, delivery=slug),
    )
    assert response.status_code == 202
    with _sync_session(db_url) as db:
        event = db.execute(select(GithubEvent).where(GithubEvent.delivery_id == slug)).scalar_one()
        assert event.conversation_id == conversation_id
        binding = db.execute(
            select(ConversationTask).where(
                ConversationTask.conversation_id == conversation_id,
                (ConversationTask.pr_number if kind == "pr" else ConversationTask.issue_number)
                == number,
                ConversationTask.repo == "o/direct",
            )
        ).scalar_one()
        assert binding.task_id is None
        messages = (
            db.execute(select(Message).where(Message.conversation_id == conversation_id))
            .scalars()
            .all()
        )
        if kind == "pr":
            assert messages


async def test_task_create_and_finalize_update_both_github_bodies(client):
    import database
    from auth_deps import get_guild_pk
    from task_lifecycle import finalize_task

    _, db_url = client
    slug = "g-bidirectional"
    insert_guild(db_url, slug)
    conversation_id = insert_conversation(db_url, slug)
    bodies = {
        "/repos/o/both/issues/1": "Issue description",
        "/repos/o/both/issues/2": "PR description",
    }
    originals = bodies.copy()

    def write(path, token, payload, method="POST"):
        assert method == "PATCH"
        bodies[path] = payload["body"]

    with (
        patch.object(tools, "_guild_github_token", AsyncMock(return_value=("token", "bot"))),
        patch.object(tools, "_gh_api", side_effect=lambda path, token: {"body": bodies[path]}),
        patch.object(tools, "_gh_api_post", side_effect=write),
        patch.object(tools, "broadcast", AsyncMock()),
    ):
        result = await tools.exec_tools(
            slug,
            [
                SimpleNamespace(
                    id="create",
                    name="create_task",
                    input={
                        "name": "Linked",
                        "description": "Work",
                        "issue_repo": "o/both",
                        "issue_number": 1,
                        "pr_url": "https://github.com/o/both/pull/2",
                    },
                )
            ],
            conversation_id=conversation_id,
        )
        assert not result[0].get("is_error"), result
        async with database.AsyncSessionLocal() as db:
            guild_pk = await get_guild_pk(db, slug)
            task = (await db.exec(select(Task).where(Task.guild_id == guild_pk))).scalar_one()
            marker = f"<!-- FOREMAN_TASK_ID: {task.id} -->"
            assert all(marker in body for body in bodies.values())
            assert task.pr_repo == "o/both" and task.pr_number == 2
            bindings = (
                (
                    await db.exec(
                        select(ConversationTask).where(
                            ConversationTask.conversation_id == conversation_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(bindings) == 3
            with patch("task_lifecycle.broadcast_msg", AsyncMock()):
                outcome = await finalize_task(db, guild_pk=guild_pk, guild_id=slug, task_id=task.id)
            assert outcome.finalized
            assert all(marker not in body for body in bodies.values())
            assert all(bodies[path].startswith(original) for path, original in originals.items())
