"""Publish one working-tree checkpoint as a verified GitHub App commit."""

from __future__ import annotations

import argparse
import asyncio
import base64
import fcntl
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import quote

import httpx

from . import git_ops
from .github_log import EVENT_HOOKS, describe_token

logger = logging.getLogger(__name__)

# GitHub's committer for commits it signs on behalf of API callers.
WEB_FLOW = "web-flow"
_PENDING_CHECKPOINT = "pioneer-publish-pending.json"


class PublishError(Exception):
    """Publication failed; local work must be preserved."""


def _pair(name: str | None, email: str | None) -> tuple[str, str] | None:
    return (name, email) if name and email else None


def commit_env(context: PublishContext) -> dict[str, str]:
    """GIT_AUTHOR_*/GIT_COMMITTER_* for the author (user) + committer (bot) pair."""
    env: dict[str, str] = {}
    for prefix, pair in (("AUTHOR", context.author), ("COMMITTER", context.committer)):
        if pair:
            env[f"GIT_{prefix}_NAME"], env[f"GIT_{prefix}_EMAIL"] = pair
    return env


class SigningUnavailable(PublishError):
    """App signing is unavailable or unverified; unsigned publication is allowed."""


@dataclass(frozen=True)
class PublishContext:
    backend_url: str
    guild_id: str
    task_id: str
    auth_token: str = field(repr=False)
    branch: str
    # Commit identity: ``author`` is the human who triggered the task and
    # ``committer`` is the GitHub App bot, each a (name, email) pair or None.
    author: tuple[str, str] | None = None
    committer: tuple[str, str] | None = None

    @classmethod
    def from_env(cls) -> PublishContext:
        keys = (
            "PIONEER_BACKEND_URL",
            "PIONEER_GUILD_ID",
            "PIONEER_TASK_ID",
            "PIONEER_AUTH_TOKEN",
            "PIONEER_PUBLISH_BRANCH",
        )
        if any(not os.environ.get(key) for key in keys):
            raise PublishError(
                "Missing PIONEER_ task credentials; run inside an assigned worker task"
            )
        values = [os.environ[key] for key in keys]
        values[0] = values[0].replace("wss://", "https://").replace("ws://", "http://")
        return cls(
            *values,
            author=_pair(
                os.environ.get("PIONEER_AUTHOR_NAME"), os.environ.get("PIONEER_AUTHOR_EMAIL")
            ),
            committer=_pair(
                os.environ.get("PIONEER_COMMITTER_NAME"), os.environ.get("PIONEER_COMMITTER_EMAIL")
            ),
        )

    def environment(self) -> dict[str, str]:
        env = self._base_environment()
        for prefix, pair in (("AUTHOR", self.author), ("COMMITTER", self.committer)):
            if pair:
                env[f"PIONEER_{prefix}_NAME"], env[f"PIONEER_{prefix}_EMAIL"] = pair
        return env

    def _base_environment(self) -> dict[str, str]:
        return dict(
            zip(
                (
                    "PIONEER_BACKEND_URL",
                    "PIONEER_GUILD_ID",
                    "PIONEER_TASK_ID",
                    "PIONEER_AUTH_TOKEN",
                    "PIONEER_PUBLISH_BRANCH",
                ),
                (self.backend_url, self.guild_id, self.task_id, self.auth_token, self.branch),
                strict=True,
            )
        )


async def _git(
    args: list[str],
    *,
    cwd: Path,
    token: str | None | git_ops.TokenProvider = None,
    extra_env: dict[str, str] | None = None,
    expected_repo: str | None = None,
) -> bytes:
    if expected_repo is not None:
        try:
            rc, out, _ = await git_ops.run_git(
                args, cwd=str(cwd), token=token, expected_repo=expected_repo
            )
        except ValueError as exc:
            raise PublishError(str(exc)) from exc
        if rc:
            raise PublishError(f"Git {args[0]} failed; inspect the worktree before retrying")
        return out.encode()
    token = await git_ops.resolve_token(token)
    auth = {**(git_ops._auth_env(token) or {}), **(extra_env or {})}
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=cwd,
        env={**os.environ, **auth} if auth else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _err = await proc.communicate()
    if proc.returncode:
        raise PublishError(f"Git {args[0]} failed; inspect the worktree before retrying")
    return out


async def _repository(cwd: Path, expected_repo: str | None = None) -> str:
    url = (await _git(["config", "--get", "remote.origin.url"], cwd=cwd)).decode().strip()
    match = re.fullmatch(
        r"(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", url
    )
    if not match:
        raise PublishError("Publication requires a credential-free github.com origin")
    repo = match[1].removesuffix(".git")
    if expected_repo is not None and repo.casefold() != expected_repo.casefold():
        raise PublishError("Publication origin does not match the acquired repository")
    return repo


async def _json(client: httpx.AsyncClient, method: str, path: str, **kwargs) -> dict:
    return _response_json(await client.request(method, path, **kwargs), f"{method} {path}")


def _response_json(response: httpx.Response, operation: str = "Publication request") -> dict:
    if response.is_error or response.is_redirect:
        detail = response.reason_phrase
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            message = body.get("detail") or body.get("message")
            if isinstance(message, str):
                detail = " ".join(message.split())[:300]
        raise PublishError(f"{operation} failed (HTTP {response.status_code}): {detail}")
    try:
        body = response.json()
    except ValueError as exc:
        raise PublishError("Publication service returned invalid JSON") from exc
    if not isinstance(body, dict):
        raise PublishError("Publication service returned an invalid response")
    return body


async def _credentials(client: httpx.AsyncClient, context: PublishContext, repo: str) -> dict:
    try:
        response = await client.get(
            context.backend_url.rstrip("/") + "/auth/github/publish-token",
            headers={"Authorization": f"Bearer {context.auth_token}"},
            params={"guild_id": context.guild_id, "repo": repo},
        )
    except httpx.HTTPError as exc:
        raise SigningUnavailable("Cannot reach App publication service") from exc
    try:
        credentials = _response_json(response, "App credential request")
    except PublishError as exc:
        if response.status_code == 503:
            raise SigningUnavailable(str(exc)) from exc
        raise
    if not credentials.get("access_token") or not str(credentials.get("username", "")).endswith(
        "[bot]"
    ):
        raise PublishError("Publication service did not return GitHub App credentials")
    return credentials


async def check_access(worktree: str | Path, context: PublishContext) -> None:
    """Check App credentials, distinguishing optional signing from authorization errors."""
    async with httpx.AsyncClient(timeout=60) as client:
        await _credentials(client, context, await _repository(Path(worktree)))


async def publish_checkpoint(
    worktree: str | Path,
    context: PublishContext,
    message: str,
    *,
    fallback_token: str | None | git_ops.TokenProvider = None,
    expected_repo: str | None = None,
) -> str:
    """Stage all files; publish one snapshot, preserving later edits and reflog history.

    Existing unpublished local commits are combined into this checkpoint. Neither
    the worktree nor index is reset: moving HEAD alone completes the local commit.
    """
    cwd = Path(worktree)
    cwd = Path((await _git(["rev-parse", "--show-toplevel"], cwd=cwd)).decode().strip())
    # Publish to whatever branch is checked out; detached HEAD uses the task branch.
    current = (await _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)).decode().strip()
    if current != "HEAD":
        context = replace(context, branch=current)
    git_dir = Path((await _git(["rev-parse", "--absolute-git-dir"], cwd=cwd)).decode().strip())
    with (git_dir / "pioneer-publish.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise PublishError("Another publication is running in this worktree") from exc
        try:
            return await _publish(cwd, context, message, expected_repo=expected_repo)
        except SigningUnavailable as exc:
            if (git_dir / _PENDING_CHECKPOINT).exists():
                raise PublishError(
                    "Unresolved App checkpoint; publication interrupted. Restore App access and retry."
                ) from exc
            logger.warning("%s; publishing an unsigned Git checkpoint", exc)
            return await _publish_unsigned(
                cwd, context, message, fallback_token, expected_repo=expected_repo
            )
        except httpx.HTTPError as exc:
            raise PublishError(
                "Publication request interrupted; rerun pioneer publish to recover. Local work is preserved."
            ) from exc


async def _publish_unsigned(
    cwd: Path,
    context: PublishContext,
    message: str,
    token: str | None | git_ops.TokenProvider,
    *,
    expected_repo: str | None = None,
) -> str:
    """Use existing Git transport credentials when optional App signing is unavailable."""
    branch = (await _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)).decode().strip()
    if branch not in ("HEAD", context.branch):
        raise PublishError("Worktree changed branches during publication; local work is preserved")
    default_ref = (
        (await _git(["symbolic-ref", "refs/remotes/origin/HEAD"], cwd=cwd)).decode().strip()
    )
    if default_ref == f"refs/remotes/origin/{context.branch}":
        raise PublishError("pioneer publish cannot target the repository's default branch")
    git_dir = Path((await _git(["rev-parse", "--absolute-git-dir"], cwd=cwd)).decode().strip())
    if await _git(["status", "--porcelain"], cwd=cwd) or (git_dir / "MERGE_HEAD").exists():
        await _git(["add", "-A"], cwd=cwd)
        name = (
            (await _git(["config", "--get", "--default", "Pioneer Square", "user.name"], cwd=cwd))
            .decode()
            .strip()
        )
        email = (
            (
                await _git(
                    ["config", "--get", "--default", "pioneer-square@localhost", "user.email"],
                    cwd=cwd,
                )
            )
            .decode()
            .strip()
        )
        await _git(
            [
                "-c",
                "commit.gpgsign=false",
                "-c",
                f"user.name={name}",
                "-c",
                f"user.email={email}",
                "commit",
                "-m",
                message,
            ],
            cwd=cwd,
            extra_env=commit_env(context),
        )
    try:
        base = (
            (
                await _git(
                    ["rev-parse", "--verify", f"refs/remotes/origin/{context.branch}"], cwd=cwd
                )
            )
            .decode()
            .strip()
        )
    except PublishError:
        base = "origin/HEAD"
    ahead = (await _git(["rev-list", "--count", f"{base}..HEAD"], cwd=cwd)).decode().strip()
    if ahead == "0":
        return "nothing"
    repo = await _repository(cwd, expected_repo)
    await _git(
        ["push", f"https://github.com/{repo}.git", f"HEAD:refs/heads/{context.branch}"],
        cwd=cwd,
        token=token,
        expected_repo=repo,
    )
    await _git(["update-ref", f"refs/remotes/origin/{context.branch}", "HEAD"], cwd=cwd)
    return "pushed"


async def _publish(
    cwd: Path, context: PublishContext, message: str, *, expected_repo: str | None = None
) -> str:
    if not message.strip():
        raise PublishError("A checkpoint message is required")
    await _git(["check-ref-format", "--branch", context.branch], cwd=cwd)
    branch = (await _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)).decode().strip()
    if branch not in ("HEAD", context.branch):
        raise PublishError("Worktree changed branches during publication; local work is preserved")
    source = (await _git(["rev-parse", "HEAD"], cwd=cwd)).decode().strip()
    git_dir = Path((await _git(["rev-parse", "--absolute-git-dir"], cwd=cwd)).decode().strip())
    merge_head = git_dir / "MERGE_HEAD"
    merge_state = merge_head.read_bytes() if merge_head.exists() else b""
    repo = await _repository(cwd, expected_repo)
    pending = git_dir / _PENDING_CHECKPOINT
    scope = {
        "repo": repo.casefold(),
        "branch": context.branch,
        "backend_url": context.backend_url.rstrip("/"),
        "guild_id": context.guild_id,
        "task_id": context.task_id,
    }
    app_username = None
    if pending.exists():
        try:
            recovery = json.loads(pending.read_text())
        except ValueError as exc:
            raise PublishError(
                "Invalid unresolved App checkpoint state; local work is preserved"
            ) from exc
        if not isinstance(recovery, dict) or any(recovery.get(k) != v for k, v in scope.items()):
            raise PublishError("Unresolved App checkpoint belongs to another publication context")
        app_username = recovery.get("username")
        if not isinstance(app_username, str) or not app_username.endswith("[bot]"):
            raise PublishError(
                "Invalid unresolved App checkpoint identity; local work is preserved"
            )
    async with httpx.AsyncClient(timeout=60, event_hooks=EVENT_HOOKS) as client:

        async def app_token():
            nonlocal app_username
            try:
                credentials = await _credentials(client, context, repo)
            except SigningUnavailable as exc:
                if app_username is None:
                    raise
                raise PublishError(
                    "App credential refresh interrupted; rerun pioneer publish to recover. Local work is preserved."
                ) from exc
            if app_username is not None and credentials["username"] != app_username:
                raise PublishError("Publication credentials changed GitHub App identity")
            app_username = credentials["username"]
            token = credentials["access_token"]
            logger.info(
                "Publishing %s@%s as %s (token %s): author=%s committer=%s (expires %s)",
                repo,
                context.branch,
                app_username,
                describe_token(token),
                context.author,
                context.committer,
                credentials.get("expires_at"),
            )
            return token

        async def api_headers():
            return {
                "Authorization": f"Bearer {await app_token()}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }

        async def api(method, path, **kwargs):
            return await _json(
                client,
                method,
                "https://api.github.com" + path,
                headers=await api_headers(),
                **kwargs,
            )

        metadata = await api("GET", f"/repos/{repo}")
        if context.branch == metadata.get("default_branch"):
            raise PublishError("pioneer publish cannot target the repository's default branch")
        ref_path = f"/repos/{repo}/git/ref/heads/{quote(context.branch, safe='/')}"
        ref = await client.get("https://api.github.com" + ref_path, headers=await api_headers())
        if ref.status_code not in (200, 404):
            raise PublishError(f"Cannot read branch {context.branch} (HTTP {ref.status_code})")
        remote = ref.json()["object"]["sha"] if ref.status_code == 200 else None
        if remote:
            await _git(
                ["fetch", "--no-tags", f"https://github.com/{repo}.git", remote],
                cwd=cwd,
                token=app_token,
                expected_repo=repo,
            )
            parent = remote
        else:
            parent = (await _git(["merge-base", source, "origin/HEAD"], cwd=cwd)).decode().strip()
        # Like git add -A && git commit, this intentionally includes staged and unstaged work.
        await _git(["add", "-A"], cwd=cwd)
        tree = (await _git(["write-tree"], cwd=cwd)).decode().strip()
        parent_tree = (await _git(["rev-parse", parent + "^{tree}"], cwd=cwd)).decode().strip()
        # Squash task checkpoints, but retain the ancestry brought in by local merges.
        merges = (
            (
                await _git(
                    [
                        "rev-list",
                        "--parents",
                        "--first-parent",
                        "--min-parents=2",
                        f"{parent}..{source}",
                    ],
                    cwd=cwd,
                )
            )
            .decode()
            .splitlines()
        )
        candidates = merge_state.decode().split()
        for merge in merges:
            candidates.extend(merge.split()[2:])
        parents = [parent]
        for candidate in dict.fromkeys(candidates):
            common = (await _git(["merge-base", parent, candidate], cwd=cwd)).decode().strip()
            if common != candidate:
                parents.append(candidate)
        co_author = (
            f"Co-authored-by: {context.author[0]} <{context.author[1]}>\n" if context.author else ""
        )
        task_view = f"{context.backend_url.rstrip('/')}/task/{context.task_id}/log"
        marker = (
            f"Pioneer-Task: {context.task_id}\nTask-View: {task_view}\n"
            f"Pioneer-Source: {source}\nPioneer-Tree: {tree}"
        )

        async def verified_commit(sha):
            commit = await api("GET", f"/repos/{repo}/commits/{sha}")
            verification = commit["commit"]["verification"]
            author = (commit.get("author") or {}).get("login")
            committer = (commit.get("committer") or {}).get("login")
            # Signing may degrade to unsigned Git, but identity/content must still match.
            if committer not in (app_username, WEB_FLOW):
                raise PublishError("Commit committer does not match the configured GitHub App")
            if author != app_username:
                raise PublishError("Commit author does not match the configured GitHub App")
            if commit["commit"]["tree"]["sha"] != tree:
                raise PublishError("App commit does not contain the expected snapshot")
            if not verification["verified"] or verification["reason"] != "valid":
                logger.warning(
                    "GitHub did not verify %s: reason=%s author=%s committer=%s "
                    "requested_author=%s app=%s",
                    sha,
                    verification.get("reason"),
                    author,
                    committer,
                    context.author,
                    app_username,
                )
                raise SigningUnavailable("GitHub did not verify the App commit")
            return commit

        async def sync_head(sha):
            await _git(
                ["fetch", "--no-tags", f"https://github.com/{repo}.git", sha],
                cwd=cwd,
                token=app_token,
                expected_repo=repo,
            )
            current_branch = (
                (await _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)).decode().strip()
            )
            if current_branch != branch:
                raise PublishError(
                    "Worktree changed branches; remote checkpoint is safe, local work is preserved"
                )
            if (merge_head.read_bytes() if merge_head.exists() else b"") != merge_state:
                raise PublishError(
                    "Merge state changed; remote checkpoint is safe, local work is preserved"
                )
            target = "HEAD" if branch == "HEAD" else f"refs/heads/{branch}"
            await _git(
                [
                    "update-ref",
                    "--no-deref",
                    "-m",
                    "pioneer publish checkpoint",
                    target,
                    sha,
                    source,
                ],
                cwd=cwd,
            )
            if merge_state:
                await _git(["merge", "--quit"], cwd=cwd)
            pending.unlink(missing_ok=True)

        # A ref update may have landed even though its HTTP response was lost.
        if remote and tree == parent_tree:
            commit = await api("GET", f"/repos/{repo}/commits/{remote}")
            if commit["commit"]["message"].endswith(marker):
                await verified_commit(remote)
                await sync_head(remote)
                return "pushed"
        common = (await _git(["merge-base", source, parent], cwd=cwd)).decode().strip()
        if common != parent:
            raise PublishError(
                f"Remote branch {context.branch} diverged; reconcile it before publishing"
            )
        if tree == parent_tree and len(parents) == 1:
            if merge_state:
                await sync_head(parent)
            if source == remote:
                pending.unlink(missing_ok=True)
            return "nothing"

        raw = await _git(
            [
                "diff-tree",
                "-r",
                "--raw",
                "-z",
                "--no-renames",
                "--no-commit-id",
                "--abbrev=40",
                parent,
                tree,
            ],
            cwd=cwd,
        )
        records = raw.rstrip(b"\0").split(b"\0") if raw else []
        entries = []
        for header, path_bytes in zip(records[::2], records[1::2], strict=True):
            old_mode, new_mode, old_oid, new_oid, _status = header.decode().split()
            old_mode = old_mode.removeprefix(":")
            try:
                path = path_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise PublishError("GitHub publication requires UTF-8 file names") from exc
            mode = old_mode if new_mode == "000000" else new_mode
            oid = new_oid if new_mode != "000000" else None
            if oid and mode != "160000" and new_oid != old_oid:
                contents = await _git(["cat-file", "blob", oid], cwd=cwd)
                if contents.startswith(b"version https://git-lfs.github.com/spec/v1\n"):
                    raise PublishError(
                        "Git LFS object uploads are not supported by pioneer publish"
                    )
                blob = await api(
                    "POST",
                    f"/repos/{repo}/git/blobs",
                    json={"encoding": "base64", "content": base64.b64encode(contents).decode()},
                )
                if blob["sha"] != oid:
                    raise PublishError("Uploaded blob does not match the local Git object")
            entries.append(
                {
                    "path": path,
                    "mode": mode,
                    "type": "commit" if mode == "160000" else "blob",
                    "sha": oid,
                }
            )
        if entries:
            made_tree = await api(
                "POST", f"/repos/{repo}/git/trees", json={"base_tree": parent_tree, "tree": entries}
            )
            if made_tree["sha"] != tree:
                raise PublishError(
                    "GitHub tree differs from the local snapshot; refusing publication"
                )
        # Preserve messages from the local commits being combined, not earlier checkpoints.
        originals = await _git(
            ["log", "--reverse", "--first-parent", "--format=%B", "-z", f"{parent}..{source}"],
            cwd=cwd,
        )
        messages = [text.rstrip("\n") for text in originals.decode().split("\0") if text]
        messages.append(message.rstrip())
        made = await api(
            "POST",
            f"/repos/{repo}/git/commits",
            json={
                "tree": tree,
                "parents": parents,
                # GitHub signs only when it picks the identities: any explicit
                # author/committer yields reason=unsigned. The App bot authors,
                # web-flow commits, and the triggering user is credited as co-author.
                "message": "\n\n".join(messages) + "\n\n" + co_author + marker,
            },
        )
        logger.info(
            "Created commit %s: verification=%s",
            made.get("sha"),
            made.get("verification"),
        )
        await verified_commit(made["sha"])
        # Persist before the ref mutation: its response or subsequent local sync may be lost.
        pending_tmp = pending.with_suffix(".tmp")
        pending_tmp.write_text(json.dumps({**scope, "username": app_username}))
        pending_tmp.replace(pending)
        # updateRefs adds exact compare-and-swap semantics missing from REST ref updates.
        update = await api(
            "POST",
            "/graphql",
            json={
                "query": "mutation($input: UpdateRefsInput!) { updateRefs(input: $input) { clientMutationId } }",
                "variables": {
                    "input": {
                        "repositoryId": metadata["node_id"],
                        "refUpdates": [
                            {
                                "name": "refs/heads/" + context.branch,
                                "beforeOid": remote or "0" * 40,
                                "afterOid": made["sha"],
                                "force": False,
                            }
                        ],
                    }
                },
            },
        )
        if update.get("errors") or not update.get("data", {}).get("updateRefs"):
            raise PublishError(
                "Remote branch moved or rejected publication; local work is preserved"
            )
        await sync_head(made["sha"])
        return "pushed"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pioneer publish",
        description="Publish a checkpoint, App-signed when configured; otherwise warn and use unsigned Git.",
    )
    parser.add_argument("-m", "--message", required=True)
    args = parser.parse_args(argv)
    # PIONEER_PUBLISH_LOG_LEVEL=INFO traces identity, token expiry, and GitHub responses.
    logging.basicConfig(level=os.environ.get("PIONEER_PUBLISH_LOG_LEVEL", "WARNING").upper())
    try:
        result = asyncio.run(
            publish_checkpoint(
                Path.cwd(),
                PublishContext.from_env(),
                args.message,
                fallback_token=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"),
            )
        )
    except (PublishError, OSError) as exc:
        print(f"pioneer publish: {exc}", file=sys.stderr)
        return 1
    print("Checkpoint published." if result == "pushed" else "No changes to publish.")
    return 0
