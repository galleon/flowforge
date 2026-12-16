import importlib.util
import os
import pathlib
import sys

import httpx
import pytest
import pytest_asyncio

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT / "services" / "rag"))  # rag_common, shared by the two RAG services
os.environ.setdefault("FLOWFORGE_ADMIN_EMAIL", "admin@test.io")
os.environ.setdefault("FLOWFORGE_ADMIN_PASSWORD", "admin-pass")


def load_service(name: str, module: str = "app"):
    folder = ROOT / "services" / name
    spec = importlib.util.spec_from_file_location(f"svc_{name}_{module}", folder / f"{module}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest_asyncio.fixture
async def api(tmp_path):
    from app import db
    from app.adapters import http as adapter_http
    from app.main import bootstrap_admin, create_app

    db.configure(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    await db.create_all()
    await bootstrap_admin()
    from app.approvals import ensure_builtin_services

    async with db.SessionLocal() as session:
        await ensure_builtin_services(session)

    # Demo services served in-process; the native adapter reaches them through these mounts.
    adapter_http.MOUNTS.clear()
    adapter_http.MOUNTS["http://text-stats"] = httpx.ASGITransport(app=load_service("text_stats").app)
    adapter_http.MOUNTS["http://slow-counter"] = httpx.ASGITransport(app=load_service("slow_counter").app)
    adapter_http.MOUNTS["http://gzip-file"] = httpx.ASGITransport(app=load_service("gzip_file").app)
    adapter_http.MOUNTS["http://keyed-greeter"] = httpx.ASGITransport(app=load_service("keyed_greeter").app)
    adapter_http.MOUNTS["http://bookshelf"] = httpx.ASGITransport(app=load_service("bookshelf").app)
    adapter_http.MOUNTS["http://rag-ingest"] = httpx.ASGITransport(app=load_service("rag", "ingest").app)
    adapter_http.MOUNTS["http://rag-search"] = httpx.ASGITransport(app=load_service("rag", "search").app)
    adapter_http.MOUNTS["http://rag-browse"] = httpx.ASGITransport(app=load_service("rag", "browse").app)
    adapter_http.MOUNTS["http://docling"] = httpx.ASGITransport(app=load_service("docling").app)

    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as c:
        yield c
    adapter_http.MOUNTS.clear()
    await db.engine.dispose()


async def login(c: httpx.AsyncClient, email="admin@test.io", password="admin-pass") -> dict:
    r = await c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def reset_settings():
    from app import storage
    from app.config import get_settings

    get_settings.cache_clear()
    storage._storage.cache_clear()


@pytest.fixture(scope="session")
def s3_server():
    """An in-process S3 API (moto): the platform only speaks S3, so any implementation works."""
    from moto.server import ThreadedMotoServer

    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0)
    server.start()
    host, port = server.get_host_and_port()
    yield f"http://{host}:{port}"
    server.stop()


@pytest.fixture
def s3(s3_server, monkeypatch):
    """Enable file storage for one test, in a fresh bucket."""
    import uuid

    monkeypatch.setenv("FLOWFORGE_S3_ENDPOINT", s3_server)
    monkeypatch.setenv("FLOWFORGE_S3_BUCKET", f"test-{uuid.uuid4().hex[:12]}")
    monkeypatch.setenv("FLOWFORGE_S3_ACCESS_KEY", "testing")
    monkeypatch.setenv("FLOWFORGE_S3_SECRET_KEY", "testing")
    reset_settings()
    from app.storage import get_storage

    yield get_storage()
    monkeypatch.undo()
    reset_settings()


@pytest_asyncio.fixture
async def engine(api, monkeypatch):
    """A local Temporal server plus an in-process worker on a private task queue."""
    import uuid

    from temporalio.testing import WorkflowEnvironment

    from app.engine import client as engine_client
    from app.worker import build_worker

    env = await WorkflowEnvironment.start_local()
    queue = f"test-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("FLOWFORGE_TEMPORAL_TASK_QUEUE", queue)
    reset_settings()
    engine_client.set_client(env.client)
    worker = build_worker(env.client, queue)
    async with worker:
        yield env
    engine_client.set_client(None)
    await env.shutdown()
    monkeypatch.undo()
    reset_settings()
