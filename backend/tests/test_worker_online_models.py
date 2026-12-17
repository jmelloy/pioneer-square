"""Pi models must reach the Foreman so its welcome can name available models."""

import pytest
from foreman.triggers import format_worker_online_message


def test_worker_online_includes_readable_pi_models():
    message = format_worker_online_message(
        "w-test",
        [],
        ["pi"],
        1,
        None,
        {
            "pi": [
                {"provider": "amazon-bedrock", "id": "claude-sonnet"},
                {"provider": "openai-codex", "id": "gpt-5.5"},
            ]
        },
    )
    assert "models=pi:2" in message
    assert "Available Pi models:\n- amazon-bedrock/claude-sonnet\n- openai-codex/gpt-5.5" in message


@pytest.mark.parametrize("models", [None, {}, {"pi": []}, {"pi": None}])
def test_worker_online_without_pi_models_still_works(models):
    message = format_worker_online_message("w-test", [], [], 1, None, models)
    assert message.startswith("[worker-online] worker_id=w-test")
    assert "Available Pi models:" not in message
