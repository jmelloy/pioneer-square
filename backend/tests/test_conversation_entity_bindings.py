"""Invariants, API creation, and activity tracking for conversation entity bindings."""

from datetime import UTC, datetime, timedelta

import pytest
from helpers import (
    _sync_session,
    insert_conversation,
    insert_guild,
    insert_task,
    make_auth_token,
    truncate_all,
)
from models import ConversationTask, Message, link_conversation_entity
from sqlalchemy import insert, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import select


@pytest.fixture(autouse=True)
def isolate_bindings(client):
    _, url = client
    truncate_all(url)
    yield
    truncate_all(url)


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"pr_number": 1},
        {"issue_number": 1, "repo": " "},
        {"pr_number": 1, "issue_number": 2, "repo": "acme/widgets"},
        {"task_id": "t-bind", "pr_number": 1, "repo": "acme/widgets"},
    ],
)
def test_database_rejects_invalid_bindings(client, values):
    _, url = client
    insert_guild(url, "g-bind")
    conv = insert_conversation(url, "g-bind")
    insert_task(url, "g-bind", "t-bind")
    with _sync_session(url) as db, pytest.raises(IntegrityError):
        db.execute(insert(ConversationTask).values(conversation_id=conv, **values))


def test_bindings_are_idempotent_and_repo_scoped(client):
    _, url = client
    insert_guild(url, "g-bind")
    conv = insert_conversation(url, "g-bind")
    with _sync_session(url) as db:
        for repo in ("acme/widgets", "acme/widgets", "acme/other"):
            db.execute(link_conversation_entity(conv, pr_number=1, repo=repo))
        db.execute(link_conversation_entity(conv, issue_number=1, repo="acme/widgets"))
        db.commit()
        assert len(db.scalars(select(ConversationTask)).all()) == 3


@pytest.mark.parametrize("sender", ["user", "foreman"])
def test_messages_refresh_and_reactivate_all_bindings(client, sender):
    _, url = client
    insert_guild(url, "g-bind")
    conv = insert_conversation(url, "g-bind")
    insert_task(url, "g-bind", "t-bind", conversation_id=conv)
    old = datetime.now(UTC) - timedelta(days=40)
    with _sync_session(url) as db:
        db.execute(link_conversation_entity(conv, pr_number=1, repo="acme/widgets"))
        db.execute(
            text("UPDATE conversation_tasks SET last_message_at=:old, archived_at=:old"),
            {"old": old},
        )
        guild_pk = db.scalar(text("SELECT guild_id FROM conversations WHERE id=:id"), {"id": conv})
        now = datetime.now(UTC)
        db.add(
            Message(
                guild_id=guild_pk,
                conversation_id=conv,
                from_agent=sender,
                to_agent="foreman",
                content="More work",
                message_type="chat",
                created_at=now,
            )
        )
        db.commit()
        rows = db.scalars(select(ConversationTask)).all()
        assert len(rows) == 2
        assert all(row.last_message_at == now and row.archived_at is None for row in rows)


@pytest.mark.parametrize(
    "sender,message_type,role,source",
    [
        ("worker", "activity", None, "web"),
        ("github", "activity", None, "github"),
        ("system", "chat", None, "web"),
        ("foreman", "chat", "tool_use", "web"),
        ("foreman", "chat", "tool_result", "web"),
        ("foreman", "chat", None, "foreman-automated"),
    ],
)
def test_system_messages_do_not_refresh_or_reactivate_bindings(
    client, sender, message_type, role, source
):
    _, url = client
    insert_guild(url, "g-bind")
    conv = insert_conversation(url, "g-bind")
    old = datetime.now(UTC) - timedelta(days=40)
    with _sync_session(url) as db:
        db.execute(link_conversation_entity(conv, pr_number=1, repo="acme/widgets"))
        db.execute(link_conversation_entity(conv, issue_number=1, repo="acme/widgets"))
        db.execute(text("UPDATE conversation_tasks SET last_message_at=:old"), {"old": old})
        db.execute(
            text("UPDATE conversation_tasks SET archived_at=:old WHERE pr_number IS NOT NULL"),
            {"old": old},
        )
        guild_pk = db.scalar(text("SELECT guild_id FROM conversations WHERE id=:id"), {"id": conv})
        db.add(
            Message(
                guild_id=guild_pk,
                conversation_id=conv,
                from_agent=sender,
                to_agent="user",
                content="Background update",
                message_type=message_type,
                role=role,
                source=source,
                created_at=datetime.now(UTC),
            )
        )
        db.commit()
        rows = db.scalars(select(ConversationTask)).all()
        assert len(rows) == 2
        assert all(row.last_message_at == old for row in rows)
        assert all(row.archived_at == (old if row.pr_number else None) for row in rows)


@pytest.mark.parametrize(
    "values",
    [
        {"pr_number": 42, "repo": "acme/widgets"},
        {"issue_number": 42, "repo": "acme/widgets"},
        {"task_id": "t-bind"},
    ],
)
def test_create_binding_endpoint(client, values):
    http, url = client
    insert_guild(url, "g-bind")
    token = make_auth_token(url)
    conv = insert_conversation(url, "g-bind", "gh-user-test")
    insert_task(url, "g-bind", "t-bind")
    endpoint = f"/api/guilds/g-bind/conversations/{conv}/bindings"
    for _ in range(2):
        response = http.post(endpoint, json=values, headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 204, response.text
    with _sync_session(url) as db:
        assert len(db.scalars(select(ConversationTask)).all()) == 1


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"pr_number": 1},
        {"pr_number": 0, "repo": "acme/widgets"},
        {"pr_number": 1, "issue_number": 1, "repo": "acme/widgets"},
    ],
)
def test_create_binding_rejects_invalid_payload(client, values):
    http, url = client
    insert_guild(url, "g-bind")
    token = make_auth_token(url)
    conv = insert_conversation(url, "g-bind")
    response = http.post(
        f"/api/guilds/g-bind/conversations/{conv}/bindings",
        json=values,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 422


def test_issue_conversations_use_only_exact_bindings(client):
    http, url = client
    insert_guild(url, "g-bind")
    insert_guild(url, "g-other")
    token = make_auth_token(url)
    expected = [insert_conversation(url, "g-bind") for _ in range(4)]
    with _sync_session(url) as db:
        for conv in expected:
            db.execute(link_conversation_entity(conv, issue_number=15, repo="acme/widgets"))
        for guild, issue, repo in [
            ("g-bind", 151, "acme/widgets"),
            ("g-bind", 15, "acme/other"),
            ("g-other", 15, "acme/widgets"),
        ]:
            conv = insert_conversation(url, guild)
            db.execute(link_conversation_entity(conv, issue_number=issue, repo=repo))
        db.commit()
    response = http.post(
        "/api/guilds/g-bind/issue-conversations",
        json={"repo": "acme/widgets", "issue_number": 15},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    assert {c["id"] for c in response.json()} == set(expected)


@pytest.mark.parametrize("endpoint", ["detail", "list"])
def test_conversations_expose_only_explicit_issue_links_including_archived(client, endpoint):
    http, url = client
    insert_guild(url, "g-bind")
    insert_guild(url, "g-other")
    token = make_auth_token(url)
    headers = {"Authorization": f"Bearer {token}"}
    conv = insert_conversation(url, "g-bind")
    unlinked = insert_conversation(url, "g-bind")
    other = insert_conversation(url, "g-other")
    insert_task(
        url,
        "g-bind",
        "t-bind",
        conversation_id=unlinked,
        issue_number=99,
        issue_repo="acme/widgets",
    )
    archived_at = datetime.now(UTC) - timedelta(days=40)
    with _sync_session(url) as db:
        db.execute(link_conversation_entity(conv, issue_number=15, repo="acme/widgets"))
        db.add(
            ConversationTask(
                conversation_id=conv,
                issue_number=15,
                repo="acme/other",
                archived_at=archived_at,
            )
        )
        db.execute(link_conversation_entity(unlinked, pr_number=15, repo="acme/widgets"))
        db.execute(link_conversation_entity(other, issue_number=999, repo="private/repo"))
        db.commit()
    path = "/api/guilds/g-bind/conversations"
    if endpoint == "detail":
        responses = [http.get(f"{path}/{id}", headers=headers) for id in (conv, unlinked)]
        assert all(response.status_code == 200 for response in responses)
        conversations = [response.json() for response in responses]
    else:
        response = http.get(path, headers=headers)
        assert response.status_code == 200, response.text
        conversations = response.json()
    by_id = {conversation["id"]: conversation for conversation in conversations}
    assert set(by_id) == {conv, unlinked}
    assert by_id[conv]["linked_issues"] == [
        {"repo": "acme/other", "issue_number": 15},
        {"repo": "acme/widgets", "issue_number": 15},
    ]
    assert by_id[unlinked]["linked_issues"] == []
    assert http.get(f"{path}/{other}", headers=headers).status_code == 404
    with _sync_session(url) as db:
        archived = db.scalars(
            select(ConversationTask).where(ConversationTask.archived_at.is_not(None))
        ).one()
        assert archived.archived_at == archived_at


def test_issue_conversations_create_missing_binding_once(client):
    http, url = client
    insert_guild(url, "g-bind")
    token = make_auth_token(url)
    headers = {"Authorization": f"Bearer {token}"}
    responses = [
        http.post(
            "/api/guilds/g-bind/issue-conversations",
            json={"repo": "acme/widgets", "issue_number": 15},
            headers=headers,
        )
        for _ in range(2)
    ]
    assert all(r.status_code == 200 for r in responses)
    assert len(responses[0].json()) == 1
    assert responses[0].json() == responses[1].json()
    assert responses[0].json()[0]["user_id"] is None
    assert responses[0].json()[0]["linked_issues"] == [{"repo": "acme/widgets", "issue_number": 15}]
    with _sync_session(url) as db:
        binding = db.scalars(select(ConversationTask)).one()
        assert binding.issue_number == 15
        assert binding.repo == "acme/widgets"
        assert binding.conversation_id == responses[0].json()[0]["id"]


@pytest.mark.parametrize(
    "body",
    [
        {"repo": "acme/widgets", "issue_number": 0},
        {"repo": "invalid", "issue_number": 15},
        {"repo": "acme/widgets"},
    ],
)
def test_issue_conversations_validate_issue_identity(client, body):
    http, url = client
    insert_guild(url, "g-bind")
    token = make_auth_token(url)
    response = http.post(
        "/api/guilds/g-bind/issue-conversations",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 422
    with _sync_session(url) as db:
        assert not db.scalars(select(ConversationTask)).all()


def test_issue_conversations_require_membership(client):
    http, url = client
    insert_guild(url, "g-bind", owner_user_id="owner")
    token = make_auth_token(url, user_id="outsider", username="outsider")
    response = http.post(
        "/api/guilds/g-bind/issue-conversations",
        json={"repo": "acme/widgets", "issue_number": 15},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403
    with _sync_session(url) as db:
        assert not db.scalars(select(ConversationTask)).all()


def test_binding_cannot_reference_task_from_another_guild(client):
    http, url = client
    insert_guild(url, "g-bind")
    insert_guild(url, "g-other")
    token = make_auth_token(url)
    conv = insert_conversation(url, "g-bind")
    insert_task(url, "g-other", "t-other")
    response = http.post(
        f"/api/guilds/g-bind/conversations/{conv}/bindings",
        json={"task_id": "t-other"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 404
