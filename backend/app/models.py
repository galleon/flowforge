import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, Enum, Float, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy import false as sa_false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Role(str, enum.Enum):
    admin = "admin"
    editor = "editor"
    viewer = "viewer"


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    full_name: Mapped[str | None] = mapped_column(String(200))
    hashed_password: Mapped[str] = mapped_column(String(200))
    role: Mapped[Role] = mapped_column(Enum(Role, native_enum=False), default=Role.viewer)
    is_active: Mapped[bool] = mapped_column(default=True)
    dashboard: Mapped[dict | None] = mapped_column(JSON)  # Overview page layout; None: the default one
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApiToken(Base):
    """A personal API token: signs its user in without a password (scripts, MCP clients).
    Stored as a SHA-256 hash; the token itself is shown once, when created."""

    __tablename__ = "api_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    user: Mapped[User] = relationship(lazy="joined")
    name: Mapped[str] = mapped_column(String(100))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    prefix: Mapped[str] = mapped_column(String(16))  # first characters, to recognise it in a list
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OAuthClient(Base):
    """An app that signs users in to the MCP server with OAuth (#20): registered by the app itself
    (dynamic client registration) or known by the URL of its client metadata document."""

    __tablename__ = "oauth_clients"

    id: Mapped[str] = mapped_column(String(500), primary_key=True)  # the client_id
    name: Mapped[str] = mapped_column(String(200))
    client_uri: Mapped[str | None] = mapped_column(String(500))
    redirect_uris: Mapped[list] = mapped_column(JSON)
    secret_hash: Mapped[str | None] = mapped_column(String(64))  # None: a public client (PKCE only)
    auth_method: Mapped[str] = mapped_column(String(40), default="none")
    from_metadata: Mapped[bool] = mapped_column(default=False)  # its id is a metadata document URL
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # first grant; None: prunable
    blocked: Mapped[bool] = mapped_column(default=False, server_default=sa_false())


class OAuthRequest(Base):
    """Pending consent. The browser receives only a random, single-use handle."""

    __tablename__ = "oauth_requests"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("oauth_clients.id", ondelete="CASCADE"), index=True)
    fields: Mapped[dict] = mapped_column(JSON)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OAuthCode(Base):
    """An authorization code: given once, exchanged once, within a few minutes."""

    __tablename__ = "oauth_codes"

    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("oauth_clients.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    redirect_uri: Mapped[str | None] = mapped_column(Text)  # None: not in the request, not checked at the token
    code_challenge: Mapped[str] = mapped_column(String(128))
    resource: Mapped[str] = mapped_column(String(500))
    scope: Mapped[str] = mapped_column(String(200))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OAuthGrant(Base):
    """A connected app: a user allowed a client in. Its refresh token is rotated on each use;
    deleting the grant signs the app out (its access tokens stop at once)."""

    __tablename__ = "oauth_grants"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    client_id: Mapped[str] = mapped_column(ForeignKey("oauth_clients.id", ondelete="CASCADE"), index=True)
    client: Mapped[OAuthClient] = relationship(lazy="joined")
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    user: Mapped[User] = relationship(lazy="joined")
    resource: Mapped[str] = mapped_column(String(500))
    scope: Mapped[str] = mapped_column(String(200))
    code_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    refresh_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    previous_refresh_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # pushed back on each refresh


class Service(Base):
    """A registered service = manifest (contract) + adapter settings."""

    __tablename__ = "services"
    __table_args__ = (UniqueConstraint("name", "version", name="uq_service_name_version"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), index=True)
    version: Mapped[str] = mapped_column(String(50))
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    mode: Mapped[str] = mapped_column(String(10))
    tags: Mapped[list] = mapped_column(JSON, default=list)
    manifest: Mapped[dict] = mapped_column(JSON)

    adapter: Mapped[str] = mapped_column(String(20))
    adapter_config: Mapped[dict] = mapped_column(JSON, default=dict)
    # Bearer token used to call the service, Fernet-encrypted.
    auth_token_enc: Mapped[str | None] = mapped_column(Text)

    owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    owner: Mapped[User | None] = relationship(lazy="joined")

    last_health: Mapped[str | None] = mapped_column(String(20))  # ok | down | None
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Workflow(Base):
    """A workflow: an editable draft graph plus immutable published versions."""

    __tablename__ = "workflows"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    draft: Mapped[dict] = mapped_column(JSON)
    latest_version: Mapped[int | None] = mapped_column()

    owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    owner: Mapped[User | None] = relationship(lazy="joined")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WorkflowVersion(Base):
    """A published, immutable snapshot of a workflow graph."""

    __tablename__ = "workflow_versions"
    __table_args__ = (UniqueConstraint("workflow_id", "version", name="uq_workflow_version"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workflow_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflows.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column()
    graph: Mapped[dict] = mapped_column(JSON)
    comment: Mapped[str] = mapped_column(Text, default="")
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_by: Mapped[User | None] = relationship(lazy="joined")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Instance(Base):
    """A saved way to run a workflow: version, parameters, per-node config overrides and secrets.

    Secrets are encrypted at rest and never returned by the API; the worker decrypts them just
    before calling a service, so they never travel through the workflow engine either.
    """

    __tablename__ = "instances"
    __table_args__ = (UniqueConstraint("workflow_id", "name", name="uq_instance_name"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workflow_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflows.id", ondelete="CASCADE"), index=True)
    workflow: Mapped[Workflow] = relationship(lazy="joined")
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text, default="")
    version: Mapped[int | None] = mapped_column(Integer)  # None: always the latest published version
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    config: Mapped[dict] = mapped_column(JSON, default=dict)  # {node_id: {field: value}}
    secrets_enc: Mapped[dict] = mapped_column(JSON, default=dict)  # {node_id: {field: encrypted value}}
    # Webhook trigger: SHA-256 of the secret token in its URL (the token itself is shown once).
    webhook_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    webhook_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Offered as a tool by Flowforge's MCP server (/api/mcp), to signed-in editors.
    mcp_enabled: Mapped[bool] = mapped_column(default=False, server_default=sa_false())
    # Chat assistant: signed-in users talk to it in Chat; with a public key, anyone with the link or
    # the widget does (anonymous visitors). chat_settings: title, welcome, placeholder.
    chat_enabled: Mapped[bool] = mapped_column(default=False, server_default=sa_false())
    chat_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    chat_settings: Mapped[dict | None] = mapped_column(JSON, default=dict)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    owner: Mapped[User | None] = relationship(lazy="joined")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Schedule(Base):
    """Runs an instance on a cron schedule (a Temporal schedule, id `schedule-<id>`, mirrors it)."""

    __tablename__ = "schedules"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    instance_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("instances.id", ondelete="CASCADE"), index=True)
    instance: Mapped[Instance] = relationship(lazy="joined")
    cron: Mapped[str] = mapped_column(String(200))
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    overlap: Mapped[str] = mapped_column(String(20), default="skip")  # skip | buffer_one | allow_all
    paused: Mapped[bool] = mapped_column(default=False)
    note: Mapped[str] = mapped_column(Text, default="")
    owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    owner: Mapped[User | None] = relationship(lazy="joined")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AIModel(Base):
    """A model endpoint declared by an admin (gemma4 on a NIM, embedgemma2 on vLLM, Voyage AI…).
    Services pick one by name in a config field marked `x-model`; the worker hands them its
    address and key at call time. The platform checks it regularly."""

    __tablename__ = "ai_models"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(20))  # chat | embedding
    protocol: Mapped[str] = mapped_column(String(20))  # openai | voyage
    base_url: Mapped[str] = mapped_column(String(500))
    model: Mapped[str] = mapped_column(String(200))  # model id at the endpoint
    description: Mapped[str] = mapped_column(Text, default="")
    api_key_enc: Mapped[str | None] = mapped_column(Text)
    dims: Mapped[int | None] = mapped_column(Integer)  # embeddings: vector size, learnt on check
    query_prefix: Mapped[str] = mapped_column(Text, default="")  # embeddings: prepended to queries
    document_prefix: Mapped[str] = mapped_column(Text, default="")  # … and to documents
    # USD per million tokens: {input, output, cache_read, cache_write}; None: not priced
    prices: Mapped[dict | None] = mapped_column(JSON)
    last_health: Mapped[str | None] = mapped_column(String(20))  # ok | down | None
    last_error: Mapped[str | None] = mapped_column(Text)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class NodeCache(Base):
    """Outputs of a service call, by what determines them (service version, inputs, config):
    nodes with `cache` reuse them instead of calling the service again."""

    __tablename__ = "node_cache"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256 hex
    service_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("services.id", ondelete="CASCADE"), index=True)
    outputs: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hits: Mapped[int] = mapped_column(Integer, default=0)
    last_hit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RunStatus(str, enum.Enum):
    queued = "queued"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"
    cancelled = "cancelled"


TERMINAL_RUN = {RunStatus.succeeded, RunStatus.failed, RunStatus.cancelled}


class Run(Base):
    """One execution of a published workflow version."""

    __tablename__ = "runs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workflow_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflows.id", ondelete="CASCADE"), index=True)
    workflow: Mapped[Workflow] = relationship(lazy="joined")
    version: Mapped[int] = mapped_column(Integer)
    instance_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("instances.id", ondelete="SET NULL"), index=True)
    instance: Mapped[Instance | None] = relationship(lazy="joined")
    config: Mapped[dict] = mapped_column(JSON, default=dict)  # non-secret overrides used: {node_id: {field: value}}
    schedule_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("schedules.id", ondelete="SET NULL"), index=True)
    trigger: Mapped[str] = mapped_column(String(16), default="manual", server_default="manual")  # manual, schedule, webhook
    engine_id: Mapped[str | None] = mapped_column(String(200))  # Temporal workflow id, when not run-<id>
    status: Mapped[str] = mapped_column(String(20), default=RunStatus.queued.value, index=True)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    outputs: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[dict | None] = mapped_column(JSON)
    usage: Mapped[dict | None] = mapped_column(JSON)  # totals of its nodes' model calls (usage.summarize)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_by: Mapped[User | None] = relationship(lazy="joined")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Approval(Base):
    """A person's decision a run waits for: an approval node (one per node, or per loop item), or one tool
    call of an agent node (kind "tool": one per call, `call_id` the model's id for it)."""

    __tablename__ = "approvals"
    __table_args__ = (UniqueConstraint("run_id", "node_id", "item", "call_id", name="uq_approval_node"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    run: Mapped[Run] = relationship(lazy="joined")
    node_id: Mapped[str] = mapped_column(String(64))
    item: Mapped[int] = mapped_column(Integer, default=-1)
    kind: Mapped[str] = mapped_column(String(10), default="node", server_default="node")  # node | tool
    call_id: Mapped[str] = mapped_column(String(100), default="", server_default="")  # tool: the model's call id
    tool: Mapped[str | None] = mapped_column(String(200))  # tool: the service called (name@version)
    # tool: None until the approved call runs, then "running", then "done" (tool_result holds its answer)
    tool_state: Mapped[str | None] = mapped_column(String(10))
    tool_result: Mapped[dict | None] = mapped_column(JSON)
    # pending, then approved | rejected | expired | cancelled (the run ended first)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    title: Mapped[str] = mapped_column(Text)
    details: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict | list | str | int | float | bool | None] = mapped_column(JSON)  # what the reviewer sees
    editable: Mapped[bool] = mapped_column(default=False)  # the reviewer may change `data`
    approvers: Mapped[list] = mapped_column(JSON, default=list)  # e-mails; empty: any editor or admin
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    decided_by: Mapped[str | None] = mapped_column(String(320))  # e-mail at the time, or "expiry"
    comment: Mapped[str | None] = mapped_column(Text)
    result_data: Mapped[dict | list | str | int | float | bool | None] = mapped_column(JSON)  # data as approved


class NodeRun(Base):
    """The state of one node within a run (latest attempt).

    A node with `for_each` also has one row per item (`item` = 0, 1, …); its own row (`item` = -1)
    holds the loop as a whole: item count, overall status and the list of outputs.
    """

    __tablename__ = "node_runs"
    __table_args__ = (UniqueConstraint("run_id", "node_id", "item", name="uq_node_run_item"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    node_id: Mapped[str] = mapped_column(String(64))
    item: Mapped[int] = mapped_column(Integer, default=-1)  # -1: the node itself; >= 0: one loop item
    item_count: Mapped[int | None] = mapped_column(Integer)  # loops: how many items
    # pending | running | retrying | succeeded | failed | skipped | cancelled
    status: Mapped[str] = mapped_column(String(20), default="pending")
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    job_id: Mapped[str | None] = mapped_column(String(200))
    inputs: Mapped[dict | None] = mapped_column(JSON)
    outputs: Mapped[dict | list | None] = mapped_column(JSON)  # a list for loops
    usage: Mapped[list | None] = mapped_column(JSON)  # model calls, one entry each (usage.normalize), all attempts
    error: Mapped[dict | None] = mapped_column(JSON)
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    progress: Mapped[float | None] = mapped_column(Float)
    message: Mapped[str | None] = mapped_column(Text)
    logs: Mapped[list] = mapped_column(JSON, default=list)
    log_count: Mapped[int] = mapped_column(Integer, default=0)  # log lines ever written (logs keeps the last ones)
    cached: Mapped[bool] = mapped_column(default=False)  # outputs reused from the cache
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Conversation(Base):
    """A chat with an assistant (a chat-enabled instance): a signed-in user's, or an anonymous visitor's
    (who holds the conversation's secret token; only its hash is stored)."""

    __tablename__ = "conversations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    instance_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("instances.id", ondelete="CASCADE"), index=True)
    instance: Mapped[Instance] = relationship(lazy="joined")
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    user: Mapped[User | None] = relationship(lazy="joined")
    channel: Mapped[str] = mapped_column(String(20), default="app")  # app | web
    token_hash: Mapped[str | None] = mapped_column(String(64), unique=True)  # visitors' conversations
    title: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class ChatMessage(Base):
    """One turn. An assistant message is `pending` while the run that answers it goes on; the worker writes
    the reply (the run's `reply` output) when the run ends."""

    __tablename__ = "chat_messages"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(10))  # user | assistant
    content: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(10), default="done")  # pending | done | failed
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"), index=True)
    data: Mapped[dict | None] = mapped_column(JSON)  # the run's other outputs (actions, sources...)
    attachments: Mapped[list | None] = mapped_column(JSON)  # user messages: the files sent with it (artifact refs)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Upload(Base):
    """Who gave a file (see access.py): an upload is seen by its owner and by whoever sees a run given it."""

    __tablename__ = "uploads"

    key: Mapped[str] = mapped_column(String(500), primary_key=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    owner: Mapped[User | None] = relationship(lazy="joined")
    filename: Mapped[str | None] = mapped_column(String(200))
    size: Mapped[int | None] = mapped_column()
    content_type: Mapped[str | None] = mapped_column(String(200))
    # attached in a chat: only that conversation's messages may send it
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("conversations.id", ondelete="SET NULL"),
                                                              index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
