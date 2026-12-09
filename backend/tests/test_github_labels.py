from unittest.mock import patch
from urllib.parse import quote

import pytest
from foreman.tools import _transition_to_working
from github_labels import is_ready_label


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
