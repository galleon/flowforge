import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import func, select

from . import db
from .config import get_settings
from .models import Role, User
from .routers import auth, services, users
from .security import hash_password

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


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Step 1: tables are created at start-up. Alembic migrations come with the workflow models.
    await db.create_all()
    await bootstrap_admin()
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="Flowforge API", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware, allow_origins=get_settings().cors_origins, allow_credentials=True,
        allow_methods=["*"], allow_headers=["*"],
    )
    for r in (auth.router, users.router, services.router):
        app.include_router(r, prefix="/api")

    @app.get("/api/health", tags=["meta"])
    async def health():
        return {"status": "ok"}

    return app


app = create_app()
