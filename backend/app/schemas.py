import uuid
from datetime import datetime
from typing import Any, Literal

from typing import Annotated

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field

from .contract import Manifest
from .models import Role
from .experience import ChatExperience, Mode, Voice

_EMAIL_RE = __import__("re").compile(r"^[^@\s]+@[^@\s]+$")


def _email(v: str) -> str:
    v = v.strip().lower()
    if not _EMAIL_RE.match(v):
        raise ValueError("not a valid email address")
    return v


# Lenient on purpose: on-prem deployments often use internal domains (.local, .corp, .lan).
Email = Annotated[str, AfterValidator(_email)]


# ----------------------------------------------------------------------- auth/users
class LoginIn(BaseModel):
    email: Email
    password: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    email: str
    full_name: str | None
    role: Role
    is_active: bool
    created_at: datetime


class UserCreate(BaseModel):
    email: Email
    password: str = Field(min_length=8)
    full_name: str | None = None
    role: Role = Role.viewer


class UserUpdate(BaseModel):
    full_name: str | None = None
    role: Role | None = None
    is_active: bool | None = None
    password: str | None = Field(None, min_length=8)


class PasswordChange(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)


# ------------------------------------------------------------------------- services
class ServiceCreate(BaseModel):
    adapter: str = "native"
    adapter_config: dict[str, Any]
    auth_token: str | None = Field(None, description="Bearer token sent to the service (stored encrypted)")
    manifest: Manifest | None = Field(None, description="Omit for native services: fetched from GET /describe")


class ServiceImport(BaseModel):
    """Shortcut to register a native service from its URL."""

    base_url: str
    auth_token: str | None = None


class OpenAPISource(BaseModel):
    url: str | None = Field(None, description="Where to fetch the document (JSON or YAML)")
    document: str | dict | None = Field(None, description="The document itself, instead of a URL")
    base_url: str | None = Field(None, description="API root URL, when the document's servers are missing or wrong")
    prefix: str | None = Field(None, description="Prefix of the service names (default: the API title)")


class OpenAPIImport(OpenAPISource):
    operations: list[str] = Field(min_length=1, description='Operation keys, e.g. "GET /books/{id}"')
    auth_token: str | None = Field(None, description="API key or token used when an instance sets none (stored encrypted)")


class McpSource(BaseModel):
    url: str = Field(description="MCP server endpoint (streamable HTTP), e.g. http://odoo-mcp:8000/mcp")
    prefix: str | None = Field(None, description="Prefix of the service names (default: the server's name)")
    headers: dict[str, str] = Field(default_factory=dict, description="Fixed headers sent to the server")
    auth_token: str | None = Field(None, description="Bearer token for the server (stored encrypted)")


class McpImport(McpSource):
    tools: list[str] = Field(min_length=1, description="Names of the tools to register")


class ServiceUpdate(BaseModel):
    adapter_config: dict[str, Any] | None = None
    auth_token: str | None = Field(None, description="Empty string removes the token")
    title: str | None = None
    description: str | None = None
    tags: list[str] | None = None


class ServiceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str
    version: str
    title: str
    description: str
    mode: str
    tags: list[str]
    adapter: str
    adapter_config: dict[str, Any]
    has_auth_token: bool
    manifest: dict[str, Any]
    owner_id: uuid.UUID | None
    owner_email: str | None
    last_health: str | None
    last_checked_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ServiceSummary(BaseModel):
    id: uuid.UUID
    name: str
    version: str
    title: str
    description: str
    mode: str
    tags: list[str]
    adapter: str
    last_health: str | None


class TestInvokeIn(BaseModel):
    inputs: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)


class TestInvokeOut(BaseModel):
    status: str
    outputs: dict[str, Any] | None = None
    job_id: str | None = None
    output_warnings: list[str] = Field(default_factory=list)
    duration_ms: int


# ------------------------------------------------------------------------ workflows
from .workflow import Graph  # noqa: E402

WORKFLOW_NAME = r"^[a-z0-9][a-z0-9\-_.]*$"


class IssueOut(BaseModel):
    level: str
    message: str
    node_id: str | None = None
    field: str | None = None


class WorkflowCreate(BaseModel):
    name: str = Field(pattern=WORKFLOW_NAME, max_length=100)
    title: str | None = None
    description: str = ""
    graph: Graph | None = None


class WorkflowUpdate(BaseModel):
    title: str | None = None
    description: str | None = None


class WorkflowSummary(BaseModel):
    id: uuid.UUID
    name: str
    title: str
    description: str
    latest_version: int | None
    node_count: int
    owner_email: str | None
    updated_at: datetime


class WorkflowOut(BaseModel):
    id: uuid.UUID
    name: str
    title: str
    description: str
    draft: Graph
    latest_version: int | None
    draft_changed: bool = Field(description="True when the draft differs from the latest version")
    issues: list[IssueOut]
    owner_id: uuid.UUID | None
    owner_email: str | None
    created_at: datetime
    updated_at: datetime


class DraftOut(BaseModel):
    draft: Graph
    issues: list[IssueOut]
    draft_changed: bool
    updated_at: datetime


class PublishIn(BaseModel):
    comment: str = ""


class VersionSummary(BaseModel):
    version: int
    comment: str
    created_by_email: str | None
    created_at: datetime


class VersionOut(VersionSummary):
    graph: Graph


class ValidateOut(BaseModel):
    issues: list[IssueOut]


class EvaluateIn(BaseModel):
    expression: str = ""
    template: str | None = Field(None, description="Render this text template instead of evaluating the expression")
    context: Any = None


class EvaluateOut(BaseModel):
    result: Any


# ----------------------------------------------------------------------------- runs
class RunCreate(BaseModel):
    version: int | None = Field(None, description="Published version to run (default: the latest)")
    params: dict[str, Any] = Field(default_factory=dict)


class UsageByModel(BaseModel):
    model: str = Field(description="Declared model name, or the model id")
    calls: int
    input_tokens: int = Field(description="Uncached input tokens")
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float = Field(description="Cost of the priced calls, USD")
    unpriced: bool = Field(description="Some calls have no known price: the cost is a lower bound")


class UsageOut(BaseModel):
    """Model calls of a node or a run: tokens and cost (see app.usage)."""
    calls: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float
    unpriced: bool
    by_model: list[UsageByModel]


def _usage_summary(v: Any) -> Any:
    from .usage import summarize
    return summarize(v) if isinstance(v, list) else v


class NodeRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    node_id: str
    item: int = Field(-1, description="-1 for a node; the item index for one item of a loop")
    item_count: int | None = Field(None, description="loops: number of items")
    status: str
    attempt: int
    job_id: str | None
    inputs: dict[str, Any] | None
    outputs: dict[str, Any] | list[Any] | None
    error: dict[str, Any] | None
    warnings: list[str]
    progress: float | None
    message: str | None
    logs: list[dict[str, Any]]
    log_count: int = 0
    cached: bool = Field(False, description="outputs reused from the cache, the service was not called")
    usage: Annotated[UsageOut | None, BeforeValidator(_usage_summary)] = Field(
        None, description="Model calls of this node (all attempts; a loop: all its items)")
    started_at: datetime | None
    finished_at: datetime | None
    items: list["NodeRunOut"] = Field(default_factory=list, description="loops: the state of each item")


class RunSummary(BaseModel):
    id: uuid.UUID
    workflow_id: uuid.UUID
    workflow_name: str
    workflow_title: str
    version: int
    instance_id: uuid.UUID | None = None
    instance_name: str | None = None
    schedule_id: uuid.UUID | None = None
    trigger: str = Field("manual", description="What started the run: manual, schedule, webhook or mcp")
    usage: UsageOut | None = Field(None, description="Tokens and cost of the run's model calls")
    status: str
    created_by_email: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class RunOut(RunSummary):
    params: dict[str, Any]
    config: dict[str, dict[str, Any]] = Field(default_factory=dict, description="config overrides used, per node")
    secrets: dict[str, list[str]] = Field(default_factory=dict, description="secret fields given, per node (names only)")
    outputs: dict[str, Any] | None
    error: dict[str, Any] | None
    graph: Graph
    nodes: list[NodeRunOut]


# ------------------------------------------------------------------------ instances
InstanceName = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^\S(.*\S)?$")]


class InstanceCreate(BaseModel):
    name: InstanceName
    description: str = ""
    version: int | None = Field(None, description="Published version to run; null follows the latest")
    params: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, dict[str, Any]] = Field(default_factory=dict, description="Per-node config overrides")
    secrets: dict[str, dict[str, str]] = Field(default_factory=dict, description="Per-node secret values (write-only)")


class InstanceUpdate(BaseModel):
    name: InstanceName | None = None
    description: str | None = None
    version: int | None = None
    follow_latest: bool | None = Field(None, description="true: run the latest version (clears `version`)")
    params: dict[str, Any] | None = None
    config: dict[str, dict[str, Any]] | None = None
    secrets: dict[str, dict[str, str | None]] | None = Field(
        None, description="A string sets a secret, null removes it; fields not listed keep their value")
    mcp_enabled: bool | None = Field(None, description="Offer it as a tool of Flowforge's MCP server")
    chat_enabled: bool | None = Field(None, description="Make it a chat assistant (signed-in users, in Chat)")
    chat_settings: "ChatSettingsIn | None" = None


class SpeechSettings(BaseModel, extra="forbid"):
    microphone: bool = False
    vad: bool = True
    enabled: bool = False
    avatar: bool = False
    voice: Voice = "af_heart"
    speed: float = Field(1, ge=0.5, le=2)


class EffectiveSpeech(SpeechSettings):
    experience: ChatExperience | None = None


class ChatSettingsIn(BaseModel):
    default_mode: Mode | None = None
    tts_binding: str | None = Field(None, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    stt_binding: str | None = Field(None, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    multimodal: SpeechSettings | None = None
    title: str = Field("", max_length=100, description="Shown at the top of the chat (default: the workflow's title)")
    welcome: str = Field("", max_length=2000, description="First message shown, from the assistant (not sent to it)")
    placeholder: str = Field("", max_length=200, description="Hint in the message box")


InstanceUpdate.model_rebuild()


class InstanceOut(BaseModel):
    id: uuid.UUID
    workflow_id: uuid.UUID
    workflow_name: str
    workflow_title: str
    name: str
    description: str
    version: int | None
    resolved_version: int | None = Field(description="The version a run would use now")
    params: dict[str, Any]
    config: dict[str, dict[str, Any]]
    secrets: dict[str, list[str]] = Field(description="Secret fields that have a value, per node (values are never returned)")
    owner_email: str | None
    can_edit: bool
    issues: list[IssueOut]
    webhook: bool = Field(False, description="A webhook URL starts runs of this instance")
    mcp_enabled: bool = Field(False, description="Offered as a tool by Flowforge's MCP server (/api/mcp)")
    mcp_tool: str | None = Field(None, description="Its tool name there")
    chat_enabled: bool = Field(False, description="A chat assistant")
    chat_experience: ChatExperience | None = None
    chat_settings: dict[str, Any] = Field(default_factory=dict, description="title, welcome, placeholder, optional multimodal settings")
    chat_key: str | None = Field(None, description="Public key: anyone can chat at /c/<key> and through the widget")
    chat_issues: list[str] = Field(default_factory=list, description="What keeps it from answering in chat")
    webhook_created_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class WebhookOut(BaseModel):
    path: str = Field(description="POST here to start a run (relative to the API root); shown only once")
    token: str = Field(description="The secret in the path: whoever has it can start runs")
    created_at: datetime


class InstanceRunIn(BaseModel):
    params: dict[str, Any] = Field(default_factory=dict, description="Merged over the instance parameters")


# ------------------------------------------------------------------------ schedules
Overlap = Literal["skip", "buffer_one", "allow_all"]


class ScheduleIn(BaseModel):
    cron: str = Field(min_length=1, max_length=200, description='Cron expression, e.g. "0 6 * * 1-5", or @daily, @hourly…')
    timezone: str = Field("UTC", max_length=64, description="IANA time zone, e.g. Europe/Paris")
    overlap: Overlap = Field("skip", description="If the previous run is still going: skip, run after it (buffer_one), or run anyway")
    paused: bool = False
    note: str = ""


class ScheduleUpdate(BaseModel):
    cron: str | None = Field(None, min_length=1, max_length=200)
    timezone: str | None = Field(None, max_length=64)
    overlap: Overlap | None = None
    paused: bool | None = None
    note: str | None = None


class ScheduleOut(BaseModel):
    id: uuid.UUID
    instance_id: uuid.UUID
    instance_name: str
    workflow_id: uuid.UUID
    workflow_title: str
    cron: str
    timezone: str
    overlap: str
    paused: bool
    note: str
    owner_email: str | None
    can_edit: bool
    next_runs: list[datetime] = Field(default_factory=list, description="Next fire times (empty when paused or the engine is unreachable)")
    engine_error: str | None = None
    last_run: RunSummary | None = None
    created_at: datetime
    updated_at: datetime
