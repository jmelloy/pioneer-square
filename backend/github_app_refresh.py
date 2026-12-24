"""Periodically re-mint every GitHub App installation token and sync its permissions.

Installation tokens carry the permissions in force when they were minted, and
the ``installation`` webhook that records changes can be missed or unconfigured.
Each pass therefore covers *every* known installation (all guild bindings,
webhook-discovered rows and ``GITHUB_APP_INSTALLATION_ID``), independently of
task activity: read the installation from GitHub, persist it, then mint a new
token. One installation failing never stops the others.
"""

from __future__ import annotations

import asyncio
import logging
import os

import database
from github_app_auth import (
    GITHUB_APP_INSTALLATION_ID,
    get_app_installation,
    invalidate_installation_tokens,
    is_app_configured,
    refresh_installation_token,
)
from models import GithubAppInstallation
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

logger = logging.getLogger(__name__)
# Installation tokens live one hour; this keeps cached ones well clear of expiry.
REFRESH_INTERVAL_SECONDS = 15 * 60


def _format_permissions(permissions: dict) -> str:
    return ",".join(f"{name}:{level}" for name, level in sorted(permissions.items()))


async def refresh_installation(db: AsyncSession, installation_id: str) -> bool:
    """Sync one installation and replace its token. Returns True if a token was minted."""
    # Same lock as webhook lifecycle events, so a stale read cannot undo a newer one.
    await db.exec(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended(f"app-installation:{installation_id}", 0)
            )
        )
    )
    row = await db.get(GithubAppInstallation, installation_id, populate_existing=True)
    response = await asyncio.to_thread(get_app_installation, installation_id)
    if response.status_code == 404:
        if row:
            row.active = False
            db.add(row)
        await db.commit()
        invalidate_installation_tokens(installation_id)
        logger.warning("App installation=%s no longer exists; marked inactive", installation_id)
        return False
    response.raise_for_status()
    data = response.json()

    values = {
        "account": (data.get("account") or {}).get("login", ""),
        "repository_selection": data.get("repository_selection", "selected"),
        "permissions": data.get("permissions") or {},
        "active": not data.get("suspended_at"),
    }
    previous = {key: getattr(row, key) for key in values} if row else {}
    changed = sorted(key for key, value in values.items() if previous.get(key) != value)
    update = dict(values)
    if changed:
        # Repository grants may have moved with these; reload them on next use.
        update["repositories_synced_at"] = None
    stmt = pg_insert(GithubAppInstallation).values(installation_id=installation_id, **values)
    await db.exec(stmt.on_conflict_do_update(index_elements=["installation_id"], set_=update))
    await db.commit()
    logger.info(
        "App installation=%s account=%s active=%s permissions=%s changed=%s",
        installation_id,
        values["account"],
        values["active"],
        _format_permissions(values["permissions"]),
        ",".join(changed) or "none",
    )

    if not values["active"]:
        invalidate_installation_tokens(installation_id)
        return False
    await asyncio.to_thread(refresh_installation_token, installation_id)
    return True


async def refresh_all_installations_once() -> None:
    if not is_app_configured():
        return
    async with database.AsyncSessionLocal() as db:
        ids = set((await db.exec(select(GithubAppInstallation.installation_id))).all())
        if env_id := os.environ.get(GITHUB_APP_INSTALLATION_ID):
            ids.add(env_id)
        await db.commit()
        refreshed = failed = 0
        for installation_id in sorted(ids):
            try:
                refreshed += await refresh_installation(db, installation_id)
            except Exception as exc:
                await db.rollback()
                failed += 1
                # Type only: exception text and tracebacks may quote GitHub data.
                logger.warning(
                    "App token refresh failed installation=%s error=%s",
                    installation_id,
                    type(exc).__name__,
                )
        logger.info(
            "App token refresh pass: installations=%d refreshed=%d inactive=%d failed=%d",
            len(ids),
            refreshed,
            len(ids) - refreshed - failed,
            failed,
        )


async def installation_refresh_sweeper() -> None:
    while True:
        try:
            await refresh_all_installations_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("GitHub App token refresh pass failed")
        await asyncio.sleep(REFRESH_INTERVAL_SECONDS)
