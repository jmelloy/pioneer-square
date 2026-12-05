"""Internal PR reviews must use App credentials, not the triggering human's."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from foreman import tools


@pytest.mark.parametrize("app_available", [True, False])
async def test_internal_review_uses_only_app_token(monkeypatch, app_available):
    ctx = SimpleNamespace(
        guild_id="guild",
        guild_pk=1,
        github_token="human-token",
        github_username="jmelloy",
        db=SimpleNamespace(
            get=AsyncMock(return_value=SimpleNamespace(app_installation_ids=["123"]))
        ),
        github=SimpleNamespace(get=AsyncMock(return_value={"title": "PR"})),
    )
    mint = Mock(return_value="app-token")
    if not app_available:
        mint.side_effect = ValueError("App unavailable")
    monkeypatch.setattr(tools, "get_app_review_token", mint)
    monkeypatch.setattr(tools, "_gh_api_diff", Mock(return_value="diff"))
    monkeypatch.setattr(tools, "_supersede_prior_bot_reviews", AsyncMock(return_value=0))
    monkeypatch.setattr(
        "foreman.runner._load_foreman_config", AsyncMock(side_effect=ValueError("No LLM"))
    )
    post = Mock(return_value={"id": 1})
    monkeypatch.setattr(tools, "_gh_api_post", post)
    inp = {"pr_url": "https://github.com/owner/repo/pull/42"}
    if app_available:
        _, is_error = await tools._handle_review_pr_internal(inp, ctx)
        assert not is_error
        assert post.call_args.args[1] == "app-token"
        ctx.github.get.assert_awaited_once_with("/repos/owner/repo/pulls/42", token="app-token")
    else:
        with pytest.raises(ValueError, match="App unavailable"):
            await tools._handle_review_pr_internal(inp, ctx)
        post.assert_not_called()
    mint.assert_called_once_with("owner/repo", ["123"])
