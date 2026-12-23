"""Both redirect entry points must send enough context to resume an inactive task."""

from unittest.mock import AsyncMock, patch

import pytest
from events import agent_owners
from foreman.tools import exec_tools
from helpers import (
    _sync_session,
    insert_agent,
    insert_guild,
    insert_task,
    insert_worker,
    make_auth_token,
)
from models import Task
from sqlalchemy import update
from test_foreman import _fake_tool_use


@pytest.mark.parametrize("entrypoint", ["foreman", "api"])
async def test_redirect_preserves_task_metadata_on_the_wire(client, entrypoint, monkeypatch):
    test_client, db_url = client
    guild_id = f"g-redirect-metadata-{entrypoint}"
    task_id = f"t-redirect-{entrypoint}"
    worker_id = f"w-redirect-{entrypoint}"
    insert_guild(db_url, guild_id)
    insert_worker(db_url, guild_id, worker_id)
    insert_task(
        db_url,
        guild_id,
        task_id,
        worker_id=worker_id,
        state="awaiting-review",
        description="Add DELETE /org endpoint",
        branch="4031/add-delete-org-endpoint-t-pge7qu",
        tool="pi",
        model="test-model",
        provider="test-provider",
        issue_repo="Identity-Digital/dnsid",
        issue_number=4031,
        pr_repo="Identity-Digital/dnsid",
        pr_number=4032,
        session_id="existing-session",
    )
    with _sync_session(db_url) as session:
        session.execute(update(Task).where(Task.id == task_id).values(name="Add DELETE /org"))
        session.commit()

    if entrypoint == "api":
        insert_agent(db_url, guild_id, "a-redirect", worker_id=worker_id)
        monkeypatch.setitem(agent_owners, "a-redirect", AsyncMock())
    target = (
        "foreman.tools.broadcast_msg" if entrypoint == "foreman" else "task_actions.send_ws_message"
    )
    with patch(target, new_callable=AsyncMock) as broadcast:
        if entrypoint == "foreman":
            results = await exec_tools(
                guild_id,
                [
                    _fake_tool_use(
                        "redirect_task", {"task_id": task_id, "instructions": "Finish it"}
                    )
                ],
            )
            assert not results[0].get("is_error")
        else:
            response = test_client.post(
                f"/guilds/{guild_id}/tasks/{task_id}/redirect",
                json={"instructions": "Finish it"},
                headers={"Authorization": f"Bearer {make_auth_token(db_url)}"},
            )
            assert response.status_code == 200

    message = next(
        call.args[1] for call in broadcast.call_args_list if call.args[1].type == "task-redirect"
    )
    wire = message.model_dump(by_alias=True, exclude_none=True)
    assert (
        wire.items()
        >= {
            "taskId": task_id,
            "workerId": worker_id,
            "instructions": "Finish it",
            "name": "Add DELETE /org",
            "description": "Add DELETE /org endpoint",
            "branch": "4031/add-delete-org-endpoint-t-pge7qu",
            "tool": "pi",
            "model": "test-model",
            "provider": "test-provider",
            "issueRepo": "Identity-Digital/dnsid",
            "issueNumber": 4031,
            "prRepo": "Identity-Digital/dnsid",
            "prNumber": 4032,
            "sessionId": "existing-session",
            "phase": "execute",
        }.items()
    )
