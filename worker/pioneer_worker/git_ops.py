"""Async git helpers used by the worker."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from uuid import uuid4

from .github_log import log_gh

logger = logging.getLogger(__name__)

# emit(line, detail=None, level=...) — accepts an optional ``level`` kwarg that
# types the line for the frontend. Lines emitted here are worker-owned status.
EmitFn = Callable[..., Awaitable[None]]
TokenProvider = Callable[[], Awaitable[str]]
_LEVEL = "worker"

# Matches a remote URL carrying inline credentials (https://<userinfo>@host/…).
_CREDENTIALED_URL_RE = re.compile(r"^(https?://)[^/@]+@")


def _mkdir_parent(path: str) -> bool:
    parent = os.path.dirname(path)
    if not parent:
        return True
    try:
        os.makedirs(parent, exist_ok=True)
    except OSError as exc:
        logger.error("Could not create parent directory for %s: %s", path, exc)
        return False
    return True


def _auth_env(token: str | None, env: dict[str, str] | None = None) -> dict[str, str] | None:
    """Per-invocation git config carrying *token*, or None when there is none.

    The token travels as an ``http.extraHeader`` supplied through git's
    ``GIT_CONFIG_*`` environment protocol, which is scoped to the single git
    process: it is never written to the repo's config (as a credentialed clone
    URL would be) and never appears in argv (as an authenticated push URL
    does). The header is scoped to github.com so it can't ride along on a
    redirect to another host.
    """
    if not token:
        return None
    inherited = os.environ if env is None else env
    count = int(inherited.get("GIT_CONFIG_COUNT", "0"))
    if count < 0:
        raise ValueError("GIT_CONFIG_COUNT must not be negative")
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    # Append auth without changing the inherited Git configuration or its precedence.
    return {
        "GIT_CONFIG_COUNT": str(count + 1),
        f"GIT_CONFIG_KEY_{count}": "http.https://github.com/.extraHeader",
        f"GIT_CONFIG_VALUE_{count}": f"Authorization: Basic {basic}",
    }


async def resolve_token(token: str | None | TokenProvider) -> str | None:
    """Resolve a deferred credential per operation; provider failures never fall back."""
    if callable(token):
        resolved = await token()
        if not isinstance(resolved, str) or not resolved:
            raise ValueError("credential provider returned an empty or invalid token")
        return resolved
    return token


async def _validate_destination(
    cwd: str | None,
    expected_repo: str,
    target: str = "origin",
    *,
    push: bool = False,
    env: dict[str, str] | None = None,
) -> None:
    """Check effective URLs locally before requesting or using a repository credential."""
    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", expected_repo
    ) or not expected_repo.split("/")[-1].strip("."):
        raise ValueError("invalid expected GitHub repository")
    if target == "origin":
        command = ["remote", "get-url", *(["--push"] if push else []), "--all", target]
    elif push:
        # A fresh probe remote applies pushInsteadOf without inheriting repository pushurls.
        probe = f"pioneer-destination-{uuid4().hex}"
        command = ["-c", f"remote.{probe}.url={target}", "remote", "-v"]
    else:
        command = ["ls-remote", "--get-url", target]
    rc, out, _ = await run_git(command, cwd=cwd, env=env)
    urls = out.splitlines()
    if target != "origin" and push:
        urls = [
            line.removeprefix(f"{probe}\t").removesuffix(" (push)")
            for line in urls
            if line.startswith(f"{probe}\t") and line.endswith(" (push)")
        ]
    canonical = f"https://github.com/{expected_repo}".lower()
    if rc != 0 or len(urls) != 1 or urls[0].lower() not in (canonical, f"{canonical}.git"):
        raise ValueError(f"Git destination does not match expected repository {expected_repo}")


async def run_git(
    args: list[str],
    cwd: str | None = None,
    token: str | None | TokenProvider = None,
    *,
    expected_repo: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run git; optionally bind the effective transport target to *expected_repo*."""
    environment = dict(os.environ if env is None else env)
    logger.debug("git %s (cwd=%s)", " ".join(args), cwd or os.getcwd())
    started = time.monotonic()
    if expected_repo is not None:
        destination = next(arg for arg in args[1:] if not arg.startswith("-"))
        await _validate_destination(
            cwd, expected_repo, destination, push=args[0] == "push", env=environment
        )
    deferred = callable(token)
    token = await resolve_token(token)
    # Refresh may await while another task changes the shared remote configuration.
    if expected_repo is not None and deferred:
        await _validate_destination(
            cwd, expected_repo, destination, push=args[0] == "push", env=environment
        )
    auth = _auth_env(token, environment)
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**environment, **(auth or {})},
    )
    stdout, stderr = await proc.communicate()
    rc = proc.returncode if proc.returncode is not None else -1
    elapsed = time.monotonic() - started
    if rc != 0:
        logger.warning(
            "git %s failed rc=%s in %.2fs (repo=%s): %s",
            " ".join(args),
            rc,
            elapsed,
            cwd or os.getcwd(),
            stderr.decode(errors="replace").strip()[:200],
        )
    else:
        logger.debug("git %s ok in %.2fs", " ".join(args), elapsed)
    return rc, stdout.decode(errors="replace"), stderr.decode(errors="replace")


async def scrub_remote_credentials(repo_path: str) -> bool:
    """Rewrite ``origin`` to a credential-free URL if it carries inline userinfo.

    Clones made before credentials moved to a per-invocation header persisted
    ``https://<token>@github.com/…`` in ``.git/config``. Those clones keep using
    that one token for every later fetch no matter who the fetch is for, so the
    URL is rewritten in place the first time we touch such a repo. Returns True
    when a rewrite happened.
    """
    # `config --get` returns the literal stored value; `remote get-url` would
    # apply any insteadOf rewrite, and writing that back would replace the
    # canonical URL with a rewritten one.
    rc, url, _ = await run_git(["config", "--get", "remote.origin.url"], cwd=repo_path)
    if rc != 0:
        return False
    url = url.strip()
    if not _CREDENTIALED_URL_RE.match(url):
        return False
    clean = _CREDENTIALED_URL_RE.sub(r"\1", url)
    rc, _, _ = await run_git(["remote", "set-url", "origin", clean], cwd=repo_path)
    if rc == 0:
        # Log the cleaned URL only — the original one contains the credential.
        logger.warning(
            "Removed embedded credentials from origin URL of %s (now %s)", repo_path, clean
        )
        return True
    return False


def repo_cache_path(repos_dir: str, repo_full: str) -> str:
    """Local clone path for *repo_full* under the shared repo cache.

    The canonical place this layout is computed — callers that need to find
    an already-cloned repo (rather than clone/fetch it, see ``ensure_repo``)
    should use this instead of re-deriving ``owner/name`` splitting.
    """
    owner, name = repo_full.split("/", 1)
    return os.path.join(repos_dir, owner, name)


async def ensure_repo(
    repos_dir: str,
    repo_full: str,
    token: str | None | TokenProvider = None,
    *,
    expected_repo: str | None = None,
) -> str | None:
    """Clone repo if absent, otherwise fast-forward to origin/HEAD. Returns local path.

    *token* authenticates this call only. It is deliberately NOT baked into the
    ``origin`` URL: a persisted credential is used by every later fetch on this
    shared clone regardless of which user the fetch is for, so the first caller's
    token would silently serve everyone else's tasks — and outlive its own
    validity.
    """
    destination = {"expected_repo": expected_repo} if expected_repo is not None else {}
    parts = repo_full.split("/", 1)
    if len(parts) != 2:
        logger.error("ensure_repo: malformed repo name %r", repo_full)
        return None
    local_path = repo_cache_path(repos_dir, repo_full)

    remote_url = f"https://github.com/{repo_full}.git"

    if not os.path.exists(os.path.join(local_path, ".git")):
        logger.info("Cloning %s into %s", repo_full, local_path)
        if not _mkdir_parent(local_path):
            return None
        rc, _, _ = await run_git(["clone", remote_url, local_path], token=token, **destination)
        if rc != 0:
            logger.error("Clone failed for %s (rc=%d)", repo_full, rc)
            return None
        logger.info("Clone done: %s", repo_full)
    else:
        await scrub_remote_credentials(local_path)
        logger.debug("Fetching latest for %s at %s", repo_full, local_path)
        await run_git(["fetch", "origin"], cwd=local_path, token=token, **destination)
        await run_git(["merge", "--ff-only", "origin/HEAD"], cwd=local_path)

    return local_path


async def create_worktree(
    repo_path: str,
    wt_path: str,
    branch: str,
    token: str | None | TokenProvider = None,
    *,
    expected_repo: str | None = None,
) -> bool:
    destination = {"expected_repo": expected_repo} if expected_repo is not None else {}
    logger.info("Creating worktree at %s on branch %s (from %s)", wt_path, branch, repo_path)
    if not _mkdir_parent(wt_path):
        return False
    await run_git(["fetch", "origin"], cwd=repo_path, token=token, **destination)
    rc, _, _ = await run_git(
        ["worktree", "add", "-b", branch, wt_path, "origin/HEAD"],
        cwd=repo_path,
    )
    if rc != 0:
        rc_ref, _, _ = await run_git(["rev-parse", "--verify", branch], cwd=repo_path)
        if rc_ref == 0:
            rc, _, _ = await run_git(
                ["worktree", "add", "--detach", wt_path, branch],
                cwd=repo_path,
            )
    if rc != 0:
        logger.error("Worktree add failed at %s (rc=%d)", wt_path, rc)
    return rc == 0


async def attach_worktree(
    repo_path: str,
    wt_path: str,
    branch: str,
    token: str | None | TokenProvider = None,
    *,
    expected_repo: str | None = None,
) -> bool:
    """Create a worktree that checks out an *existing* branch.

    Used when continuing a task on a branch the original worker already
    pushed: a different worker (or the same worker after a worktree-cleanup
    sweep) attaches a fresh worktree to ``origin/<branch>`` so it can keep
    iterating on the same PR.
    """
    destination = {"expected_repo": expected_repo} if expected_repo is not None else {}
    logger.info(
        "Attaching worktree at %s to existing branch %s (from %s)", wt_path, branch, repo_path
    )
    if not _mkdir_parent(wt_path):
        return False
    remote_ref = f"refs/remotes/origin/{branch}"
    fetched, _, _ = await run_git(
        ["fetch", "origin", f"+refs/heads/{branch}:{remote_ref}"],
        cwd=repo_path,
        token=token,
        **destination,
    )
    local_rc, local_head, _ = await run_git(
        ["rev-parse", "--verify", f"refs/heads/{branch}"], cwd=repo_path
    )
    target = local_head.strip() if local_rc == 0 else ""
    if fetched == 0:
        rc, remote_head, _ = await run_git(["rev-parse", "--verify", remote_ref], cwd=repo_path)
        if rc != 0:
            return False
        # Keep unpublished/divergent local commits; otherwise start at the fetched head.
        ancestor = 0
        if target:
            ancestor, _, _ = await run_git(
                ["merge-base", "--is-ancestor", target, remote_head.strip()], cwd=repo_path
            )
        if ancestor not in (0, 1):
            return False
        if ancestor == 0:
            target = remote_head.strip()
    if not target:
        return False
    # Publishing uses HEAD:<branch>; no need to claim a branch held by another task.
    rc, _, _ = await run_git(["worktree", "add", "--detach", wt_path, target], cwd=repo_path)
    if rc != 0:
        logger.error("Worktree attach failed at %s for branch %s (rc=%d)", wt_path, branch, rc)
    return rc == 0


async def set_git_identity(name: str, email: str) -> None:
    """Set the global git author/committer identity for this worker process.

    Used so Claude's commits are attributed to the GitHub App bot: with the
    bot's ``<id>+<slug>@users.noreply.github.com`` email, GitHub links commits
    to the App identity rather than whichever token authenticated the push.
    """
    await run_git(["config", "--global", "user.name", name])
    await run_git(["config", "--global", "user.email", email])


def gh_token_env(token: str | None) -> dict[str, str]:
    """Env overrides that make ``gh`` authenticate as *token* for one process.

    ``gh`` prefers GH_TOKEN over GITHUB_TOKEN, so both are set; this overrides
    whatever ambient token the worker process happens to carry.
    """
    return {"GH_TOKEN": token, "GITHUB_TOKEN": token} if token else {}


async def run_gh(
    args: list[str],
    cwd: str | None = None,
    token: str | None | TokenProvider = None,
    *,
    expected_repo: str | None = None,
) -> tuple[int, str, str]:
    """Run gh; optionally bind the checkout's origin to *expected_repo*."""
    environment = dict(os.environ)
    if expected_repo is not None:
        await _validate_destination(cwd, expected_repo, env=environment)
    deferred = callable(token)
    token = await resolve_token(token)
    if expected_repo is not None and deferred:
        await _validate_destination(cwd, expected_repo, env=environment)
    auth = gh_token_env(token)
    proc = await asyncio.create_subprocess_exec(
        "gh",
        *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**environment, **auth},
    )
    stdout, stderr = await proc.communicate()
    rc = proc.returncode if proc.returncode is not None else -1
    used = token or environment.get("GH_TOKEN") or environment.get("GITHUB_TOKEN")
    log_gh(args, cwd or os.getcwd(), used, rc, stderr.decode(errors="replace"))
    return rc, stdout.decode(errors="replace"), stderr.decode(errors="replace")


async def get_pr_head_branch(
    repo_full: str, pr_number: int | str, token: str | None | TokenProvider = None
) -> str | None:
    """Look up a PR's head branch name via the ``gh`` CLI. Returns None on failure."""
    rc, out, _ = await run_gh(
        [
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo_full,
            "--json",
            "headRefName",
            "-q",
            ".headRefName",
        ],
        token=token,
    )
    if rc != 0:
        return None
    branch = out.strip()
    return branch or None


async def checkout_pr_worktree(
    repo_path: str,
    wt_path: str,
    pr_number: int | str,
    repo_full: str,
    token: str | None | TokenProvider = None,
    *,
    expected_repo: str | None = None,
) -> bool:
    """Create a worktree checked out to an existing PR's branch via ``gh pr checkout``.

    Used for review-phase tasks: the worker must review the PR's actual branch
    rather than a freshly generated one. A detached worktree is created first
    (linked worktrees can't share a branch with the main checkout), then
    ``gh pr checkout --detach`` resolves the head (including cross-fork PRs)
    without claiming a branch already checked out by an implementation task.
    """
    destination = {"expected_repo": expected_repo} if expected_repo is not None else {}
    if expected_repo is not None and repo_full.lower() != expected_repo.lower():
        raise ValueError("PR repository does not match expected repository")
    logger.info("Checking out PR #%s (%s) into worktree %s", pr_number, repo_full, wt_path)
    if not _mkdir_parent(wt_path):
        return False
    await run_git(["fetch", "origin"], cwd=repo_path, token=token, **destination)
    rc, _, _ = await run_git(["worktree", "add", "--detach", wt_path, "origin/HEAD"], cwd=repo_path)
    if rc != 0:
        logger.error("Detached worktree add failed at %s (rc=%d)", wt_path, rc)
        return False
    rc, _, _ = await run_gh(
        ["pr", "checkout", str(pr_number), "--repo", repo_full, "--detach"],
        cwd=wt_path,
        token=token,
        **destination,
    )
    if rc != 0:
        logger.error("gh pr checkout failed for PR #%s (%s) in %s", pr_number, repo_full, wt_path)
        # Detached worktree add succeeded but the checkout didn't — remove the
        # orphaned worktree so it doesn't linger as a dangling checkout.
        await run_git(["worktree", "remove", "--force", wt_path], cwd=repo_path)
        return False
    return True


async def remove_worktree(repo_path: str, wt_path: str) -> None:
    logger.info("Removing worktree %s", wt_path)
    await run_git(["worktree", "remove", "--force", wt_path], cwd=repo_path)


async def prune_worktrees(repo_path: str) -> None:
    """Run ``git worktree prune`` to reclaim references for removed dirs."""
    await run_git(["worktree", "prune"], cwd=repo_path)


async def pull_repos(
    repos_dir: str,
    repos: list[str],
    token: str | None | TokenProvider,
    emit: EmitFn,
    *,
    expected_repo: str | None = None,
) -> None:
    """Refresh repos that are already cloned locally; skip repos not yet on disk.

    Repos are cloned lazily the first time a task needs them, so this function
    only fast-forwards existing clones rather than triggering upfront clones.
    """
    destination = {"expected_repo": expected_repo} if expected_repo is not None else {}
    logger.debug("pull_repos: refreshing %d repo(s)", len(repos))
    for repo_full in repos:
        parts = repo_full.split("/", 1)
        if len(parts) != 2:
            logger.warning("pull_repos: skipping malformed repo %r", repo_full)
            await emit(f"Skipping malformed repo entry: {repo_full!r}", level=_LEVEL)
            continue
        owner, name = parts
        local_path = os.path.join(repos_dir, owner, name)
        if not os.path.exists(os.path.join(local_path, ".git")):
            logger.debug("pull_repos: %s not cloned yet — will clone on demand", repo_full)
            continue
        await scrub_remote_credentials(local_path)
        rc, _, err = await run_git(["fetch", "origin"], cwd=local_path, token=token, **destination)
        await run_git(["merge", "--ff-only", "origin/HEAD"], cwd=local_path)
        if rc == 0:
            logger.debug("pull_repos: pulled %s", repo_full)
            await emit(f"Pulled {repo_full}", level=_LEVEL)
        else:
            logger.warning("pull_repos: fetch warn for %s: %s", repo_full, err.strip()[:120])
            await emit(f"Pull warn {repo_full}: {err.strip()[:60]}", level=_LEVEL)
