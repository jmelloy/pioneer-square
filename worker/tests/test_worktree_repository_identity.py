"""Repository identity and recovery safety across all task worktree layouts."""

import os
import time
from pathlib import Path

import pytest
from pioneer_worker import git_ops

from .test_task_worktree import _clone, _git, _init_origin, _push_new_branch, _tw

pytestmark = pytest.mark.asyncio


@pytest.fixture
def repos(tmp_path):
    result = []
    for owner in ("alpha", "beta"):
        origin = tmp_path / "origins" / owner
        _init_origin(origin)
        (origin / "owner.txt").write_text(owner)
        _git(["add", "."], cwd=str(origin))
        _git(["commit", "-m", "identify owner"], cwd=str(origin))
        _push_new_branch(origin, "feature/task", "feature.txt", owner)
        clone = tmp_path / "cache" / owner / "api"
        _clone(origin, clone)
        result.append((f"{owner}/api", str(clone)))
    return result


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("mode", ["fresh", "followup", "review_pr"])
async def test_same_named_repositories_are_independent(tmp_path, repos, monkeypatch, mode, reverse):
    if reverse:
        repos.reverse()
    if mode == "review_pr":
        # Replace only the GitHub CLI step; both checkouts still use real independent repos.
        async def checkout(repo, path, number, full, token):
            return await git_ops.attach_worktree(repo, path, "feature/task", token)

        monkeypatch.setattr(git_ops, "checkout_pr_worktree", checkout)
    tw = _tw(tmp_path)
    kwargs = dict(mode=mode, branch="feature/task", pr_repo=repos[0][0], pr_number=42)
    first = await tw.acquire("t-same", repos, **kwargs)
    assert first.failed == []
    assert [entry.repo_full for entry in first.entries] == [full for full, _ in repos]
    paths = [entry.wt_path for entry in first.entries]
    assert len(set(paths)) == 2
    assert first.primary == paths[0]
    for entry in first.entries:
        assert Path(entry.wt_path, "owner.txt").read_text() == entry.repo_full.split("/")[0]
        assert await tw._common_dir(entry.wt_path) == await tw._common_dir(entry.repo_path)
        Path(entry.wt_path, "local.txt").write_text(entry.repo_full)

    second = await tw.acquire("t-same", repos, **kwargs)
    assert second.failed == []
    assert [entry.wt_path for entry in second.entries] == paths
    fresh = _tw(tmp_path)
    assert await fresh.reclaim_startup(repos) == []
    assert len(fresh._registry["t-same"]) == 2
    assert {path for _, path, _ in fresh._registry["t-same"]} == set(paths)
    third = await fresh.acquire("t-same", repos, **kwargs)
    assert third.failed == []
    for entry in third.entries:
        assert Path(entry.wt_path, "local.txt").read_text() == entry.repo_full


@pytest.mark.parametrize("basename", ["api", "api-t-legacy"])
async def test_legacy_owner_is_reused_without_blocking_other_owner(tmp_path, repos, basename):
    tw = _tw(tmp_path)
    legacy = Path(tw.task_dir("t-legacy"), basename)
    legacy.parent.mkdir(parents=True)
    _git(["worktree", "add", "-b", "local", str(legacy)], cwd=repos[0][1])
    (legacy / "local.txt").write_text("unpublished")
    _git(["add", "."], cwd=str(legacy))
    _git(["commit", "-m", "unpublished"], cwd=str(legacy))
    (legacy / "dirty.txt").write_text("uncommitted")
    result = await tw.acquire("t-legacy", list(reversed(repos)), mode="fresh", branch="local")
    assert result.failed == []
    assert result.entries[1].wt_path == str(legacy)
    assert result.entries[0].wt_path == tw.wt_path("t-legacy", "beta/api")
    fresh = _tw(tmp_path)
    await fresh.reclaim_startup(repos)
    assert {(rp, path) for rp, path, _ in fresh._registry["t-legacy"]} == {
        (entry.repo_path, entry.wt_path) for entry in result.entries
    }
    assert (legacy / "local.txt").read_text() == "unpublished"
    assert (legacy / "dirty.txt").read_text() == "uncommitted"


@pytest.mark.parametrize("basename", ["api", "api-t-legacy"])
async def test_legacy_wrong_branch_is_not_hidden_by_a_new_checkout(tmp_path, repos, basename):
    tw = _tw(tmp_path)
    legacy = Path(tw.task_dir("t-legacy"), basename)
    legacy.parent.mkdir(parents=True)
    _git(["worktree", "add", "-b", "wrong", str(legacy)], cwd=repos[0][1])
    result = await tw.acquire("t-legacy", [repos[0]], mode="followup", branch="expected")
    assert result.failed == ["alpha/api"]
    assert result.entries == []
    assert legacy.exists()
    assert not Path(tw.wt_path("t-legacy", "alpha/api")).exists()


async def test_legacy_lookup_preserves_original_case(tmp_path, repos):
    tw = _tw(tmp_path)
    legacy = Path(tw.task_dir("t-case"), "Api-t-case")
    legacy.parent.mkdir(parents=True)
    _git(["worktree", "add", "-b", "expected", str(legacy)], cwd=repos[0][1])
    result = await tw.acquire(
        "t-case", [("Alpha/Api", repos[0][1])], mode="fresh", branch="expected"
    )
    assert result.failed == []
    assert result.primary == str(legacy)


@pytest.mark.parametrize("basename", ["api", "api-t-stale", "alpha@api-t-stale"])
async def test_startup_removes_verified_stale_layouts(tmp_path, repos, basename):
    tw = _tw(tmp_path, ttl_seconds=100)
    path = Path(tw.task_dir("t-stale"), basename)
    path.parent.mkdir(parents=True)
    _git(["worktree", "add", "--detach", str(path)], cwd=repos[0][1])
    os.utime(path.parent, (time.time() - 500, time.time() - 500))
    assert await tw.reclaim_startup(repos) == ["t-stale"]
    assert not path.parent.exists()


@pytest.mark.parametrize(
    "occupant",
    ["wrong-canonical", "directory", "file", "broken-git", "symlink", "duplicate", "git-error"],
)
async def test_unverifiable_candidates_fail_closed(tmp_path, repos, monkeypatch, occupant):
    tw = _tw(tmp_path, ttl_seconds=100)
    canonical = Path(tw.wt_path("t-unsafe", "alpha/api"))
    canonical.parent.mkdir(parents=True)
    if occupant == "wrong-canonical":
        _git(["worktree", "add", "--detach", str(canonical)], cwd=repos[1][1])
    elif occupant in {"duplicate", "git-error"}:
        _git(["worktree", "add", "--detach", str(canonical)], cwd=repos[0][1])
        if occupant == "duplicate":
            _git(["worktree", "add", "--detach", str(canonical.parent / "api")], cwd=repos[0][1])
        else:
            run_git = git_ops.run_git

            async def fail_inspection(args, **kwargs):
                if args[0] == "rev-parse" and kwargs.get("cwd") == str(canonical):
                    return 0, "", ""
                return await run_git(args, **kwargs)

            monkeypatch.setattr(git_ops, "run_git", fail_inspection)
    elif occupant == "symlink":
        canonical.symlink_to(repos[0][1], target_is_directory=True)
    elif occupant == "file":
        canonical.write_text("keep")
    else:
        canonical.mkdir()
        if occupant == "broken-git":
            (canonical / ".git").write_text("gitdir: /missing/metadata")
    result = await tw.acquire("t-unsafe", [repos[0]], mode="fresh", branch="feature/task")
    assert result.failed == ["alpha/api"]
    assert result.entries == []
    os.utime(canonical.parent, (time.time() - 500, time.time() - 500))
    assert await tw.reclaim_startup(repos) == []
    assert os.path.lexists(canonical)
    assert "t-unsafe" not in tw


@pytest.mark.parametrize("failure", ["unknown", "remove-error", "task-symlink"])
async def test_startup_preserves_unresolved_task_directories(tmp_path, repos, monkeypatch, failure):
    tw = _tw(tmp_path, ttl_seconds=100)
    result = await tw.acquire("t-keep", [repos[0]], mode="fresh", branch="feature/task")
    task = Path(tw.task_dir("t-keep"))
    artifact = task / "artifact.txt"
    artifact.write_text("keep")
    if failure == "unknown":
        _git(["worktree", "add", "--detach", str(task / "unconfigured")], cwd=repos[1][1])
    elif failure == "task-symlink":
        outside = tmp_path / "outside"
        task.rename(outside)
        task.symlink_to(outside, target_is_directory=True)
    else:
        run_git = git_ops.run_git

        async def fail_removal(args, **kwargs):
            if args[:2] == ["worktree", "remove"]:
                return 1, "", "locked"
            return await run_git(args, **kwargs)

        monkeypatch.setattr(git_ops, "run_git", fail_removal)
    os.utime(task, (time.time() - 500, time.time() - 500))
    fresh = _tw(tmp_path, ttl_seconds=100)
    assert await fresh.reclaim_startup(repos) == []
    assert artifact.read_text() == "keep"
    assert Path(result.primary).exists()


@pytest.mark.parametrize(
    "repo",
    [
        "../api",
        "owner/..",
        "owner/a/b",
        "/api",
        "owner/",
        "a_b/api",
        "owner/a@b",
        "owner/a\\b",
        "owner/a\n",
    ],
)
async def test_invalid_repository_paths_are_rejected(tmp_path, repo):
    with pytest.raises(ValueError):
        _tw(tmp_path).wt_path("t-valid", repo)


@pytest.mark.parametrize("task", ["..", "/tmp/task", "a/b", "a\\b", "", "a\n"])
async def test_invalid_task_paths_are_rejected(tmp_path, task):
    with pytest.raises(ValueError):
        await _tw(tmp_path).acquire(task, [], mode="fresh", branch="feature/task")


async def test_acquire_rejects_symlinked_task_directory(tmp_path, repos):
    tw = _tw(tmp_path)
    task = Path(tw.task_dir("t-link"))
    task.parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    task.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe worktree path"):
        await tw.acquire("t-link", repos, mode="fresh", branch="feature/task")
    assert list(outside.iterdir()) == []


async def test_path_encoding_is_pure_case_normalized_and_unambiguous(tmp_path):
    tw = _tw(tmp_path)
    legacy = Path(tw.task_dir("t-case"), "Api")
    before = tw.wt_path("t-case", "Some-Owner/Api")
    legacy.mkdir(parents=True)
    assert tw.wt_path("t-case", "Some-Owner/Api") == before
    assert before == tw.wt_path("t-case", "some-owner/api")
    assert Path(before).name == "some-owner@api-t-case"
    assert tw.wt_path("t-case", "a-b/c_d") != tw.wt_path("t-case", "a/b-c_d")
