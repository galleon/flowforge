from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FLOWFORGE_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://flowforge:flowforge@localhost:5432/flowforge"
    # Used to sign JWTs and to derive the key that encrypts stored secrets. CHANGE IN PRODUCTION.
    secret_key: str = "change-me-please-change-me-please"
    jwt_expire_minutes: int = 60 * 12
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:3000"]
    # Web pages, besides Flowforge itself, whose MCP clients may call /api/mcp from a browser (#39).
    mcp_origins: list[str] = []

    # First admin, created at start-up if no user exists.
    admin_email: str = "admin@flowforge.local"
    admin_password: str = "admin"

    # Timeouts when talking to services
    service_timeout_s: float = 30.0

    # File storage: any S3-compatible API (SeaweedFS in docker compose, AWS S3, Garage…).
    # Leave s3_endpoint empty to run without file support.
    s3_endpoint: str | None = None
    # Endpoint used in the pre-signed URLs handed to services, if they reach storage at
    # another address than the API does. Defaults to s3_endpoint.
    s3_service_endpoint: str | None = None
    s3_bucket: str = "flowforge-artifacts"
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_region: str = "us-east-1"
    # How long pre-signed URLs given to services stay valid.
    artifact_url_ttl_s: int = 3600
    # Largest file accepted by POST /api/artifacts and by service uploads.
    max_artifact_mb: int = 1024
    # Node outputs larger than this go to the file store, the engine keeping a reference (its
    # history takes at most ~2 MB per value, and the context of every later node carries them).
    inline_value_kb: float = 64

    # Optional named, operator-managed endpoints compatible with the built-in adapters.
    tts_bindings: dict[str, str] = {}
    stt_bindings: dict[str, str] = {}
    stt_url: str = "http://whisper:8000"
    # Callers whose X-Forwarded-For the API believes: host names (looked up again every 30 s),
    # addresses or networks, comma-separated. Others are known by their own address.
    forwarded_from: str = "ui"
    tts_url: str = "http://kokoro:8880"

    # Files people attach in a chat (assistants whose workflow declares `attachments`): largest file,
    # and the types accepted (MIME types, `image/*`, or extensions).
    chat_max_file_mb: int = 20
    chat_file_types: list[str] = ["image/*", "application/pdf", "text/plain", "text/csv", "text/markdown",
                                  ".docx", ".xlsx", ".pptx"]

    # How long files and runs are kept (app/retention.py); 0 = forever. Days may be fractional.
    # Runs: deleted this long after they ended, with their files and large values.
    run_retention_days: float = 90
    # Uploads no run, instance or pending approval uses: deleted this long after the upload.
    upload_retention_days: float = 30
    # A service test's files (Services page, "Test").
    test_file_retention_days: float = 7
    # Keep a run that added documents to a collection while the collection exists (to re-index it).
    keep_collection_files: bool = True
    # When the worker cleans up (cron, UTC); empty: never (clean up with `python -m app.cli clean-up`).
    cleanup_cron: str = "17 3 * * *"

    # Workflow execution (Temporal). Leave empty to run without the engine.
    temporal_address: str | None = None
    temporal_namespace: str = "default"
    temporal_task_queue: str = "flowforge"

    # Where people open Flowforge (e.g. https://flowforge.example.com): links in approval notifications.
    public_url: str = ""
    # The API as services reach it, to call back (agent nodes calling their tools).
    internal_api_url: str = "http://api:8000"
    # How long an agent node may call its tools, in seconds (the lifetime of its tool token).
    agent_tools_ttl_s: int = 3600


@lru_cache
def get_settings() -> Settings:
    return Settings()
