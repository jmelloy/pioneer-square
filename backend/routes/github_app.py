"""Central, HMAC-authenticated GitHub App ingress with explicit tenant routing."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta

from database import get_db_dep
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from github_app_auth import invalidate_installation_tokens
from models import (
    GithubAppInstallation,
    GithubAppLifecycleDelivery,
    GithubInstallationRepository,
    Guild,
    GuildGithubAppInstallation,
    Task,
)
from routes.webhooks import _MAX_PAYLOAD_BYTES, _verify_signature, process_github_delivery
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

router = APIRouter()
APP_EVENTS = frozenset(
    {
        "pull_request",
        "pull_request_review",
        "pull_request_review_comment",
        "issue_comment",
        "check_run",
        "status",
        "issues",
        "check_suite",
    }
)


async def installation_inventory(
    db: AsyncSession, event: str, payload: dict, delivery: str
) -> None:
    installation = payload["installation"]
    installation_id = str(installation["id"])
    # Serialize lifecycle updates, including concurrent repository additions/removals.
    from sqlalchemy import func

    await db.exec(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended(f"app-installation:{installation_id}", 0)
            )
        )
    )
    if await db.get(GithubAppLifecycleDelivery, delivery):
        return
    db.add(GithubAppLifecycleDelivery(delivery_id=delivery))
    row = await db.get(GithubAppInstallation, installation_id)
    action = payload.get("action")
    repositories = {
        repo.full_name: repo.payload
        for repo in (
            await db.exec(
                select(GithubInstallationRepository).where(
                    GithubInstallationRepository.installation_id == installation_id
                )
            )
        ).all()
    }
    if event == "installation" and "repositories" in payload:
        repositories = {repo["full_name"].casefold(): repo for repo in payload["repositories"]}
    repositories.update(
        (repo["full_name"].casefold(), repo) for repo in payload.get("repositories_added", [])
    )
    for repo in payload.get("repositories_removed", []):
        repositories.pop(repo["full_name"].casefold(), None)
    active = row.active if row else True
    if action in {"deleted", "suspend"}:
        active = False
    elif action in {"created", "unsuspend"}:
        active = True
    stmt = pg_insert(GithubAppInstallation).values(
        installation_id=installation_id,
        account=installation.get("account", {}).get("login", ""),
        repository_selection=installation.get("repository_selection", "selected"),
        permissions=installation.get("permissions", row.permissions if row else {}),
        repositories_synced_at=None,
        active=active,
    )
    await db.exec(
        stmt.on_conflict_do_update(
            index_elements=["installation_id"],
            set_={
                key: getattr(stmt.excluded, key)
                for key in (
                    "account",
                    "repository_selection",
                    "permissions",
                    "repositories_synced_at",
                    "active",
                )
            },
        )
    )
    await db.exec(
        delete(GithubInstallationRepository).where(
            GithubInstallationRepository.installation_id == installation_id
        )
    )
    for full_name, repo in repositories.items():
        db.add(
            GithubInstallationRepository(
                installation_id=installation_id, full_name=full_name, payload=repo
            )
        )
    await db.commit()
    invalidate_installation_tokens(installation_id)


@router.post("/webhooks/github-app")
async def github_app_webhook(request: Request, db: AsyncSession = Depends(get_db_dep)) -> Response:
    body = await request.body()
    if len(body) > _MAX_PAYLOAD_BYTES * 4:
        raise HTTPException(413, "Payload too large")
    secret = os.environ.get("GITHUB_APP_WEBHOOK_SECRET")
    if not secret:
        raise HTTPException(503, "App webhook not configured")
    delivery = request.headers.get("x-github-delivery")
    event = request.headers.get("x-github-event")
    if not delivery or not event:
        raise HTTPException(400, "Missing GitHub headers")
    if not _verify_signature(secret, body, request.headers.get("x-hub-signature-256")):
        raise HTTPException(401, "Invalid signature")
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "Invalid JSON body") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "Payload must be a JSON object")
    if event == "ping":
        return Response(status_code=204)
    installation = payload.get("installation")
    if not isinstance(installation, dict) or not isinstance(installation.get("id"), int):
        raise HTTPException(400, "Missing installation id")
    if event in {"installation", "installation_repositories"}:
        await installation_inventory(db, event, payload, delivery)
        return Response(status_code=202)
    if event not in APP_EVENTS:
        return Response(status_code=204)
    installation_id = str(installation["id"])
    inventory = await db.get(GithubAppInstallation, installation_id)
    if inventory and not inventory.active:
        return Response(status_code=202)
    repository = payload.get("repository")
    repo = repository.get("full_name") if isinstance(repository, dict) else None
    if not isinstance(repo, str):
        raise HTTPException(400, "Missing repository")
    if inventory and inventory.repository_selection == "selected":
        if not await db.get(GithubInstallationRepository, (installation_id, repo.casefold())):
            return Response(status_code=202)
    guilds = (
        await db.exec(
            select(Guild)
            .join(GuildGithubAppInstallation, GuildGithubAppInstallation.guild_id == Guild.id)
            .where(
                GuildGithubAppInstallation.installation_id == installation_id,
                col(Guild.deleted_at).is_(None),
            )
        )
    ).all()
    for guild in guilds:
        # An installation is an API grant, not permission to expose every repo to every guild.
        watched = repo == guild.primary_repo or repo in (guild.browse_repos or [])
        if not watched:
            watched = (
                await db.exec(
                    select(Task.id)
                    .where(
                        Task.guild_id == guild.id,
                        (Task.pr_repo == repo) | (Task.issue_repo == repo),
                        col(Task.finished_at).is_(None)
                        | (Task.finished_at >= datetime.now(UTC) - timedelta(days=7)),
                    )
                    .limit(1)
                )
            ).first() is not None
        if watched:
            await process_github_delivery(db, guild.slug, guild.id, delivery, event, body, payload)
    return Response(status_code=202)
