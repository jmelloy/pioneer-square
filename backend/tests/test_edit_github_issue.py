"""Foreman issue edits use the registered GitHub tool and preserve omitted fields."""

import json
import urllib.error
from unittest.mock import AsyncMock, patch

import pytest
from foreman.tool_context import ToolContext
from foreman.tools import _CTX_GITHUB, _TOOL_REGISTRY
from foreman.tools_schema import FOREMAN_TOOLS


@pytest.fixture
def ctx():
    return ToolContext(
        guild_id="g-edit-issue",
        user_id=None,
        db=AsyncMock(),
        guild_pk=1,
        events=None,
        github=None,
        clock=None,
        scheduler=None,
        conversation_id=123,
        github_token="tok",
    )


def test_edit_github_issue_registered():
    tool = _TOOL_REGISTRY["edit_github_issue"]
    assert tool.context == _CTX_GITHUB
    schema = next(t for t in FOREMAN_TOOLS if t["name"] == tool.name)["input_schema"]
    assert schema["required"] == ["repo", "issue_number"]
    assert set(schema["properties"]) == {
        "repo",
        "issue_number",
        "title",
        "body",
        "labels",
        "state",
        "state_reason",
    }
    assert schema["properties"]["state"]["enum"] == ["open", "closed"]
    assert schema["properties"]["state_reason"]["enum"] == ["completed", "not_planned", "reopened"]


@pytest.mark.parametrize(
    "updates",
    [
        {"title": "Updated title"},
        {"body": "", "labels": []},
        {
            "title": "Updated title",
            "body": "New **markdown**",
            "labels": ["bug"],
            "state": "closed",
            "state_reason": "completed",
        },
        {"state": "closed", "state_reason": "not_planned"},
        {"state": "open", "state_reason": "reopened"},
    ],
)
async def test_edit_github_issue_patches_only_supplied_fields(ctx, updates):
    issue = {
        "number": 42,
        "html_url": "https://github.com/org/repo/issues/42",
        "title": "Updated title",
    }
    with (
        patch("foreman.tools._gh_api_post", return_value=issue) as api,
        patch("foreman.tools.github_cache.upsert_issue", new_callable=AsyncMock) as cache,
    ):
        content, is_error = await _TOOL_REGISTRY["edit_github_issue"].handler(
            {"repo": "org/repo", "issue_number": 42, **updates}, ctx
        )
    api.assert_called_once_with("/repos/org/repo/issues/42", "tok", updates, method="PATCH")
    cache.assert_awaited_once_with(ctx.db, "org/repo", issue, conversation_id=123)
    assert not is_error
    assert json.loads(content) == {"number": 42, "url": issue["html_url"], "title": issue["title"]}


async def test_cache_failure_does_not_report_successful_edit_as_failed(ctx):
    issue = {"number": 42, "html_url": "https://github.com/org/repo/issues/42", "title": "New"}
    with (
        patch("foreman.tools._gh_api_post", return_value=issue),
        patch("foreman.tools.github_cache.upsert_issue", side_effect=RuntimeError("cache")),
    ):
        content, is_error = await _TOOL_REGISTRY["edit_github_issue"].handler(
            {"repo": "org/repo", "issue_number": 42, "title": "New"}, ctx
        )
    assert not is_error
    assert json.loads(content)["number"] == 42
    ctx.db.rollback.assert_awaited_once()


async def test_github_failure_does_not_update_cache(ctx):
    error = urllib.error.HTTPError("https://api.github.com", 403, "Forbidden", {}, None)
    with (
        patch("foreman.tools._gh_api_post", side_effect=error),
        patch("foreman.tools.github_cache.upsert_issue", new_callable=AsyncMock) as cache,
        pytest.raises(urllib.error.HTTPError),
    ):
        await _TOOL_REGISTRY["edit_github_issue"].handler(
            {"repo": "org/repo", "issue_number": 42, "title": "New"}, ctx
        )
    cache.assert_not_awaited()
