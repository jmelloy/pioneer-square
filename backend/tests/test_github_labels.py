from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import pytest
from foreman.tools import _transition_to_working
from github_labels import finalize_issue_phase, is_ready_label


@pytest.mark.parametrize(
    ("label", "target"),
    [
        ("ps:ready", "ps:working"),
        ("devReady", "ps:working"),
        ("ps:needsPlan", "ps:planning"),
        ("PS:NEEDSREVIEW", "ps:reviewing"),
    ],
)
def test_claim_transitions_only_the_picked_up_phase(label, target):
    issue = {"labels": [{"name": label}, {"name": "ps:planComplete"}, {"name": "bug"}]}
    assert is_ready_label(label)
    with (
        patch("foreman.tools.ensure_ps_labels"),
        patch("foreman.tools._gh_api", return_value=issue),
        patch("foreman.tools._gh_api_post") as post,
    ):
        _transition_to_working("org/repo", 1, "token")
    assert post.call_count == 2
    assert post.call_args_list[0].args[0] == f"/repos/org/repo/issues/1/labels/{quote(label)}"
    assert post.call_args_list[0].kwargs == {"method": "DELETE"}
    assert post.call_args_list[1].args[2] == {"labels": [target]}


@pytest.mark.parametrize(
    ("phase", "active", "completed"),
    [
        ("execute", "ps:working", "ps:complete"),
        ("plan", "ps:planning", "ps:planComplete"),
        ("review", "PS:REVIEWING", "ps:reviewComplete"),
    ],
)
@pytest.mark.parametrize("outcome", ["done", "cancelled"])
async def test_finalize_phase_changes_only_matching_label(phase, active, completed, outcome):
    issue = {"labels": [{"name": active}, {"name": "bug"}, {"name": "ps:triageComplete"}]}
    with (
        patch(
            "foreman.tools._guild_github_token",
            new_callable=AsyncMock,
            return_value=("tok", "user"),
        ),
        patch("foreman.tools._gh_api", return_value=issue),
        patch("github_labels.ensure_ps_labels"),
        patch("foreman.tools._gh_api_post") as post,
    ):
        await finalize_issue_phase("guild", "org/repo", 1, phase, outcome)
    assert post.call_count == (2 if outcome == "done" else 1)
    if outcome == "done":
        assert post.call_args_list[0].args[2] == {"labels": [completed]}
    assert post.call_args.args[0] == f"/repos/org/repo/issues/1/labels/{quote(active)}"
    assert post.call_args.kwargs == {"method": "DELETE"}


@pytest.mark.parametrize(
    ("repo", "number", "phase", "outcome"),
    [
        ("org/repo", 1, "execute", "failed"),
        ("org/repo", 1, "execute", "error"),
        (None, 1, "execute", "done"),
        ("org/repo", None, "execute", "done"),
        ("org/repo", 1, "issue", "done"),
    ],
)
async def test_finalize_skips_unrelated_tasks(repo, number, phase, outcome):
    with patch("foreman.tools._guild_github_token", new_callable=AsyncMock) as creds:
        await finalize_issue_phase("guild", repo, number, phase, outcome)
    creds.assert_not_called()


async def test_finalize_preserves_other_phase_labels():
    with (
        patch(
            "foreman.tools._guild_github_token",
            new_callable=AsyncMock,
            return_value=("tok", "user"),
        ),
        patch("foreman.tools._gh_api", return_value={"labels": [{"name": "ps:reviewing"}]}),
        patch("foreman.tools._gh_api_post") as post,
    ):
        await finalize_issue_phase("guild", "org/repo", 1, "execute", "done")
    post.assert_not_called()


async def test_finalize_label_failure_keeps_in_progress_label(caplog):
    with (
        patch(
            "foreman.tools._guild_github_token",
            new_callable=AsyncMock,
            return_value=("tok", "user"),
        ),
        patch("foreman.tools._gh_api", return_value={"labels": [{"name": "ps:working"}]}),
        patch("github_labels.ensure_ps_labels"),
        patch("foreman.tools._gh_api_post", side_effect=RuntimeError("GitHub unavailable")) as post,
    ):
        await finalize_issue_phase("guild", "org/repo", 1, "execute", "done")
    assert post.call_count == 1
    assert "Issue phase completion failed" in caplog.text
