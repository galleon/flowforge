import pathlib
from collections.abc import AsyncIterator

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from .config import get_settings


class Base(DeclarativeBase):
    pass


engine = create_async_engine(get_settings().database_url, pool_pre_ping=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


def configure(url: str) -> None:
    """Re-point the engine (used by tests)."""
    global engine, SessionLocal
    engine = create_async_engine(url)
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_db() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session


async def create_all() -> None:
    from . import models  # noqa: F401  (register tables)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]
BASELINE = "0001"  # tables created by step 1 (create_all) match this revision


def _alembic_config():
    from alembic.config import Config

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    return cfg


def _upgrade(conn) -> None:
    from alembic import command

    if conn.dialect.name == "postgresql":
        # API and worker both migrate at start-up: one at a time (released at commit).
        conn.exec_driver_sql("SELECT pg_advisory_xact_lock(7274201)")
    cfg = _alembic_config()
    cfg.attributes["connection"] = conn
    tables = set(inspect(conn).get_table_names())
    if "users" in tables and "alembic_version" not in tables:
        command.stamp(cfg, BASELINE)  # database created before migrations existed
    command.upgrade(cfg, "head")


async def migrate() -> None:
    """Bring the schema to the latest migration (run at start-up)."""
    async with engine.begin() as conn:
        await conn.run_sync(_upgrade)
