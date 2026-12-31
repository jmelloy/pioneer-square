"""Pioneer Square ``ps:`` issue lifecycle labels (#1491).

One label per lifecycle state, grouped by phase. ``ps:ready`` replaces the old
``devReady`` label; the legacy aliases are still honored so in-flight issues keep
getting picked up, and claiming one swaps it for ``ps:working`` (the migration path).
"""

import asyncio
import logging
import urllib.error
import urllib.parse
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

# name -> (color, description). Colors are per-phase so the board reads at a glance.
PS_LABELS: dict[str, tuple[str, str]] = {
    "ps:needsTriage": ("d4c5f9", "Issue requires initial assessment"),
    "ps:triaging": ("d4c5f9", "Triage in progress"),
    "ps:triageComplete": ("d4c5f9", "Triage done, ready for planning"),
    "ps:needsPlan": ("c5def5", "Requires implementation plan/spec"),
    "ps:planning": ("c5def5", "Plan being written"),
    "ps:planComplete": ("c5def5", "Plan approved, ready for dev"),
    "ps:ready": ("0e8a16", "Ready for implementation (replaces devReady)"),
    "ps:working": ("fbca04", "Actively being implemented"),
    "ps:complete": ("1d76db", "Implementation done"),
    "ps:needsReview": ("f9d0c4", "Awaiting code review"),
    "ps:reviewing": ("f9d0c4", "Review in progress"),
    "ps:reviewComplete": ("f9d0c4", "Review passed, ready to merge"),
}

PS_READY = "ps:ready"
PS_WORKING = "ps:working"

# Deprecated devReady-family aliases, still treated as ps:ready during migration.
LEGACY_READY_LABELS = ("devReady", "dev-ready", "ready-for-dev", "ready")

# Search order for the periodic sweep: canonical first.
READY_LABELS = (PS_READY, "ps:needsReview", "ps:needsPlan", *LEGACY_READY_LABELS)
PICKUP_TRANSITIONS = {
    PS_READY.lower(): PS_WORKING,
    "ps:needsreview": "ps:reviewing",
    "ps:needsplan": "ps:planning",
    **{label.lower(): PS_WORKING for label in LEGACY_READY_LABELS},
}
_READY_LOWER = frozenset(name.lower() for name in READY_LABELS)


def is_ready_label(name: str | None) -> bool:
    """True for an actionable phase label or legacy devReady alias (case-insensitive)."""
    return name is not None and name.lower() in _READY_LOWER


COMPLETION_TRANSITIONS = {
    "plan": ("ps:planning", "ps:planComplete"),
    "execute": (PS_WORKING, "ps:complete"),
    "review": ("ps:reviewing", "ps:reviewComplete"),
}


async def finalize_issue_phase(
    guild_id: str, repo: str | None, issue_number: int | None, phase: str | None, outcome: str
) -> None:
    """Best effort: GitHub label failures must not prevent task finalization."""
    transition = COMPLETION_TRANSITIONS.get(phase)
    if (
        outcome not in {"done", "cancelled"}
        or not repo
        or issue_number is None
        or transition is None
    ):
        return
    from foreman.tools import _gh_api, _gh_api_post, _guild_github_token
    from github_credentials import GithubOperation

    active, completed = transition
    try:
        creds = await _guild_github_token(
            guild_id, repo=repo, operation=GithubOperation.AUTOMATION_WRITE
        )
        if not creds:
            logger.warning("No GitHub credentials for phase completion: %s#%s", repo, issue_number)
            return
        token, _ = creds
        path = f"/repos/{repo}/issues/{issue_number}"
        issue = await asyncio.to_thread(_gh_api, path, token)
        matching = [
            l["name"] for l in issue.get("labels", []) if l["name"].lower() == active.lower()
        ]
        if not matching:
            return
        if outcome == "done":
            await asyncio.to_thread(ensure_ps_labels, repo, token, _gh_api_post)
            await asyncio.to_thread(_gh_api_post, f"{path}/labels", token, {"labels": [completed]})
        for label in matching:
            await asyncio.to_thread(
                _gh_api_post,
                f"{path}/labels/{urllib.parse.quote(label)}",
                token,
                {},
                method="DELETE",
            )
    except Exception:
        logger.warning("Issue phase completion failed: %s#%s", repo, issue_number, exc_info=True)


# ponytail: per-process memo, so each repo is checked once per backend restart.
_ensured_repos: set[str] = set()


def ensure_ps_labels(repo: str, token: str, post: Callable[..., Any]) -> None:
    """Create any missing ps: labels on ``repo``. Sync; run via ``_to_thread``.

    ``post`` is ``foreman.tools._gh_api_post`` (passed in to avoid an import cycle).
    GitHub answers 422 for an existing label, which is the common case and ignored.
    """
    if repo in _ensured_repos:
        return
    for name, (color, description) in PS_LABELS.items():
        try:
            post(
                f"/repos/{repo}/labels",
                token,
                {"name": name, "color": color, "description": description},
            )
        except urllib.error.HTTPError as exc:
            if exc.code != 422:
                raise
    _ensured_repos.add(repo)
