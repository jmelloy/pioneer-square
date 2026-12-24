"""Worker-online gives the Foreman model counts, not a catalog to repeat in chat."""

import pytest
from foreman.triggers import format_worker_online_message


def test_worker_online_includes_only_model_counts():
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
    assert message == "[worker-online] worker_id=w-test repos= agent_count=1 tools=pi models=pi:2"


@pytest.mark.parametrize("models", [None, {}, {"pi": []}, {"pi": None}])
def test_worker_online_without_pi_models_still_works(models):
    message = format_worker_online_message("w-test", [], [], 1, None, models)
    assert message.startswith("[worker-online] worker_id=w-test")
    assert "Available Pi models:" not in message
