"""TOML controls runtime settings; restart credentials do not cache configuration."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pioneer_worker.config import Config, load
from pioneer_worker.instance_lock import lock_worker_directories
from pioneer_worker.registration_state import save_registration
from pioneer_worker.worker import Worker


async def test_toml_edits_apply_when_reusing_registration(tmp_path, monkeypatch):
    for key in ("DNSID_API_KEY", "PIONEER_AUTH_TOKEN", "PIONEER_WORKER_ID", "PIONEER_DNSID_DOMAIN"):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / "pioneer-worker.toml"
    path.write_text('backend_url = "https://backend.example"\nguild_id = "guild"\n')
    original = load(str(path))
    original.worker_id = "w-saved"
    original.auth_token = "saved-token"
    save_registration(original, "Saved name")
    state_path = path.with_name("pioneer-worker.state.json")
    saved_state = state_path.read_text()
    path.write_text("""backend_url = "https://backend.example"
guild_id = "guild"
max_agents = 2
tools = ["pi"]
provider = "openrouter"
pull_interval = 42
[github]
repos = ["new/repo"]
org = "new-org"
[paths]
repos_dir = "repos"
work_dir = "work"
[pi]
model = "new-model"
[pi.env]
LOCAL_SETTING = "from-toml"
""")
    monkeypatch.chdir(tmp_path.parent)
    monkeypatch.setenv("PIONEER_MAX_AGENTS", "9")
    monkeypatch.setenv("PIONEER_REPOS", "stale/repo")
    monkeypatch.setenv("PIONEER_TOOLS", "claude")
    cfg = load(str(path))
    worker = Worker(cfg)
    monkeypatch.setattr(worker, "_http", AsyncMock(side_effect=AssertionError("No re-enrollment")))
    await worker._register()
    assert cfg.worker_id == "w-saved"
    assert len(worker.agents) == 2
    assert cfg.tools == ["pi"]
    assert cfg.provider == "openrouter"
    assert cfg.pi_model == "new-model"
    assert cfg.pull_interval == 42
    assert cfg.repos_dir == str(tmp_path / "repos")
    assert cfg.work_dir == str(tmp_path / "work")
    assert worker._env_for_tool("pi")["LOCAL_SETTING"] == "from-toml"
    worker._available_tools = ["pi"]
    worker._send = AsyncMock()
    await worker._send_worker_register()
    message = worker._send.call_args.args[0]
    assert message["repos"] == ["new/repo"]
    assert message["org"] == "new-org"
    assert message["tools"] == ["pi"]
    assert message["provider"] == "openrouter"
    assert state_path.read_text() == saved_state


def test_empty_toml_repository_settings_clear_environment_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("PIONEER_REPOS", "stale/repo")
    monkeypatch.setenv("PIONEER_ORG", "stale-org")
    path = tmp_path / "pioneer-worker.toml"
    path.write_text(
        'backend_url = "https://backend.example"\nguild_id = "guild"\n'
        '[github]\nrepos = []\norg = ""\n'
    )
    cfg = load(str(path))
    assert cfg.repos == []
    assert cfg.org is None
    path.write_text(
        'backend_url = "https://backend.example"\nguild_id = "guild"\n'
        '[github]\nrepos = ["toml/repo"]\norg = "toml-org"\n'
    )
    cfg = load(str(path), overrides={"repos": [], "org": ""})
    assert cfg.repos == []
    assert cfg.org is None


@pytest.mark.parametrize("absolute", [False, True])
def test_cli_storage_paths_keep_shell_relative_semantics(tmp_path, monkeypatch, absolute):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shell_dir = tmp_path / "shell"
    shell_dir.mkdir()
    monkeypatch.chdir(shell_dir)
    path = config_dir / "pioneer-worker.toml"
    path.write_text(
        'backend_url = "https://backend.example"\nguild_id = "guild"\n'
        '[paths]\nrepos_dir = "toml-repos"\nwork_dir = "toml-work"\n'
    )
    repos = str(tmp_path / "absolute-repos") if absolute else "cli-repos"
    work = str(tmp_path / "absolute-work") if absolute else "cli-work"
    cfg = load(str(path), overrides={"repos_dir": repos, "work_dir": work})
    assert cfg.repos_dir == str(tmp_path / "absolute-repos" if absolute else shell_dir / repos)
    assert cfg.work_dir == str(tmp_path / "absolute-work" if absolute else shell_dir / work)
    from_toml = load(str(path))
    assert from_toml.repos_dir == str(config_dir / "toml-repos")
    assert from_toml.work_dir == str(config_dir / "toml-work")


@pytest.fixture
def config(tmp_path):
    return Config(
        backend_url="https://backend.example",
        guild_id="guild",
        config_path=tmp_path / "config" / "pioneer-worker.toml",
        work_dir=str(tmp_path / "work"),
        repos_dir=str(tmp_path / "repos"),
    )


@pytest.mark.parametrize("shared", ["config", "work", "repos"])
def test_shared_directory_fails_and_releases_partial_locks(config, tmp_path, shared):
    second = replace(
        config,
        config_path=tmp_path / "other-config" / "worker.toml",
        work_dir=str(tmp_path / "other-work"),
        repos_dir=str(tmp_path / "other-repos"),
    )
    if shared == "config":
        second.config_path = config.config_path.with_name("different-name.toml")
    elif shared == "work":
        second.work_dir = config.work_dir
    else:
        second.repos_dir = config.repos_dir
    with lock_worker_directories(config):
        with pytest.raises(ValueError, match="Another worker is using"):
            with lock_worker_directories(second):
                pytest.fail("Shared directories must be rejected")
    with lock_worker_directories(second):
        pass


def test_independent_directories_can_run_concurrently(config, tmp_path):
    second = replace(
        config,
        config_path=tmp_path / "other-config" / "worker.toml",
        work_dir=str(tmp_path / "other-work"),
        repos_dir=str(tmp_path / "other-repos"),
    )
    with lock_worker_directories(config), lock_worker_directories(second):
        pass


def test_symlink_directory_cannot_bypass_lock(config, tmp_path):
    with lock_worker_directories(config):
        alias = tmp_path / "alias"
        alias.symlink_to(config.config_path.parent, target_is_directory=True)
        second = replace(config, config_path=alias / "another.toml")
        with pytest.raises(ValueError, match="Another worker is using"):
            with lock_worker_directories(second):
                pytest.fail("Alias must refer to the same lock")


async def test_run_holds_lock_until_cancelled_and_rejects_before_registration(config, monkeypatch):
    started = asyncio.Event()

    async def run():
        started.set()
        await asyncio.Event().wait()

    worker = Worker(config)
    monkeypatch.setattr(worker, "_run", run)
    task = asyncio.create_task(worker.run())
    await started.wait()
    try:
        duplicate = Worker(replace(config, worker_id="w-explicit", auth_token="explicit-token"))
        register = AsyncMock(side_effect=AssertionError("Must reject before registration"))
        monkeypatch.setattr(duplicate, "_register", register)
        with pytest.raises(ValueError, match="Another worker is using"):
            await duplicate.run()
        register.assert_not_called()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    with lock_worker_directories(config):
        pass
