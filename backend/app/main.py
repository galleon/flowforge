import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import func, select

from . import approvals, db, events
from .config import get_settings
from .models import Role, User
from .public_cors import PublicCORS
from . import model_registry
from .routers import (approvals as approvals_router, artifacts, chat as chat_router, auth, hooks, instances, mcp, metrics, models, oauth as oauth_router, runs, schedules, services, storage as storage_router, tokens, tools,
                      users, workflows)
from .security import hash_password
from .storage import StorageError, get_storage

log = logging.getLogger("flowforge")


async def bootstrap_admin() -> None:
    s = get_settings()
    async with db.SessionLocal() as session:
        count = (await session.execute(select(func.count()).select_from(User))).scalar_one()
        if count == 0:
            session.add(User(email=s.admin_email.lower(), full_name="Administrator", role=Role.admin,
                             hashed_password=hash_password(s.admin_password)))
            await session.commit()
            log.warning("created initial admin %s — change its password", s.admin_email)


async def prepare_storage() -> None:
    """Create the artifact bucket; storage may start after the API, so retry for a while."""
    st = get_storage()
    if st is None:
        log.warning("file storage disabled: set FLOWFORGE_S3_ENDPOINT to enable artifacts")
        return
    for attempt in range(30):
        try:
            await st.ensure_bucket()
            log.info("file storage ready (bucket %s)", st.bucket)
            return
        except StorageError as e:
            if attempt == 29:
                log.error("file storage unavailable: %s", e)
            await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await db.migrate()
    await bootstrap_admin()
    async with db.SessionLocal() as session:
        await approvals.ensure_builtin_services(session)
    tasks = [asyncio.create_task(prepare_storage()), asyncio.create_task(model_registry.monitor())]
    url = get_settings().database_url
    if url.startswith("postgresql"):
        tasks.append(asyncio.create_task(events.listen(url)))  # live run views
    yield
    for t in tasks:
        t.cancel()


def create_app() -> FastAPI:
    app = FastAPI(title="Flowforge API", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware, allow_origins=get_settings().cors_origins, allow_credentials=True,
        allow_methods=["*"], allow_headers=["*"],
    )
    app.add_middleware(PublicCORS)  # added last, so outermost: the MCP endpoints answer any origin

    for r in (auth.router, users.router, services.router, workflows.router, artifacts.router, runs.router, instances.router, schedules.router, models.router, metrics.router,
              mcp.router, tokens.router, tools.router, approvals_router.router,
              chat_router.router, hooks.router, storage_router.router, oauth_router.router):
        app.include_router(r, prefix="/api")
    app.include_router(oauth_router.public)  # /.well-known/…, /oauth/…: where MCP clients look

    @app.get("/api/health", tags=["meta"])
    async def health():
        return {"status": "ok"}

    return app


app = create_app()
