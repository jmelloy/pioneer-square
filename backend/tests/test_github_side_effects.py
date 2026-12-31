"""Repository-scoped credentials for best-effort GitHub task side effects (#1882)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from foreman import tools
from github_credentials import GithubOperation
from github_labels import PS_LABELS, finalize_issue_phase
from github_task_links import sync_task_links
from helpers import _sync_session, insert_guild, insert_task, make_auth_token
from installation_helpers import set_bindings, set_repository_grants
from models import Guild, Task
from sqlmodel import select

TOKENS = {"alpha/root": "app-123", "beta/child": "app-456"}


@pytest.fixture
def mixed_installations(client, monkeypatch):
    _, db_url = client
    slug = "g-side-effects"
    make_auth_token(db_url, username="human-owner")
    insert_guild(db_url, slug)
    insert_guild(db_url, "g-unrelated-installation")
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == slug))
        set_bindings(db, guild, ["123", "456"])
        set_repository_grants(db, "123", ["alpha/root"])
        set_repository_grants(db, "456", ["beta/child"])
        unrelated = db.scalar(select(Guild).where(Guild.slug == "g-unrelated-installation"))
        set_bindings(db, unrelated, ["789"])
        set_repository_grants(db, "789", ["alpha/denied"])
        db.commit()
        guild_pk = guild.id

    mint = Mock(side_effect=lambda installation_id: f"app-{installation_id}")
    monkeypatch.setattr("github_credentials.get_app_installation_token", mint)
    monkeypatch.setattr("github_credentials.get_app_slug", lambda: "pioneer[bot]")
    lookup = AsyncMock(wraps=tools._guild_github_token)
    monkeypatch.setattr(tools, "_guild_github_token", lookup)
    monkeypatch.setattr("github_labels._ensured_repos", set())

    def read(path, token):
        assert token == TOKENS["/".join(path.split("/")[2:4])]
        return {"body": "Human text", "title": "Live title", "labels": [{"name": "ps:working"}]}

    def write(path, token, payload, **kwargs):
        assert token == TOKENS["/".join(path.split("/")[2:4])]
        return {}

    get = Mock(side_effect=read)
    post = Mock(side_effect=write)
    monkeypatch.setattr(tools, "_gh_api", get)
    monkeypatch.setattr(tools, "_gh_api_post", post)
    return SimpleNamespace(
        slug=slug, db_url=db_url, guild_pk=guild_pk, mint=mint, lookup=lookup, get=get, post=post
    )


@pytest.mark.parametrize("remove", [False, True])
async def test_task_backlinks_use_each_target_installation(mixed_installations, remove):
    ctx = mixed_installations
    task = Task(
        id="t-mixed-links",
        guild_id=ctx.guild_pk,
        issue_repo="alpha/root",
        issue_number=1,
        pr_url="https://github.com/beta/child/pull/2",
    )
    original = ctx.get.side_effect
    marker = "<!-- FOREMAN_TASK_ID: t-mixed-links -->"

    def read(path, token):
        node = original(path, token)
        if remove:
            node["body"] += f"\n{marker}\n<!-- FOREMAN_TASK_ID: t-other -->"
        return node

    ctx.get.side_effect = read
    await sync_task_links(task, ctx.slug, remove=remove)
    assert ctx.lookup.await_args_list == [
        call(ctx.slug, repo=repo, operation=GithubOperation.AUTOMATION_WRITE) for repo in TOKENS
    ]
    assert ctx.mint.call_args_list == [call("123"), call("456")]
    assert ctx.post.call_count == 2
    for write in ctx.post.call_args_list:
        assert write.kwargs == {"method": "PATCH"}
        body = write.args[2]["body"]
        assert body.startswith("Human text")
        assert (marker in body) is not remove
        if remove:
            assert "<!-- FOREMAN_TASK_ID: t-other -->" in body


@pytest.mark.parametrize("failure", ["grant", "token", "read", "write"])
async def test_task_backlink_target_failure_does_not_skip_other_installation(
    mixed_installations, failure
):
    ctx = mixed_installations
    failing_repo = "alpha/denied" if failure == "grant" else "alpha/root"
    task = Task(
        id="t-failed-link",
        guild_id=ctx.guild_pk,
        issue_repo=failing_repo,
        issue_number=1,
        pr_repo="beta/child",
        pr_number=2,
    )
    if failure == "token":

        def mint(installation_id):
            if installation_id == "123":
                raise RuntimeError("App lookup failed")
            return "app-456"

        ctx.mint.side_effect = mint
    elif failure in {"read", "write"}:
        api = ctx.get if failure == "read" else ctx.post
        original = api.side_effect

        def fail_first(path, *args, **kwargs):
            if path.startswith("/repos/alpha/root/"):
                raise RuntimeError("GitHub unavailable")
            return original(path, *args, **kwargs)

        api.side_effect = fail_first
    await sync_task_links(task, ctx.slug)
    assert call(ctx.slug, repo=failing_repo, operation=GithubOperation.AUTOMATION_WRITE) in (
        ctx.lookup.await_args_list
    )
    assert call(ctx.slug, repo="beta/child", operation=GithubOperation.AUTOMATION_WRITE) in (
        ctx.lookup.await_args_list
    )
    assert any(
        write.args[:2] == ("/repos/beta/child/issues/2", "app-456")
        for write in ctx.post.call_args_list
    )
    assert all(write.args[1] != "gh_tok_fake" for write in ctx.post.call_args_list)


@pytest.mark.parametrize("outcome", ["done", "cancelled"])
async def test_phase_labels_use_each_target_installation(mixed_installations, outcome):
    ctx = mixed_installations
    for repo in TOKENS:
        await finalize_issue_phase(ctx.slug, repo, 1, "execute", outcome)
    assert ctx.lookup.await_args_list == [
        call(ctx.slug, repo=repo, operation=GithubOperation.AUTOMATION_WRITE) for repo in TOKENS
    ]
    assert ctx.mint.call_args_list == [call("123"), call("456")]
    for repo, token in TOKENS.items():
        writes = [write for write in ctx.post.call_args_list if write.args[1] == token]
        assert len(writes) == (len(PS_LABELS) + 2 if outcome == "done" else 1)
        assert writes[-1] == call(
            f"/repos/{repo}/issues/1/labels/ps%3Aworking", token, {}, method="DELETE"
        )
        if outcome == "done":
            assert writes[-2].args == (
                f"/repos/{repo}/issues/1/labels",
                token,
                {"labels": ["ps:complete"]},
            )


@pytest.mark.parametrize("effect", ["plan", "title", "labels"])
@pytest.mark.parametrize("failure", ["grant", "token", "api"])
async def test_side_effect_failure_does_not_fall_back_or_skip_next_target(
    mixed_installations, effect, failure
):
    ctx = mixed_installations
    failing_repo = "alpha/denied" if failure == "grant" else "alpha/root"
    if failure == "token":

        def mint(installation_id):
            if installation_id == "123":
                raise RuntimeError("App lookup failed")
            return "app-456"

        ctx.mint.side_effect = mint
    if failure == "api":
        api = ctx.post if effect == "plan" else ctx.get
        original = api.side_effect

        def fail_first(path, *args, **kwargs):
            if path.startswith("/repos/alpha/root/"):
                raise RuntimeError("GitHub unavailable")
            return original(path, *args, **kwargs)

        api.side_effect = fail_first
    for number, repo in enumerate((failing_repo, "beta/child"), start=1):
        if effect == "plan":
            task_id = f"t-side-plan-{failure}-{number}"
            insert_task(
                ctx.db_url, ctx.slug, task_id, phase="plan", issue_repo=repo, issue_number=number
            )
            await tools.maybe_post_plan_comment(ctx.slug, task_id, "Implementation plan")
        elif effect == "title":
            title = await tools._resolve_issue_title(ctx.slug, repo, number, "Fallback title")
            assert title == ("Fallback title" if number == 1 else "Live title")
        else:
            await finalize_issue_phase(ctx.slug, repo, number, "execute", "done")
    operation = GithubOperation.READ if effect == "title" else GithubOperation.AUTOMATION_WRITE
    assert ctx.lookup.await_args_list == [
        call(ctx.slug, repo=repo, operation=operation) for repo in (failing_repo, "beta/child")
    ]
    assert all(
        api_call.args[1] != "gh_tok_fake"
        for api_call in ctx.get.call_args_list + ctx.post.call_args_list
    )
    if effect == "plan":
        assert ctx.post.call_args == call(
            "/repos/beta/child/issues/2/comments",
            "app-456",
            {"body": f"## 📋 Plan from task `t-side-plan-{failure}-2`\n\nImplementation plan"},
        )
    elif effect == "labels":
        assert ctx.post.call_args.kwargs == {"method": "DELETE"}
        assert ctx.post.call_args.args[1] == "app-456"


async def test_plan_comments_and_title_lookup_use_both_installations(mixed_installations):
    ctx = mixed_installations
    for number, repo in enumerate(TOKENS, start=1):
        task_id = f"t-mixed-plan-{number}"
        insert_task(
            ctx.db_url, ctx.slug, task_id, phase="plan", issue_repo=repo, issue_number=number
        )
        await tools.maybe_post_plan_comment(ctx.slug, task_id, "Implementation plan")
        assert await tools._resolve_issue_title(ctx.slug, repo, number, "Fallback") == "Live title"
    assert ctx.lookup.await_args_list == [
        call(ctx.slug, repo=repo, operation=operation)
        for repo in TOKENS
        for operation in (GithubOperation.AUTOMATION_WRITE, GithubOperation.READ)
    ]
    assert [write.args[1] for write in ctx.post.call_args_list] == list(TOKENS.values())


@pytest.mark.parametrize("failure", ["none", "api", "grant", "token"])
async def test_close_summary_uses_issue_writer_and_each_pr_reader(mixed_installations, failure):
    ctx = mixed_installations
    failed_repo = "alpha/denied" if failure == "grant" else "beta/child"
    if failure == "token":

        def mint(installation_id):
            if installation_id == "456":
                raise RuntimeError("App unavailable")
            return "app-123"

        ctx.mint.side_effect = mint

    def read(path, token):
        assert token == TOKENS["/".join(path.split("/")[2:4])]
        if path.endswith("reviews?per_page=20"):
            return []
        number = int(path.rsplit("/", 1)[1])
        if failure == "api" and number == 2:
            raise RuntimeError("PR read failed")
        return {"number": number, "state": "closed", "merged": number != 2}

    ctx.get.side_effect = read
    descendants = [
        Task(
            id=f"t-summary-{number}",
            guild_id=ctx.guild_pk,
            pr_repo=repo,
            pr_number=number,
            pr_url=f"https://github.com/{repo}/pull/{number}",
        )
        for number, repo in ((1, "alpha/root"), (2, failed_repo), (3, "alpha/root"))
    ]
    await tools.post_issue_close_summary_comment(ctx.slug, "alpha/root", 10, descendants)
    assert ctx.lookup.await_args_list == [
        call(ctx.slug, repo="alpha/root", operation=GithubOperation.AUTOMATION_WRITE),
        *(
            call(ctx.slug, repo=task.pr_repo, operation=GithubOperation.READ)
            for task in descendants
        ),
    ]
    ctx.post.assert_called_once()
    assert ctx.post.call_args.args[:2] == ("/repos/alpha/root/issues/10/comments", "app-123")
    body = ctx.post.call_args.args[2]["body"]
    assert "t-summary-1" in body and "t-summary-3" in body
    if failure == "none":
        assert "1 of 3 child PR(s) not merged" in body
        assert f"{descendants[1].pr_url} (not merged)" in body
    else:
        assert "merge status unknown for 1 of 3" in body
        assert f"{descendants[1].pr_url} (merge status unknown)" in body
        assert "not merged" not in body
        assert "all 3 child PR(s) merged" not in body


@pytest.mark.parametrize("repo", ["alpha/root", "beta/child", "alpha/denied"])
async def test_automated_review_dismissal_uses_only_target_app(
    mixed_installations, monkeypatch, repo
):
    ctx = mixed_installations
    monkeypatch.setenv("AUTO_DISMISS_CHANGES_REQUESTED", "true")
    monkeypatch.setenv("AUTO_DISMISS_REQUIRE_FIX_KEYWORD", "true")
    original = ctx.get.side_effect

    def read(path, token):
        original(path, token)
        if "/commits/" in path:
            return {"commit": {"message": "Fix requested changes"}}
        return [
            {
                "id": number,
                "user": {"login": login},
                "state": "CHANGES_REQUESTED",
                "submitted_at": "2026-08-10T10:00:00Z",
            }
            for number, login in ((1, "pioneer[bot]"), (99, "human-owner"))
        ]

    ctx.get.side_effect = read
    # Dismissal uses a positional method argument.
    ctx.post.side_effect = lambda path, token, payload, method: (
        {} if token == TOKENS[repo] and method == "PUT" else pytest.fail("wrong identity/method")
    )
    if repo == "alpha/denied":
        from github_credentials import GithubCredentialError

        with pytest.raises(GithubCredentialError, match="not bound"):
            await tools.maybe_dismiss_stale_changes_requested_review(
                ctx.slug, repo, 7, "2026-08-10T12:00:00Z", "sha"
            )
        ctx.get.assert_not_called()
        ctx.post.assert_not_called()
    else:
        assert (
            await tools.maybe_dismiss_stale_changes_requested_review(
                ctx.slug, repo, 7, "2026-08-10T12:00:00Z", "sha"
            )
            == "pioneer[bot]"
        )
        assert ctx.get.call_args_list == [
            call(f"/repos/{repo}/pulls/7/reviews?per_page=50", TOKENS[repo]),
            call(f"/repos/{repo}/commits/sha", TOKENS[repo]),
        ]
        ctx.post.assert_called_once()
        assert ctx.post.call_args.args[:2] == (
            f"/repos/{repo}/pulls/7/reviews/1/dismissals",
            TOKENS[repo],
        )
    ctx.lookup.assert_awaited_once_with(
        ctx.slug, repo=repo, operation=GithubOperation.DISMISS_REVIEW
    )


@pytest.mark.parametrize("failure", ["unconfigured", "token", "reviews", "commit", "dismissal"])
async def test_automated_review_failure_never_uses_owner_or_blocks_other_installation(
    mixed_installations, monkeypatch, failure
):
    from urllib.error import HTTPError

    ctx = mixed_installations
    monkeypatch.setenv("AUTO_DISMISS_CHANGES_REQUESTED", "true")
    monkeypatch.setenv("AUTO_DISMISS_REQUIRE_FIX_KEYWORD", "true")

    def mint(installation_id):
        if installation_id == "123":
            if failure == "unconfigured":
                return None
            if failure == "token":
                raise RuntimeError("App unavailable")
        return f"app-{installation_id}"

    ctx.mint.side_effect = mint
    original_read = ctx.get.side_effect
    original_write = ctx.post.side_effect

    def read(path, token):
        original_read(path, token)
        is_commit = "/commits/" in path
        if token == "app-123" and failure == ("commit" if is_commit else "reviews"):
            raise HTTPError(path, 503, "Unavailable", None, None)
        if is_commit:
            return {"commit": {"message": "Fix requested changes"}}
        return [
            {
                "id": 1,
                "user": {"login": "pioneer[bot]"},
                "state": "CHANGES_REQUESTED",
                "submitted_at": "2026-08-10T10:00:00Z",
            }
        ]

    def write(path, token, payload, method):
        original_write(path, token, payload)
        assert method == "PUT"
        if token == "app-123" and failure == "dismissal":
            raise HTTPError(path, 503, "Unavailable", None, None)
        return {}

    ctx.get.side_effect = read
    ctx.post.side_effect = write
    args = (7, "2026-08-10T12:00:00Z", "sha")
    if failure == "token":
        with pytest.raises(RuntimeError, match="App unavailable"):
            await tools.maybe_dismiss_stale_changes_requested_review(ctx.slug, "alpha/root", *args)
    else:
        assert (
            await tools.maybe_dismiss_stale_changes_requested_review(ctx.slug, "alpha/root", *args)
            is None
        )
    assert (
        await tools.maybe_dismiss_stale_changes_requested_review(ctx.slug, "beta/child", *args)
        == "pioneer[bot]"
    )
    assert ctx.lookup.await_args_list == [
        call(ctx.slug, repo=repo, operation=GithubOperation.DISMISS_REVIEW) for repo in TOKENS
    ]
    assert ctx.post.call_args.args[:2] == (
        "/repos/beta/child/pulls/7/reviews/1/dismissals",
        "app-456",
    )
