"""The backend loads only its own .env files, never one from a parent folder."""

from __future__ import annotations

import os
from unittest import mock

from main import _load_env_files


def test_parent_dotenv_is_ignored(tmp_path):
    repo = tmp_path / "outer" / ".claude" / "worktrees" / "wt"
    backend = repo / "backend"
    backend.mkdir(parents=True)
    (tmp_path / "outer" / ".env").write_text("PS_TEST_PARENT_ENV=leaked\n")
    (repo / ".env").write_text("PS_TEST_REPO_ENV=repo\nPS_TEST_SHARED=repo\n")
    (backend / ".env").write_text("PS_TEST_BACKEND_ENV=backend\nPS_TEST_SHARED=backend\n")

    with mock.patch.dict(os.environ, clear=False):
        cwd = os.getcwd()
        os.chdir(backend)
        try:
            _load_env_files(backend)
        finally:
            os.chdir(cwd)

        assert "PS_TEST_PARENT_ENV" not in os.environ
        assert os.environ["PS_TEST_REPO_ENV"] == "repo"
        assert os.environ["PS_TEST_BACKEND_ENV"] == "backend"
        assert os.environ["PS_TEST_SHARED"] == "backend"
