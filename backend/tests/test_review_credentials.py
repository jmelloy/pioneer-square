"""Internal PR reviews must use App credentials, not the triggering human's."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from foreman import tools
from routes import auth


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


@pytest.mark.parametrize("app_available", [True, False])
async def test_review_token_trace_never_logs_credentials(monkeypatch, caplog, app_available):
    caplog.set_level(logging.INFO, logger="routes.auth")
    guild = SimpleNamespace(id=1, github_app_installation_id="123", app_installation_ids=["123"])
    task = SimpleNamespace(guild_id=1, phase="review", pr_repo="owner/repo", issue_repo=None)
    db = SimpleNamespace(
        exec=AsyncMock(return_value=Mock(one_or_none=Mock(return_value=guild))),
        get=AsyncMock(return_value=task),
    )
    mint = Mock(return_value="secret-app-token")
    if not app_available:
        mint.side_effect = ValueError("secret-error-details")
    monkeypatch.setattr(auth, "get_app_review_token", mint)
    fallback = Mock()
    monkeypatch.setattr(auth, "get_app_installation_token", fallback)
    if app_available:
        result = await auth.get_github_token("guild", "t-review", "worker", db)
        assert result["access_token"] == "secret-app-token"
        assert "source=app-review" in caplog.text
    else:
        with pytest.raises(HTTPException) as exc:
            await auth.get_github_token("guild", "t-review", "worker", db)
        assert exc.value.status_code == 503
        assert "personal fallback refused" in caplog.text
    assert "task=t-review phase=review review=True" in caplog.text
    assert "secret-app-token" not in caplog.text
    assert "secret-error-details" not in caplog.text
    fallback.assert_not_called()
