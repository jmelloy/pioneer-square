import json as _json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    event,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria
from sqlmodel import Field, Relationship, SQLModel, col, select

# Coding agent runners a worker can be configured with. Single source of
# truth for the "tool" enum used across worker registration, task dispatch,
# and the foreman's send_followup/assign_task tool schemas.
VALID_TOOLS = ("pi", "claude", "codex")


def task_conversation_id():
    """Scalar subquery: a task's primary (earliest-linked) conversation id, or NULL.

    Correlates to the enclosing query's ``Task``. Tasks are N:N with
    conversations (#1431); callers routing a single reply use this one.
    """
    return (
        select(ConversationTask.conversation_id)
        .where(col(ConversationTask.task_id) == col(Task.id))
        .order_by(col(ConversationTask.created_at), col(ConversationTask.conversation_id))
        .limit(1)
        .correlate(Task)
        .scalar_subquery()
    )


def task_in_conversation(conversation_id):
    """SQL clause matching tasks linked to *conversation_id* via conversation_tasks."""
    return col(Task.id).in_(
        select(ConversationTask.task_id).where(
            col(ConversationTask.conversation_id) == conversation_id,
            col(ConversationTask.task_id).is_not(None),
        )
    )


def link_conversation_task(conversation_id: int, task_id: str):
    """Idempotent INSERT linking a task to a conversation (no-op if already linked)."""
    return link_conversation_entity(conversation_id, task_id=task_id)


def link_conversation_entity(
    conversation_id: int,
    *,
    task_id: str | None = None,
    pr_number: int | None = None,
    issue_number: int | None = None,
    repo: str | None = None,
):
    """Idempotent INSERT for one entity; database checks enforce the invariant."""
    return (
        pg_insert(ConversationTask)
        .values(
            conversation_id=conversation_id,
            task_id=task_id,
            pr_number=pr_number,
            issue_number=issue_number,
            repo=repo,
            created_at=datetime.now(UTC),
        )
        .on_conflict_do_nothing()
    )


class SoftDeleteMixin(SQLModel):
    """Adds a nullable ``deleted_at`` timestamp for soft-delete semantics.

    NULL means the row is live; a non-NULL value records the UTC instant it
    was soft-deleted. Plain ``unique=True`` constraints don't mix with soft
    deletes — reusing a key after its row is soft-deleted would violate the
    constraint — so tables with a natural key must replace it with a partial
    unique index scoped to ``deleted_at IS NULL`` (see ``Guild.__table_args__``
    for the pattern). Mix this in ahead of ``SQLModel`` in the base list, e.g.
    ``class Foo(SoftDeleteMixin, SQLModel, table=True)``.

    ORM SELECTs (sync or async) exclude deleted rows, including aliases and
    relationship loads. Use ``.execution_options(include_deleted=True)`` to
    opt out. Raw SQL/Core queries and UPDATE/DELETE statements are unchanged.
    ``Session.get`` can return an already-loaded object without querying, so
    this filter is not an identity-map or authorization boundary.
    """

    # NOTE: sa_type (not sa_column) is required here — sa_column would hand every
    # subclass the *same* Column instance, and SQLAlchemy refuses to attach one
    # Column object to more than one Table.
    deleted_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


@event.listens_for(Session, "do_orm_execute")
def _filter_soft_deleted(execute_state: ORMExecuteState) -> None:
    if (
        execute_state.is_select
        and not execute_state.is_column_load
        and not execute_state.is_relationship_load
        and not execute_state.execution_options.get("include_deleted", False)
    ):
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(
                SoftDeleteMixin,
                # SQLModel exposes deleted_at only on mapped subclasses, not the mixin.
                lambda model: model.deleted_at.is_(None) if hasattr(model, "deleted_at") else True,
                include_aliases=True,
            )
        )


class Guild(SoftDeleteMixin, SQLModel, table=True):
    __tablename__ = "guilds"  # type: ignore[assignment]
    __table_args__ = (
        Index(
            "uq_guilds_slug_active",
            "slug",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    slug: str
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    name: str | None = None
    github_user_id: str | None = None
    primary_repo: str | None = None
    # Shared Projects-page browsing list ("owner/repo" names). NULL = never
    # saved (the UI may offer to import a legacy browser-local list); [] = empty.
    browse_repos: list[str] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # GitHub Projects linked to this guild: [{id, name, url, owner, kind}]. NULL = none.
    browse_projects: list[dict] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # HMAC-SHA256 shared secret used to verify GitHub webhook deliveries for
    # this guild. NULL until an owner first requests one via the
    # webhook-secret endpoint.
    webhook_secret: str | None = None
    # A2A AgentCard fields — used to populate /.well-known/agent.json
    description: str | None = None
    url: str | None = None
    version: str | None = None
    # Per-guild foreman AI configuration. NULL = use process defaults.
    foreman_config: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # Guild-level default for the pre-agents.md prompt injected ahead of AGENTS.md.
    # Lowest-precedence source (task override > worker TOML > worker env > guild).
    pre_agents_prompt: str | None = None
    pre_agents_prompt_updated_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class ForemanPollSchedule(SQLModel, table=True):
    __tablename__ = "foreman_poll_schedules"  # type: ignore[assignment]
    __table_args__ = (Index("ix_foreman_poll_due", "next_run_time", "claimed_at"),)

    guild_id: int = Field(foreign_key="guilds.id", primary_key=True, ondelete="CASCADE")
    next_run_time: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    backoff_seconds: float
    claimed_by: str | None = None
    claimed_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    revision: int = 0


class Agent(SQLModel, table=True):
    __tablename__ = "agents"  # type: ignore[assignment]
    __table_args__ = (Index("ix_agents_guild_id_state", "guild_id", "state"),)

    id: str = Field(primary_key=True)
    # guild_id is the integer FK to guilds.id (renamed from guild_pk).
    guild_id: int = Field(foreign_key="guilds.id")
    worker_id: str | None = Field(default=None, foreign_key="workers.id", index=True)
    name: str
    type: str = Field(default="worker", sa_column_kwargs={"server_default": "'worker'"})
    state: str = Field(default="idle", sa_column_kwargs={"server_default": "'idle'"})
    activity: str | None = None
    # Task this agent is currently executing (NULL when idle/offline). Set
    # from worker-emitted agent-state messages; lets the UI map a task row
    # to its agent unambiguously when a worker runs concurrent slots that
    # share a worker_id.
    current_task_id: str | None = None
    joined_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    # UTC instant of the last agent-scoped message received over the WebSocket.
    # Worker-scoped liveness frames update Worker.last_seen instead.
    last_seen: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class Message(SQLModel, table=True):
    __tablename__ = "messages"  # type: ignore[assignment]
    __table_args__ = (
        CheckConstraint("id ~ '^[0-7][0-9A-HJKMNP-TV-Z]{25}$'", name="ck_messages_id_ulid"),
        Index("ix_messages_guild_id_created_at", "guild_id", "created_at"),
        Index(
            "ix_messages_conversation_content_fts",
            text("to_tsvector('english'::regconfig, content)"),
            postgresql_using="gin",
            postgresql_where=text("conversation_id IS NOT NULL"),
        ),
        Index("ix_messages_conversation_id_created_at_id", "conversation_id", "created_at", "id"),
        Index(
            "ix_messages_conversation_plain_senders",
            "conversation_id",
            "from_agent",
            "user_id",
            "created_at",
            "id",
            postgresql_where=text("role IS NULL"),
            postgresql_include=["guild_id"],
        ),
    )

    id: str | None = Field(
        default=None,
        sa_column=Column(
            String(26, collation="C"), primary_key=True, server_default=text("pioneer_ulid()")
        ),
    )
    # guild_id is the integer FK to guilds.id (renamed from guild_pk).
    guild_id: int = Field(foreign_key="guilds.id")
    from_agent: str | None = None
    to_agent: str | None = None
    content: str
    message_type: str
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    user_id: str | None = None  # github_user_id of the sender; NULL for system/worker messages
    role: str | None = None  # "tool_use" | "tool_result" | NULL for plain chat
    meta: str | None = None  # JSON blob with extra WS fields (toolId, toolName, …)
    # Task this message is associated with. NULL for general chat and system messages
    # that are not scoped to a specific task (e.g. worker-online, periodic-check).
    task_id: str | None = Field(default=None, foreign_key="tasks.id", index=True)
    # Origin of a chat message: "web" (browser chat box), "discord" (routed in
    # via discord/router.py), or "api" (posted directly through the REST
    # messages endpoint). Lets the frontend show where a message came from.
    source: str | None = Field(default="web")
    # Owning Conversation (#1271/#1290: Conversation, not Thread, is the core
    # Foreman thread model). NULL for messages that predate message-to-conversation
    # linking or that aren't scoped to any conversation (e.g. GitHub webhook
    # notices). Resolved best-effort, read-only, at persist time — see
    # ``foreman.conversation_service.resolve_conversation_id``.
    conversation_id: int | None = Field(default=None, foreign_key="conversations.id")


# Valid Conversation.status values. "active" conversations accept new
# messages, "archived" ones are read-only in Discord but still resolvable by
# the backend, "closed" ones are done.
THREAD_STATUSES = ("active", "archived", "closed")


class ConversationTask(SQLModel, table=True):
    """A conversation binding to exactly one task, PR, or issue."""

    __tablename__ = "conversation_tasks"  # type: ignore[assignment]
    __table_args__ = (
        CheckConstraint(
            "(task_id IS NOT NULL)::int + (pr_number IS NOT NULL)::int + "
            "(issue_number IS NOT NULL)::int = 1",
            name="ck_conversation_tasks_one_entity",
        ),
        CheckConstraint(
            "(pr_number IS NULL AND issue_number IS NULL) OR "
            "(repo IS NOT NULL AND btrim(repo) <> '')",
            name="ck_conversation_tasks_repo",
        ),
        UniqueConstraint("conversation_id", "task_id", name="uq_conversation_tasks_task"),
        UniqueConstraint("conversation_id", "pr_number", "repo", name="uq_conversation_tasks_pr"),
        UniqueConstraint(
            "conversation_id", "issue_number", "repo", name="uq_conversation_tasks_issue"
        ),
        Index("ix_conversation_tasks_task_id", "task_id"),
        Index("ix_conversation_tasks_pr_repo", "pr_number", "repo"),
        Index("ix_conversation_tasks_issue_repo", "issue_number", "repo"),
        Index("ix_conversation_tasks_archived_at", "archived_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    conversation_id: int = Field(foreign_key="conversations.id", ondelete="CASCADE")
    task_id: str | None = Field(default=None, foreign_key="tasks.id", ondelete="CASCADE")
    pr_number: int | None = None
    issue_number: int | None = None
    repo: str | None = Field(default=None, sa_column=Column(Text))
    last_message_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("now()")),
    )
    archived_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("now()")),
    )


class Conversation(SQLModel, table=True):
    """A logical conversation between a user and the Foreman within a guild.

    The core Foreman thread model (epic #1271, #1299): messages, tasks,
    foreman turns and GitHub events all hang off ``conversation_id``, and
    ``name``/``status``/``discord_thread_id`` are the conversation's
    product lifecycle state. The Discord thread is only a mirror/transport
    detail, bound via ``discord_thread_id`` (see ``discord/thread_mirror.py``).
    """

    __tablename__ = "conversations"  # type: ignore[assignment]
    __table_args__ = (
        Index("ix_conversations_guild_id_user_id", "guild_id", "user_id"),
        Index("ix_conversations_status", "status"),
        Index(
            "ix_conversations_next_check_at",
            "next_check_at",
            "id",
            postgresql_where=text("next_check_at IS NOT NULL"),
        ),
        Index(
            "uq_conversations_guild_kind_guild",
            "guild_id",
            unique=True,
            postgresql_where=text("kind = 'guild'"),
        ),
        Index(
            "ix_conversations_name_fts",
            text("to_tsvector('english'::regconfig, coalesce(name, ''))"),
            postgresql_using="gin",
        ),
        Index(
            "uq_conversations_discord_thread_id_active",
            "discord_thread_id",
            unique=True,
            postgresql_where=text("discord_thread_id IS NOT NULL"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    guild_id: int = Field(foreign_key="guilds.id")
    # github_user_id of the human on this conversation. NULL for
    # system/foreman-initiated conversations with no single human owner.
    user_id: str | None = None
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    # Lifecycle state: display name, status (see THREAD_STATUSES) and the
    # Discord thread mirroring this conversation, if any.
    name: str | None = None
    status: str = Field(default="active", sa_column_kwargs={"server_default": "'active'"})
    discord_thread_id: str | None = None
    next_check_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    # "guild": the one shared conversation per guild for Foreman activity that
    # belongs to no single user. Never auto-archived or checked in on.
    kind: str = Field(default="user", sa_column_kwargs={"server_default": "'user'"})

    tasks: list["Task"] = Relationship(back_populates="conversations", link_model=ConversationTask)


class Thread(SoftDeleteMixin, SQLModel, table=True):
    """Deprecated legacy mirror-history table (#1299).

    Superseded by :class:`Conversation`, which now owns ``name``/``status``/
    ``discord_thread_id``. Core code no longer reads or writes this model;
    it is retained only so historical rows survive, so alembic migrations
    keep working, and so ``discord/router.py`` can still resolve Discord
    bindings created under the old ``"th-..."`` thread ids. Safe to drop in a
    follow-up once no deployed database depends on those bindings.
    """

    __tablename__ = "threads"  # type: ignore[assignment]
    __table_args__ = (
        Index(
            "uq_threads_discord_thread_id_active",
            "discord_thread_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL AND discord_thread_id IS NOT NULL"),
        ),
        Index("ix_threads_conversation_id", "conversation_id"),
        Index("ix_threads_status", "status"),
    )

    id: str = Field(primary_key=True)
    conversation_id: int = Field(foreign_key="conversations.id", index=True)
    # Discord's thread channel ID. NULL until the Discord bot side (#1161)
    # actually creates the thread and reports its id back.
    discord_thread_id: str | None = None
    name: str | None = None
    status: str = Field(default="active", sa_column_kwargs={"server_default": "'active'"})
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class ExternalA2ARequest(SQLModel, table=True):
    """Replay guard and authentication audit for accepted DNSid A2A requests."""

    __tablename__ = "external_a2a_requests"  # type: ignore[assignment]
    __table_args__ = (
        UniqueConstraint(
            "guild_id",
            "sender_fqdn",
            "external_message_id",
            name="uq_external_a2a_sender_message",
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    guild_id: int = Field(foreign_key="guilds.id", index=True)
    replay_key: str = Field(unique=True, index=True)
    external_message_id: str
    sender_fqdn: str = Field(index=True)
    governance_id: str
    dnssec_state: str
    dnsid_status: str
    verified_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    skill: str
    state: str = Field(default="accepted", sa_column_kwargs={"server_default": "'accepted'"})
    message_id: str | None = Field(
        default=None,
        sa_column=Column(String(26, collation="C"), ForeignKey("messages.id")),
    )
    task_id: str | None = Field(default=None, foreign_key="tasks.id", index=True)


class WorkerEnrollment(SQLModel, table=True):
    __tablename__ = "worker_enrollments"  # type: ignore[assignment]
    __table_args__ = (
        Index("ix_worker_enrollment_identity", "guild_id", "issuer", "subject", unique=True),
    )

    id: str = Field(primary_key=True)
    guild_id: int = Field(foreign_key="guilds.id")
    issuer: str
    subject: str
    status: str = "pending"
    repos: str = "[]"
    org: str | None = None
    hostname: str | None = None
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    approved_by: str | None = Field(default=None, foreign_key="users.id")
    worker_id: str | None = Field(default=None, foreign_key="workers.id")


class Worker(SQLModel, table=True):
    __tablename__ = "workers"  # type: ignore[assignment]
    __table_args__ = (
        Index("ix_workers_guild_id_created_at", "guild_id", "created_at"),
        Index("ix_workers_state_last_seen", "state", "last_seen"),
    )

    id: str = Field(primary_key=True)
    # guild_id is the integer FK to guilds.id (renamed from guild_pk).
    guild_id: int = Field(foreign_key="guilds.id")
    repos: str = Field(default="[]", sa_column_kwargs={"server_default": "'[]'"})
    # JSON-serialised list of tool runner names available on this worker (e.g. ["claude", "codex"]).
    tools: str = Field(default="[]", sa_column_kwargs={"server_default": "'[]'"})
    # Optional GitHub org; when set the worker accepts any task targeting <org>/*
    # and clones repos lazily. NULL for workers that use an explicit repos list only.
    org: str | None = None
    state: str = Field(default="idle", sa_column_kwargs={"server_default": "'idle'"})
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    # UTC instant of the last worker-scoped or agent-scoped frame received from
    # this worker process. The backend probes stale workers before marking them
    # and their agents offline.
    last_seen: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # Identity of the human user this worker process runs on behalf of.
    # NULL for legacy/unattributed workers.
    user_id: str | None = Field(default=None, foreign_key="users.id")
    # Bearer token issued at registration; required for fetching guild secrets
    # (Claude credentials, GitHub token) over REST. NULL on legacy rows that
    # predate the auth requirement — those workers must re-register to get a
    # token before they can fetch credentials.
    auth_token: str | None = None
    # Chosen display name, custom label, or ID-derived fallback for legacy workers.
    name: str | None = None
    # A selected avatar records one-time initialization, even if naming fails.
    avatar_id: str | None = None
    avatar_description: str | None = None
    # Docker container id for this worker process (full 64-char hex or short 12-char).
    # NULL for workers started outside of Docker (compose, manual CLI).
    # Used by the lifecycle module to force-kill stale containers on version change.
    container_id: str | None = None
    # Backend version string recorded at spawn time (PIONEER_VERSION env var or git SHA).
    # When a worker with a stale spawned_version (re)connects, the join handler tells it
    # to shut down gracefully; nothing runs at backend startup itself. See worker_lifecycle.
    spawned_version: str | None = None
    # UTC instant the container was successfully started (set after containers.run()).
    started_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # UTC instant a graceful-shutdown signal was sent to this worker (set during drain).
    # NULL until the lifecycle module initiates a drain for this worker.
    drain_requested_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # Set to True when the foreman explicitly shuts down this worker via shutdown_worker.
    # Disabled workers are skipped during startup re-spawn so they are not brought back
    # automatically on the next backend restart.
    disabled: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    # AI provider this worker communicates with (e.g. 'anthropic', 'bedrock', 'openai').
    # NULL on legacy rows that predate this column; set during worker-register.
    provider: str | None = None
    # Primary tool runner this worker is configured for (e.g. 'claude', 'pi', 'codex').
    # NULL on legacy rows; set during worker-register.
    tool: str | None = None
    # Env var keys the operator opted this worker's launch out of. The keys are
    # already withheld from the container env; they are recorded here because the
    # worker re-fetches guild/user env at startup from /foreman/env-vars, which
    # would otherwise hand back exactly the credentials that were excluded.
    # NULL/empty = nothing excluded.
    excluded_env_keys: list | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # Hostname of the machine/container running this worker process. Set at
    # HTTP self-registration and refreshed on every worker-register WS message.
    # NULL on legacy rows and rows created before the worker process reports in.
    hostname: str | None = None
    # Live model catalogs reported by this worker, keyed by tool name. Currently
    # populated for pi from `pi --list-models`; credential/env dependent.
    available_models: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))

    # --- Convenience properties for guild spawn defaults ---
    # These expose the guild's default repos/tools/agent_count via the shared
    # guild_id FK.  They are populated by a join to guild_spawn_defaults when
    # the caller uses Worker.with_spawn_defaults(); without the join they fall
    # back to the worker's own repos/tools columns.

    @property
    def default_repos(self) -> list[str]:
        """Guild's default repos list (from guild_spawn_defaults join).

        Falls back to this worker's own repos column when the join wasn't loaded.
        """
        if hasattr(self, "_spawn_defaults_repos") and self._spawn_defaults_repos is not None:
            return _json.loads(self._spawn_defaults_repos)
        return _json.loads(self.repos or "[]")

    @property
    def default_tools(self) -> list[str]:
        """Guild's default tools list (from guild_spawn_defaults join).

        Falls back to this worker's own tools column when the join wasn't loaded.
        """
        if hasattr(self, "_spawn_defaults_tools") and self._spawn_defaults_tools is not None:
            return _json.loads(self._spawn_defaults_tools)
        return _json.loads(self.tools or "[]")

    @property
    def default_agent_count(self) -> int | None:
        """Guild's default agent_count (from guild_spawn_defaults join).

        Returns None when no guild_spawn_defaults row exists or join wasn't loaded.
        """
        if hasattr(self, "_spawn_defaults_agent_count"):
            return self._spawn_defaults_agent_count
        return None

    @classmethod
    def with_spawn_defaults(cls):
        """Return a select() that outer-joins guild_spawn_defaults.

        Usage::

            from sqlmodel import select
            stmt = Worker.with_spawn_defaults().where(Worker.id == worker_id)
            row = (await db.exec(stmt)).one_or_none()
            # row is a tuple: (Worker, gsd_repos, gsd_tools, gsd_agent_count)

        Callers can hydrate the worker's properties via
        ``Worker.hydrate_spawn_defaults(worker, repos, tools, agent_count)``.
        """
        from sqlmodel import select  # noqa: PLC0415

        return select(
            cls,
            GuildSpawnDefaults.repos.label("gsd_repos"),  # type: ignore[attr-defined]
            GuildSpawnDefaults.tools.label("gsd_tools"),  # type: ignore[attr-defined]
            GuildSpawnDefaults.agent_count.label("gsd_agent_count"),  # type: ignore[attr-defined]
        ).outerjoin(
            GuildSpawnDefaults,
            col(GuildSpawnDefaults.guild_id) == col(cls.guild_id),
        )

    @classmethod
    def hydrate_spawn_defaults(
        cls, worker: "Worker", repos: str | None, tools: str | None, agent_count: int | None
    ) -> "Worker":
        """Attach guild_spawn_defaults data to a Worker instance after a join query."""
        worker._spawn_defaults_repos = repos  # noqa: SLF001
        worker._spawn_defaults_tools = tools  # noqa: SLF001
        worker._spawn_defaults_agent_count = agent_count  # noqa: SLF001
        return worker


class Task(SQLModel, table=True):
    __tablename__ = "tasks"  # type: ignore[assignment]
    __table_args__ = (
        Index("ix_tasks_guild_id_finished_at_created_at", "guild_id", "finished_at", "created_at"),
        Index("ix_tasks_state", "state"),
    )

    id: str = Field(primary_key=True)
    worker_id: str | None = Field(
        default=None, foreign_key="workers.id", index=True
    )  # NULL for foreman-owned tasks
    # guild_id is the integer FK to guilds.id (renamed from guild_pk).
    guild_id: int = Field(foreign_key="guilds.id")
    description: str
    tool: str = Field(default="pi", sa_column_kwargs={"server_default": "'pi'"})
    task_type: str = Field(default="standard", sa_column_kwargs={"server_default": "'standard'"})
    model: str | None = None
    provider: str | None = None
    issue_number: int | None = None
    issue_repo: str | None = None
    issue_state: str | None = None
    issue_title: str | None = None
    state: str = Field(default="pending", sa_column_kwargs={"server_default": "'pending'"})
    # Why lifecycle completion occurred, separate from task success/failure.
    completion_reason: str | None = None  # pr_merged | pr_closed_unmerged
    branch: str | None = None
    worktree_path: str | None = None
    pr_url: str | None = None
    # Explicit PR coordinates extracted from pr_url at PR-creation time, so
    # github webhook events can be linked back to the task without fragile
    # URL substring matching at receive time. Both NULL until the worker reports a PR.
    pr_number: int | None = None
    pr_repo: str | None = None
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    # When the task left the active list (NULL = active), independent of issue state.
    finished_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    name: str | None = None
    parent_task_id: str | None = None
    phase: str | None = Field(default="execute", sa_column_kwargs={"server_default": "'execute'"})
    # github_user_id of the human who initiated this task. Used to route
    # worker-driven foreman events (task-complete, etc.) back to the originator's
    # foreman thread in multi-user guilds. NULL on legacy/system tasks.
    user_id: str | None = None
    # Model capability tier this task was dispatched at: "cheap", "standard", or
    # "powerful". Derived from phase+tool at assign_task time. NULL on legacy
    # tasks created before this column existed.
    model_tier: str | None = None
    # Coding agent session/conversation ID reported at task completion
    # (Claude, codex, or pi). Lets send_followup resume the same session when
    # redispatched to the original worker. NULL if the agent didn't report one.
    session_id: str | None = None
    # Deprecated (#1299): no longer written — use ``conversation_id``. Kept
    # only for rows created before the Thread -> Conversation migration.
    thread_id: str | None = Field(default=None, foreign_key="threads.id", index=True)
    # Conversations this task belongs to (#1431, N:N via conversation_tasks).
    # Async sessions can't lazy-load: query via task_in_conversation /
    # task_conversation_id instead of touching this attribute.
    conversations: list[Conversation] = Relationship(
        back_populates="tasks", link_model=ConversationTask
    )


class TaskActionRequest(SQLModel, table=True):
    """Per-user replay guard. Never store the submitted message or instructions."""

    __tablename__ = "task_action_requests"  # type: ignore[assignment]

    user_id: str = Field(primary_key=True)
    request_id: UUID = Field(primary_key=True)
    task_id: str = Field(
        sa_column=Column(
            Text,
            ForeignKey("tasks.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
            nullable=False,
        )
    )
    payload_hash: str
    pending: bool = False


class TaskNotification(SQLModel, table=True):
    """The initiating user's latest result, replaced on each new terminal transition."""

    __tablename__ = "task_notifications"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    task_id: str = Field(foreign_key="tasks.id", ondelete="CASCADE", unique=True)
    user_id: str
    created_at: datetime = Field(sa_type=DateTime(timezone=True))
    read_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


class GithubToken(SQLModel, table=True):
    __tablename__ = "github_tokens"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    github_user_id: str = Field(unique=True)
    github_username: str | None = None
    access_token: str
    token_type: str = Field(default="bearer", sa_column_kwargs={"server_default": "'bearer'"})
    scope: str | None = None
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class UserSession(SQLModel, table=True):
    __tablename__ = "user_sessions"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    token: str = Field(unique=True)
    github_user_id: str = Field(foreign_key="github_tokens.github_user_id")
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class User(SQLModel, table=True):
    __tablename__ = "users"  # type: ignore[assignment]

    # Canonical user id == GitHub numeric id, kept as Text for FK compatibility
    # with the existing github_user_id columns (messages.user_id,
    # guilds.github_user_id, etc).
    id: str = Field(primary_key=True)
    github_id: str = Field(unique=True)
    github_login: str | None = None
    email: str | None = None
    display_name: str | None = None
    avatar_url: str | None = None
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    # True for auto-provisioned Discord bot accounts (see discord/bot_users.py).
    # False for real GitHub-authenticated humans.
    is_bot: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    # For a bot user (is_bot=True), the real human user it is provisioned under —
    # typically the guild's owner at the time the bot first interacted. NULL for
    # human users. Self-referential FK; never chains bot -> bot.
    parent_user_id: str | None = Field(default=None, foreign_key="users.id", index=True)
    # Bot delivery config, populated by discord/bot_users.py at auto-provisioning
    # time (see message_discord_bot in foreman/tools.py). NULL for human users.
    bot_provider: str | None = None  # e.g. "discord"
    discord_channel_id: str | None = None  # preferred channel for bot messages
    bot_metadata: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))


class GuildMember(SoftDeleteMixin, SQLModel, table=True):
    __tablename__ = "guild_members"  # type: ignore[assignment]
    __table_args__ = (
        Index("ix_guild_members_guild_id_role", "guild_id", "role"),
        # Partial unique index (not a plain unique constraint): a removed
        # member is soft-deleted rather than dropped, and re-adding them
        # later must be allowed to reuse the (guild_id, user_id) pair.
        Index(
            "uq_guild_members_guild_id_user_id_active",
            "guild_id",
            "user_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    # guild_id is the integer FK to guilds.id (renamed from guild_pk).
    guild_id: int = Field(foreign_key="guilds.id")
    user_id: str = Field(foreign_key="users.id")
    role: str = Field(
        default="member", sa_column_kwargs={"server_default": "'member'"}
    )  # owner | member | viewer
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class GuildInvite(SQLModel, table=True):
    __tablename__ = "guild_invites"  # type: ignore[assignment]
    __table_args__ = (Index("ix_guild_invites_guild_id_status", "guild_id", "status"),)

    id: int | None = Field(default=None, primary_key=True)
    guild_id: int = Field(foreign_key="guilds.id")
    # Exactly one of github_login / github_id is non-null, depending on what the inviter typed.
    github_login: str | None = None  # GitHub username (stored lowercase)
    github_id: str | None = None  # GitHub numeric user ID
    role: str = Field(
        default="member", sa_column_kwargs={"server_default": "'member'"}
    )  # owner | member | viewer
    invited_by: str = Field(foreign_key="users.id")
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    # pending | accepted | cancelled
    status: str = Field(default="pending", sa_column_kwargs={"server_default": "'pending'"})


class TaskLog(SQLModel, table=True):
    __tablename__ = "task_logs"  # type: ignore[assignment]
    __table_args__ = (
        CheckConstraint("id ~ '^[0-7][0-9A-HJKMNP-TV-Z]{25}$'", name="ck_task_logs_id_ulid"),
        Index("ix_task_logs_task_id_id", "task_id", "id"),
        Index("ix_task_logs_task_id_timestamp_id", "task_id", "timestamp", "id"),
        Index("ix_task_logs_worker_id_id", "worker_id", "id"),
        Index("ix_task_logs_agent_id_id", "agent_id", "id"),
        Index(
            "ix_task_logs_task_line_fts",
            text("to_tsvector('english'::regconfig, line)"),
            postgresql_using="gin",
            postgresql_where=text("task_id IS NOT NULL"),
        ),
    )

    id: str | None = Field(
        default=None,
        sa_column=Column(
            String(26, collation="C"), primary_key=True, server_default=text("pioneer_ulid()")
        ),
    )
    task_id: str | None = Field(default=None, foreign_key="tasks.id")
    timestamp: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    line: str
    worker_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    data: str | None = None  # JSON: full tool input/output for click-to-expand
    # Semantic line type (worker/auth/claude/thinking/…) so the frontend can
    # style logs without parsing text prefixes. NULL = default agent output.
    level: str | None = None


class GuildKey(SQLModel, table=True):
    __tablename__ = "guild_keys"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    # guild_id is the integer FK to guilds.id (renamed from guild_pk).
    guild_id: int = Field(foreign_key="guilds.id", unique=True)
    key_id: str  # "kid" in JWK
    public_key_pem: str
    private_key_pem: str
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    # When set, served verbatim at /.well-known/jwks.json instead of the
    # auto-generated key. Stored as JSON text ({"keys": [...]}).
    custom_jwks: str | None = None
    # Private key in JWK format for backend signing; never served publicly.
    private_key_jwk: str | None = None


class ApiRequestLog(SQLModel, table=True):
    """Record of one Anthropic messages.create() call made by the foreman.

    Metadata (attribution, tokens, timestamps) is queryable here; the full request/response
    bodies are archived to private S3 and referenced by object key. Created before the call
    and updated after with request_id, response reference, token usage, stop_reason, and
    completed_at. Linked from foreman_turns.request_id (FK to this table's id).
    """

    __tablename__ = "api_request_log"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    # Anthropic x-request-id response header; set after the call completes.
    request_id: str | None = Field(default=None, unique=True)
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    completed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    model: str
    # Payloads live in private S3 (see api_audit_store.py); the *_object_* columns are the
    # references. The inline JSON columns below are LEGACY: populated only for rows written
    # before archival, or when S3 is unconfigured / an upload failed. Readers fall back to them.
    request_object_key: str | None = None  # gzip JSON {system, messages, extra, conversation_id}
    request_object_bytes: int | None = None
    request_sha256: str | None = None
    response_object_key: str | None = None  # gzip JSON of the response body
    response_object_bytes: int | None = None
    response_sha256: str | None = None
    # LEGACY inline: list of system content blocks sent.
    system: list | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # LEGACY inline: full outbound messages array.
    messages: list | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # LEGACY inline: response body from Anthropic (model_dump() of the SDK Message object).
    response: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # One run can make several API calls; historical runs remain unassigned.
    foreman_run_id: str | None = Field(default=None, index=True)
    provider: str | None = None
    api_method: str | None = None
    region: str | None = None
    provider_latency_ms: float | None = None
    elapsed_ms: float | None = None
    elapsed_ms_source: str | None = None
    http_status: int | None = None
    outcome: str | None = None
    error_code: str | None = None
    # Provider JSON before normalization; bulky bodies use S3 with inline fallback.
    raw_usage: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    raw_request: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    raw_request_object_key: str | None = None
    raw_request_object_bytes: int | None = None
    raw_request_sha256: str | None = None
    raw_response: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    raw_response_object_key: str | None = None
    raw_response_object_bytes: int | None = None
    raw_response_sha256: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    stop_reason: str | None = None
    # Conversation whose context was sent in this API call; absent for maintenance runs.
    conversation_id: int | None = Field(default=None, foreign_key="conversations.id")
    # Task this API call was made on behalf of (nullable; foreman may handle multiple tasks).
    task_id: str | None = Field(default=None, foreign_key="tasks.id")
    # Guild this call was made for (int FK to guilds.id; nullable — pre-existing
    # rows and any call where the guild can't be resolved leave it NULL).
    guild_id: int | None = Field(default=None, foreign_key="guilds.id")
    # github_user_id of the human this call was made on behalf of; NULL for
    # system/worker-driven calls. No FK, matching tasks.user_id / messages.user_id.
    user_id: str | None = None
    # What triggered the foreman run this call belongs to — the
    # foreman.triggers.trigger_foreman event vocabulary (periodic-check, chat,
    # task-complete, followup-done,
    # needs-input, worker-online/offline, claude-auth) plus github-event and
    # user-followup. Lets usage be attributed by trigger source. Nullable:
    # pre-existing rows and any run whose entry point didn't pass one stay NULL.
    trigger: str | None = None
    # LEGACY inline: extra API parameters (max_tokens, tools list, tool_choice, etc.).
    extra: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))


class ForemanTurn(SQLModel, table=True):
    __tablename__ = "foreman_turns"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    # guild_id is the integer FK to guilds.id (renamed from guild_pk).
    guild_id: int = Field(foreign_key="guilds.id")
    user_id: str
    role: str  # "user" | "assistant" | "system"
    content_json: str  # JSON-serialized content blocks
    # 1 if this "user" turn carries tool_results (not human input); 0 otherwise
    is_tool_response: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    # For tool_result turns: id of the assistant turn whose tool_use blocks this answers
    parent_id: int | None = Field(default=None, foreign_key="foreman_turns.id")
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    # FK to api_request_log.id for the API call that produced this assistant turn.
    # NULL on user/system turns and on turns predating this column.
    request_id: int | None = Field(default=None, foreign_key="api_request_log.id")
    # Task this turn was produced for (mirrors api_request_log.task_id for convenience).
    task_id: str | None = Field(default=None, foreign_key="tasks.id")
    # Owning Conversation (#1271). Nullable during the migration window;
    # backfilled best-effort from (guild_id, user_id) for existing rows — see
    # Message.conversation_id. History (foreman.history.ConversationHistory)
    # scopes by conversation_id when the caller has one resolved (#1279),
    # falling back to (guild_id, user_id) for rows this column is still NULL
    # on (a Conversation is 1:1 with (guild_id, user_id), so that fallback
    # can't leak another conversation's turns in).
    conversation_id: int | None = Field(default=None, foreign_key="conversations.id", index=True)

    # History fetch filters on conversation_id, OR-falling-back to
    # (guild_id, user_id) for unstamped legacy rows (#1279), and orders by id
    # DESC; the trailing id on each index lets Postgres satisfy the ORDER BY
    # via a backward index scan either way.
    __table_args__ = (
        Index("ix_foreman_turns_guild_id_user_id_id", "guild_id", "user_id", "id"),
        Index("ix_foreman_turns_conversation_id_id", "conversation_id", "id"),
    )


class ForemanCheckpoint(SQLModel, table=True):
    """Immutable derived memory; source ForemanTurn rows remain authoritative."""

    __tablename__ = "foreman_checkpoints"
    __table_args__ = (
        UniqueConstraint("conversation_id", "generation", name="uq_foreman_checkpoint_generation"),
    )

    id: int | None = Field(default=None, primary_key=True)
    guild_id: int = Field(foreign_key="guilds.id")
    conversation_id: int = Field(foreign_key="conversations.id")
    generation: int
    predecessor_id: int | None = Field(default=None, foreign_key="foreman_checkpoints.id")
    renderer_version: int
    source_start_id: int
    source_end_id: int
    source_count: int
    source_digest: str
    summary_json: str
    model: str
    prompt_version: str
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class GithubAppLifecycleDelivery(SQLModel, table=True):
    __tablename__ = "github_app_lifecycle_deliveries"

    delivery_id: str = Field(primary_key=True)


class GithubAppPollState(SQLModel, table=True):
    __tablename__ = "github_app_poll_states"

    installation_id: str = Field(primary_key=True)
    retry_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class GithubReconciliation(SQLModel, table=True):
    """Last complete observation, partitioned by installation rather than guild."""

    __tablename__ = "github_reconciliations"

    installation_id: str = Field(primary_key=True)
    repo: str = Field(primary_key=True)
    kind: str = Field(primary_key=True)
    number: int = Field(primary_key=True)
    snapshot: dict = Field(sa_column=Column(JSONB, nullable=False))
    last_synced_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class GithubAppInstallation(SQLModel, table=True):
    """Authenticated App inventory; never creates or binds guilds automatically."""

    __tablename__ = "github_app_installations"

    installation_id: str = Field(primary_key=True)
    account: str = Field(default="", sa_column_kwargs={"server_default": ""})
    repository_selection: str = Field(default="all", sa_column_kwargs={"server_default": "all"})
    permissions: dict = Field(
        default_factory=dict,
        sa_column=Column(JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    )
    repositories_synced_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    active: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})


class GuildGithubAppInstallation(SQLModel, table=True):
    __tablename__ = "guild_github_app_installations"

    guild_id: int = Field(foreign_key="guilds.id", primary_key=True, ondelete="CASCADE")
    installation_id: str = Field(
        foreign_key="github_app_installations.installation_id", primary_key=True, ondelete="CASCADE"
    )
    position: int


class GithubInstallationRepository(SQLModel, table=True):
    __tablename__ = "github_installation_repositories"

    installation_id: str = Field(
        foreign_key="github_app_installations.installation_id", primary_key=True, ondelete="CASCADE"
    )
    full_name: str = Field(primary_key=True)
    payload: dict = Field(sa_column=Column(JSONB, nullable=False))


class GithubEvent(SQLModel, table=True):
    __tablename__ = "github_events"  # type: ignore[assignment]
    __table_args__ = (
        Index("ix_github_events_guild_repo_pr_id", "guild_id", "repo", "pr_number", "id"),
        Index("uq_github_events_guild_delivery", "guild_id", "delivery_id", unique=True),
    )

    id: int | None = Field(default=None, primary_key=True)
    # guild_id is the integer FK to guilds.id (renamed from guild_pk).
    guild_id: int = Field(foreign_key="guilds.id")
    # task_id is nullable because an event may arrive before we've linked the
    # PR to a task (e.g. webhook fires for a manually-opened PR).
    task_id: str | None = Field(default=None, foreign_key="tasks.id")
    # Owning Conversation (#1271), copied from the linked task's
    # conversation_id at webhook-ingest time. NULL whenever task_id is NULL
    # or the task predates the conversation_id backfill.
    conversation_id: int | None = Field(default=None, foreign_key="conversations.id", index=True)
    # One App delivery may fan out to several guilds; unique within each guild.
    delivery_id: str
    event_type: str
    action: str | None = None
    repo: str  # owner/repo
    pr_number: int | None = None
    pr_url: str | None = None
    sender_login: str | None = None
    sender_avatar_url: str | None = None
    payload_json: str
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class GithubIssue(SQLModel, table=True):
    """Local cache of a GitHub issue's state, upserted from webhooks and backfill.

    Unique on (repo, number) so upserts are idempotent across both the
    webhook receiver and scripts/backfill_github_cache.py. ``raw`` retains
    the full GitHub payload so future fields don't require a migration.
    """

    __tablename__ = "github_issues"  # type: ignore[assignment]
    __table_args__ = (
        Index("uq_github_issues_repo_number", "repo", "number", unique=True),
        Index("ix_github_issues_repo_state", "repo", "state"),
    )

    id: int | None = Field(default=None, primary_key=True)
    # Owning Conversation (#1271/#1277), stamped from the linked task's
    # conversation_id (matched via Task.issue_repo/issue_number) the first
    # time a webhook or backfill upserts this row. NULL until some task
    # links to this issue with a resolvable conversation.
    conversation_id: int | None = Field(default=None, foreign_key="conversations.id", index=True)
    repo: str  # "owner/repo"
    number: int
    title: str
    body: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    state: str  # "open" | "closed"
    assignees: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    labels: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    milestone: str | None = None
    author: str | None = None
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    closed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    raw: dict = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    # When we last polled GitHub for this row — distinct from ``updated_at``,
    # which is GitHub's own timestamp for when *its* state last changed. Lets
    # the periodic refresh sweep (foreman.runner) throttle refetches.
    last_refreshed_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    )


class GithubProjectItem(SQLModel, table=True):
    """Membership of a cached issue (``github_issues``) in a linked GitHub Project (#1513).

    Synced from Projects v2 by ``github_projects.sync_project``; the issue's own
    fields live in ``github_issues``, this row only records which project holds it
    and the project's Status column value.
    """

    __tablename__ = "github_project_items"  # type: ignore[assignment]
    __table_args__ = (
        Index(
            "uq_github_project_items_project_repo_number",
            "project_id",
            "repo",
            "number",
            unique=True,
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    project_id: str  # GitHub node id (Projects v2), as stored in guilds.browse_projects
    repo: str  # "owner/repo"
    number: int
    status: str | None = None  # Projects v2 "Status" single-select value
    position: int = 0  # order within the project, as GitHub returned it
    synced_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    )


class GithubRepositorySync(SQLModel, table=True):
    """Start of each repository's last successful reconciliation, retained across restarts."""

    __tablename__ = "github_repository_syncs"  # type: ignore[assignment]

    repo: str = Field(primary_key=True)
    last_synced_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class GithubPullRequest(SQLModel, table=True):
    """Local cache of a GitHub pull request's state, upserted from webhooks and backfill.

    Unique on (repo, number) so upserts are idempotent across both the
    webhook receiver and scripts/backfill_github_cache.py. ``raw`` retains
    the full GitHub payload so future fields don't require a migration.
    """

    __tablename__ = "github_pull_requests"  # type: ignore[assignment]
    __table_args__ = (
        Index("uq_github_pull_requests_repo_number", "repo", "number", unique=True),
        Index("ix_github_pull_requests_repo_state", "repo", "state"),
    )

    id: int | None = Field(default=None, primary_key=True)
    # Owning Conversation (#1271/#1277), stamped from the linked task's
    # conversation_id (matched via Task.pr_repo/pr_number) the first time a
    # webhook or backfill upserts this row. NULL until some task links to
    # this PR with a resolvable conversation.
    conversation_id: int | None = Field(default=None, foreign_key="conversations.id", index=True)
    repo: str  # "owner/repo"
    number: int
    title: str
    body: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    state: str  # "open" | "closed" | "merged"
    merged: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false"))
    )
    draft: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false"))
    )
    head_sha: str | None = None
    head_ref: str | None = None
    base_ref: str | None = None
    author: str | None = None
    assignees: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    labels: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    closed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    merged_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    raw: dict = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    # When we last polled GitHub for this row — distinct from ``updated_at``,
    # which is GitHub's own timestamp for when *its* state last changed. Lets
    # the periodic refresh sweep (foreman.runner) throttle refetches.
    last_refreshed_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    )


class Lock(SQLModel, table=True):
    """Standalone key-value lock table. See lock_service.LockService for usage."""

    __tablename__ = "locks"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    key: str = Field(index=True)
    owner: str | None = None
    acquired_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    expires_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class TaskEvent(SQLModel, table=True):
    """Queued follow-ups and worker questions for a task.

    ``needs-input`` stores the latest question until a task-scoped owner reply,
    worker progress or finalization.

    When send_followup is called on a task that already holds a follow-up lock,
    the call is serialised here instead of spawning a second worker. On lock
    release (task-followup-done) the foreman is re-triggered with the queued
    instructions so it can decide whether to dispatch them.
    """

    __tablename__ = "task_events"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    task_id: str = Field(foreign_key="tasks.id")
    event_type: str  # "pending-followup" or "needs-input"
    payload_json: str  # JSON: follow-up instructions and options, or a question
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class LlmUsage(SQLModel, table=True):
    """Per-API-call usage captured from a worker's headless tool run.

    The worker parses tool output (e.g. ``claude --output-format stream-json``)
    and reports one row per assistant message (``kind="api_call"``) carrying
    that message's ``message.usage``, plus one ``kind="result"`` row per run
    holding the ``result`` event's self-reported aggregate ``usage`` and
    ``total_cost_usd``. Storing both lets the UI compare the per-call sum
    against the tool's self-reported total (the two disagree in practice).
    """

    __tablename__ = "llm_usage"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    # guild_id is the integer FK to guilds.id.
    guild_id: int = Field(foreign_key="guilds.id", index=True)
    # Worker task this usage belongs to (NULL only for ad-hoc reports).
    task_id: str | None = Field(default=None, foreign_key="tasks.id")
    worker_id: str | None = Field(default=None, foreign_key="workers.id")
    # Tool runner that produced this usage (e.g. "claude", "pi", "codex").
    tool: str = Field(default="pi", sa_column_kwargs={"server_default": "'pi'"})
    # Session id for the run this row came from (e.g. Claude session_id from system:init).
    session_id: str | None = None
    # "run_start" (invocation boundary) | "api_call" (assistant usage) | "result".
    kind: str
    # 0-based index of the API call within the task run; NULL for result rows.
    call_index: int | None = None
    # Model id (e.g. "claude-opus-4-8").
    model: str | None = None
    input_tokens: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    output_tokens: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    cache_read_input_tokens: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    cache_creation_input_tokens: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    # Result rows only: self-reported cost/turns/outcome (NULL on api_call rows).
    cost_usd: float | None = None
    num_turns: int | None = None
    stop_reason: str | None = None
    # workspace repo "owner/name" if known.
    repo: str | None = None
    # Free-text label for who reported (worker name / user). NULL if unknown.
    reporter: str | None = None
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class UserSpawnSettings(SQLModel, table=True):
    """Per-user, per-guild spawn-worker preferences (repos, tools, env vars).

    Stored server-side so env var values survive browser sessions without
    being exposed in localStorage.
    """

    __tablename__ = "user_spawn_settings"  # type: ignore[assignment]
    __table_args__ = (
        Index(
            "uq_user_spawn_settings_guild_id_user_id",
            "guild_id",
            "user_id",
            unique=True,
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    guild_id: int = Field(foreign_key="guilds.id")
    user_id: str = Field(foreign_key="users.id")
    # JSON blob: {repos: [...], tools: [...], envVars: [{key, value}, ...]}
    # SECURITY: this column may contain sensitive values (API tokens, credentials,
    # secret env vars). Operators must restrict DB-level read access to this table.
    # TODO: add application-layer encryption for envVars before storing.
    # TODO: tracked in issue #537
    settings_json: str = Field(default="{}", sa_column=Column(Text, server_default="{}"))
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )


class GuildSpawnDefaults(SQLModel, table=True):
    """Per-guild default spawn-worker parameters, curated by the operator.

    One row per guild, written only via the operator-facing spawn-defaults
    endpoint (set_guild_spawn_defaults); worker spawns no longer touch it. The
    foreman's spawn_worker tool falls back to this row when a call omits
    repos/tools/agent_count, so "spawn me a worker" works without restating the
    guild's usual configuration.
    """

    __tablename__ = "guild_spawn_defaults"  # type: ignore[assignment]
    __table_args__ = (Index("uq_guild_spawn_defaults_guild_id", "guild_id", unique=True),)

    id: int | None = Field(default=None, primary_key=True)
    guild_id: int = Field(foreign_key="guilds.id")
    # JSON-serialised list of "owner/repo" strings (same encoding as workers.repos).
    repos: str = Field(default="[]", sa_column=Column(Text, nullable=False, server_default="'[]'"))
    # JSON-serialised list of tool runner names (same encoding as workers.tools).
    tools: str = Field(default="[]", sa_column=Column(Text, nullable=False, server_default="'[]'"))
    # Concurrent agent slots requested at spawn; NULL = worker default.
    agent_count: int | None = None
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class SpawnSettings(SQLModel, table=True):
    """Unified spawn configuration, at two scopes in one table.

    A row with ``user_id IS NULL`` is the guild's baseline; a row with a
    ``user_id`` is that user's override for the same guild. One resolver
    (``spawn_config.resolve_spawn``) layers call-args > user row > guild row >
    process env into the settings a worker container is launched with.

    Supersedes guild_spawn_defaults (repos/tools/agent_count), user_spawn_settings
    (per-user repos/tools/env), and the *worker-facing* slice of
    guilds.foreman_config (forwarded env_vars, tool_env_vars, pi provider/model).
    foreman_config keeps only the foreman's own LLM credentials. There is no
    ``forward`` flag: everything here is by definition worker-bound.
    """

    __tablename__ = "spawn_settings"  # type: ignore[assignment]
    __table_args__ = (
        # One baseline row per guild (user_id NULL) and one override per
        # (guild, user). Two partial unique indexes because NULLs don't collide
        # in a normal unique index.
        Index(
            "uq_spawn_settings_guild_baseline",
            "guild_id",
            unique=True,
            postgresql_where=text("user_id IS NULL"),
        ),
        Index(
            "uq_spawn_settings_guild_user",
            "guild_id",
            "user_id",
            unique=True,
            postgresql_where=text("user_id IS NOT NULL"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    guild_id: int = Field(foreign_key="guilds.id")
    # NULL = guild baseline; set = this user's override for the guild.
    user_id: str | None = Field(default=None, foreign_key="users.id")
    # JSON-serialised list of "owner/repo" strings (same encoding as workers.repos).
    repos: str = Field(default="[]", sa_column=Column(Text, nullable=False, server_default="'[]'"))
    # JSON-serialised list of tool runner names.
    tools: str = Field(default="[]", sa_column=Column(Text, nullable=False, server_default="'[]'"))
    # Concurrent agent slots; NULL = worker default.
    agent_count: int | None = None
    # Worker-facing env vars, {KEY: VALUE}. All are forwarded to the container.
    env_vars: dict = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, server_default=text("'{}'"))
    )
    # Per-tool scoped env, {tool: {KEY: VALUE}} — merged only when that tool spawns.
    tool_env_vars: dict = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, server_default=text("'{}'"))
    )
    # Legacy generic default provider/model for tool runs (superseded by tool_defaults).
    provider: str | None = None
    model: str | None = None
    # Per-tool defaults, e.g. {"pi": {"provider": "bedrock", "model": "..."},
    # "codex": {"model": "gpt-5-codex"}}. Worker-facing, so it belongs here.
    tool_defaults: dict = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, server_default=text("'{}'"))
    )
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class RepositorySetupSettings(SQLModel, table=True):
    """Per-guild, per-repository setup commands run before a task's agent starts.

    Edited through the UI; executed by workers inside repositories acquired for
    the task, after automatic mise installation.
    """

    __tablename__ = "repository_setup_settings"  # type: ignore[assignment]
    __table_args__ = (
        Index("uq_repository_setup_settings_guild_repo", "guild_id", "repo", unique=True),
    )

    id: int | None = Field(default=None, primary_key=True)
    guild_id: int = Field(foreign_key="guilds.id")
    # "owner/repo", stored lowercase so lookups are case-insensitive.
    repo: str = Field(sa_column=Column(Text, nullable=False))
    # Ordered shell command lines.
    setup_commands: list = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False, server_default=text("'[]'")),
    )
    timeout_seconds: int = Field(default=600)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )


class PushToken(SQLModel, table=True):
    """APNs (or, in the future, FCM) device token registered by the iOS app.

    ``token`` is unique because Apple's tokens are globally unique per app
    install — when the same token comes back from a different user it means
    the device was re-provisioned and we overwrite ``user_id``.
    """

    __tablename__ = "push_tokens"

    id: int | None = Field(default=None, primary_key=True)
    token: str = Field(unique=True)
    user_id: str = Field(foreign_key="users.id", index=True)
    platform: str = Field(
        default="ios", sa_column_kwargs={"server_default": "'ios'"}
    )  # ios | (future: android)
    # Per-device alert choices, applied at delivery. Inbox items are unaffected.
    notify_questions: bool = Field(default=True, sa_column_kwargs={"server_default": true()})
    notify_results: bool = Field(default=True, sa_column_kwargs={"server_default": true()})
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    last_seen_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class DiscordThreadBinding(SQLModel, table=True):
    """Persisted mapping from a Pioneer Square subject to a Discord thread channel ID.

    Unifies what used to be three separate tables — ``discord_threads``
    (per-PR/issue), ``discord_task_threads`` (per-task live-stream), and
    ``discord_foreman_threads`` (legacy per-guild-per-day Foreman chat) — into
    one lookup/create path, keyed on ``(subject_type, subject_key)``:

    - ``"issue"``         ``"owner/repo#123"``       one thread per GitHub issue/PR
    - ``"task_stream"``   a bare ``task_id``          one thread per task's live output stream
    - ``"conversation"``  ``"<guild-slug>:<user_id>"`` one thread per user's ad-hoc Foreman
      conversation in a guild (#1161; thread-per-conversation)
    - ``"foreman_daily"``  ``"<guild-slug>:<date>"``  legacy per-guild-per-day Foreman chat (read-only; no longer created)

    ``thread_id`` is also unique: a Discord thread ID Pioneer Square created or
    read always resolves to exactly one subject, which lets inbound routing
    (``discord/router.py``, ``discord/gateway.py``) do a single lookup by
    thread ID regardless of what kind of subject it is bound to.
    """

    __tablename__ = "discord_thread_bindings"  # type: ignore[assignment]
    __table_args__ = (
        Index(
            "uq_discord_thread_bindings_subject",
            "subject_type",
            "subject_key",
            unique=True,
        ),
        Index(
            "uq_discord_thread_bindings_thread_id",
            "thread_id",
            unique=True,
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    subject_type: str
    subject_key: str
    thread_id: str  # Discord channel ID of the thread
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class DiscordChannelGuild(SoftDeleteMixin, SQLModel, table=True):
    """Binds a Discord channel to a Pioneer Square guild for event routing.

    Populated by the ``/join-channel`` slash command (and removed by
    ``/leave-channel``); the event notifier consults this table to decide
    which Discord channel should receive events for a given PS guild,
    instead of relying solely on the flat ``DISCORD_CHANNEL_ID`` env var.
    """

    __tablename__ = "discord_channel_guilds"  # type: ignore[assignment]
    __table_args__ = (
        # Partial unique index: leaving a channel soft-deletes the binding,
        # and re-joining the same channel later must be allowed to reuse the
        # (discord_guild_id, discord_channel_id) pair.
        Index(
            "uq_discord_channel_guilds_guild_channel_active",
            "discord_guild_id",
            "discord_channel_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    discord_guild_id: str  # Discord server (guild) snowflake ID
    discord_channel_id: str  # Discord channel snowflake ID
    ps_guild_id: str  # Pioneer Square guild slug
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class DiscordPendingConnect(SQLModel, table=True):
    """An in-flight account link awaiting redemption — *not* a durable mapping.

    The ``/connect-account`` slash command mints a row here; redeeming it via
    ``POST /api/discord/connect`` (while logged in to Pioneer Square) is what
    creates the lasting ``DiscordAccountLink``. Rows are single-use
    (``used_at`` is stamped on redemption) and expire 15 minutes after
    creation, so anything still here is either pending or spent.
    """

    __tablename__ = "discord_pending_connects"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    token: str = Field(unique=True)  # UUID4 string
    discord_user_id: str  # Discord snowflake ID of the invoking user
    discord_username: str
    expires_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    used_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class DiscordAccountLink(SoftDeleteMixin, SQLModel, table=True):
    """Links a Discord user to a Pioneer Square user account.

    Created by redeeming a ``/connect-account`` token via
    ``POST /api/discord/connect``. Unique on ``discord_user_id`` so a Discord
    account is linked to at most one Pioneer Square user at a time;
    re-linking updates the existing row.
    """

    __tablename__ = "discord_account_links"  # type: ignore[assignment]
    __table_args__ = (
        # Partial unique index: unlinking soft-deletes the row, and
        # re-linking the same Discord account later must be allowed to reuse
        # discord_user_id.
        Index(
            "uq_discord_account_links_discord_user_id_active",
            "discord_user_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    ps_user_id: str = Field(foreign_key="users.id")
    discord_user_id: str
    discord_username: str
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class ModelCatalog(SQLModel, table=True):
    """Persisted snapshot of models.dev provider/model entries.

    Upserted from the models.dev API on startup and periodically refreshed.
    ``(provider, model_id)`` is unique so upserts are idempotent.
    """

    __tablename__ = "model_catalog"  # type: ignore[assignment]
    __table_args__ = (
        Index(
            "uq_model_catalog_provider_model_id",
            "provider",
            "model_id",
            unique=True,
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    provider: str
    model_id: str
    display_name: str
    capabilities: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    raw: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    fetched_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    # Canonical AWS Bedrock model ID or cross-region inference profile ARN
    # (e.g. "us.anthropic.claude-sonnet-4-6-20251001-v1:0"). NULL until the
    # Bedrock enricher resolves it (requires AWS credentials at catalog refresh).
    bedrock_model_id: str | None = Field(default=None, sa_column=Column(Text, nullable=True))


class Artifact(SQLModel, table=True):
    """A file (image, HTML report, text, PDF) stored in S3 and referenced from tasks/messages."""

    __tablename__ = "artifacts"  # type: ignore[assignment]

    id: str = Field(sa_column=Column(Text, primary_key=True))  # uuid4 string
    guild_id: int | None = Field(default=None, foreign_key="guilds.id", index=True)
    key: str = Field(sa_column=Column(Text, nullable=False))
    url: str = Field(sa_column=Column(Text, nullable=False))
    content_type: str = Field(sa_column=Column(Text, nullable=False))
    # image | html | text | pdf — how clients render it; derived from content_type.
    type: str = Field(
        default="image", sa_column=Column(Text, nullable=False, server_default="image")
    )
    size_bytes: int
    uploaded_by_worker_id: str | None = Field(default=None, foreign_key="workers.id")
    task_id: str | None = Field(default=None, foreign_key="tasks.id", index=True)
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
