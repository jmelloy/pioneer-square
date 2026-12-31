"""Guild-scoped GitHub discovery; credentials never leave the backend."""

from __future__ import annotations

from urllib.parse import parse_qsl

import httpx
from auth_deps import require_member, require_worker_or_member_path
from database import get_db_dep
from db.github_installations import list_installation_ids
from fastapi import APIRouter, Depends, HTTPException
from github_errors import github_http_error
from github_installations import list_installation_repositories
from github_log import EVENT_HOOKS
from models import Guild, GuildMember
from pydantic import BaseModel
from routes.issues import _get_github_token, _gh_headers
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

router = APIRouter()
GH_API = "https://api.github.com"


async def _guild(db: AsyncSession, guild_id: str) -> Guild:
    result = await db.exec(select(Guild).where(col(Guild.slug) == guild_id))
    guild = result.one_or_none()
    if not guild:
        raise HTTPException(404, "Guild not found")
    return guild


async def _pages(client: httpx.AsyncClient, path: str, token: str, key: str | None = None):
    path, _, query = path.partition("?")
    page = 1
    rows = []
    while True:
        response = await client.get(
            f"{GH_API}{path}",
            headers=_gh_headers(token),
            params={**dict(parse_qsl(query)), "per_page": 100, "page": page},
        )
        response.raise_for_status()
        data = response.json()
        rows.extend(data[key] if key else data)
        if 'rel="next"' not in response.headers.get("link", ""):
            return rows
        page += 1


@router.get("/api/guilds/{guild_id}/repositories")
async def list_repositories(
    guild_id: str,
    principal: str = Depends(require_worker_or_member_path),
    db: AsyncSession = Depends(get_db_dep),
):
    guild = await _guild(db, guild_id)
    installation_ids = await list_installation_ids(db, guild.id)
    repositories = {}
    try:
        async with httpx.AsyncClient(timeout=20, event_hooks=EVENT_HOOKS) as client:
            if installation_ids:
                for installation_id in sorted(installation_ids):
                    for repo in await list_installation_repositories(db, installation_id):
                        repositories[repo["full_name"].casefold()] = {
                            **repo,
                            "installation_id": installation_id,
                        }
            else:
                if principal.startswith("user:"):
                    user_id = principal.removeprefix("user:")
                else:
                    user_id = (
                        await db.exec(
                            select(col(GuildMember.user_id))
                            .where(
                                col(GuildMember.guild_id) == guild.id,
                                col(GuildMember.role) == "owner",
                            )
                            .limit(1)
                        )
                    ).one_or_none()
                    if not user_id:
                        raise HTTPException(404, "No GitHub account linked to this guild")
                token = await _get_github_token(user_id, db)
                for repo in await _pages(
                    client,
                    "/user/repos?sort=updated&affiliation=owner,collaborator,organization_member",
                    token,
                ):
                    repositories[repo["full_name"].casefold()] = {**repo, "installation_id": None}
        await db.commit()
    except ValueError as exc:
        raise HTTPException(503, "GitHub App installation is unavailable") from exc
    except httpx.HTTPError as exc:
        if isinstance(exc, httpx.HTTPStatusError) and not installation_ids:
            error = github_http_error(exc.response)
            if isinstance(error.detail, dict):
                raise error from exc
        raise HTTPException(
            502, "GitHub repository discovery failed; check installation access or retry"
        ) from exc
    return sorted(
        (repo for repo in repositories.values() if not repo.get("archived")),
        key=lambda repo: repo["full_name"].casefold(),
    )


class GithubProjectOut(BaseModel):
    id: str
    name: str
    url: str
    owner: str
    kind: str


@router.get("/api/guilds/{guild_id}/github-projects", response_model=list[GithubProjectOut])
async def list_projects(
    guild_id: str,
    user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    guild = await _guild(db, guild_id)
    # Projects can require user/organization scopes unavailable to installation tokens.
    token = await _get_github_token(user_id, db)
    repos = list(dict.fromkeys([r for r in [guild.primary_repo, *(guild.browse_repos or [])] if r]))
    owners = sorted({repo.split("/")[0] for repo in repos})
    projects = {}
    async with httpx.AsyncClient(timeout=20, event_hooks=EVENT_HOOKS) as client:

        async def classic(path: str, owner: str, kind: str):
            try:
                for project in await _pages(client, path, token):
                    if project.get("state") == "open":
                        project_id = f"classic-{project['id']}"
                        projects[project_id] = {
                            "id": project_id,
                            "name": project["name"],
                            "url": project["html_url"],
                            "owner": owner,
                            "kind": kind,
                        }
            except httpx.HTTPStatusError as exc:
                error = github_http_error(exc.response)
                if isinstance(error.detail, dict):
                    raise error from exc
                if exc.response.status_code not in (403, 404, 410):
                    raise

        async def v2(owner: str, kind: str):
            after = None
            while True:
                response = await client.post(
                    f"{GH_API}/graphql",
                    headers=_gh_headers(token),
                    json={
                        "query": f"query($login:String!,$after:String){{{kind}(login:$login){{projectsV2(first:100,after:$after){{nodes{{id title url closed}}pageInfo{{hasNextPage endCursor}}}}}}}}",
                        "variables": {"login": owner, "after": after},
                    },
                )
                response.raise_for_status()
                body = response.json()
                if any(error.get("type") != "NOT_FOUND" for error in body.get("errors", [])):
                    raise HTTPException(
                        502, "GitHub project discovery failed; check OAuth project permissions"
                    )
                connection = (body.get("data") or {}).get(kind) or {}
                connection = connection.get("projectsV2") or {}
                for project in connection.get("nodes") or []:
                    if project and not project["closed"]:
                        projects[project["id"]] = {
                            "id": project["id"],
                            "name": project["title"],
                            "url": project["url"],
                            "owner": owner,
                            "kind": "v2",
                        }
                info = connection.get("pageInfo") or {}
                if not info.get("hasNextPage") or not info.get("endCursor"):
                    return
                after = info["endCursor"]

        try:
            response = await client.get(f"{GH_API}/user", headers=_gh_headers(token))
            response.raise_for_status()
            login = response.json()["login"]
            await classic(f"/users/{login}/projects", login, "user")
            await v2(login, "user")
            for owner in owners:
                await classic(f"/orgs/{owner}/projects", owner, "org")
                await classic(f"/users/{owner}/projects", owner, "user")
                await v2(owner, "organization")
                await v2(owner, "user")
            for repo in repos:
                await classic(f"/repos/{repo}/projects", repo.split("/")[0], "repo")
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.HTTPStatusError):
                error = github_http_error(exc.response)
                if isinstance(error.detail, dict):
                    raise error from exc
            raise HTTPException(
                502, "GitHub project discovery failed; check access or retry"
            ) from exc
    return list(projects.values())
