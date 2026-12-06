import importlib.util
import os
import pathlib
import sys

import httpx
import pytest
import pytest_asyncio

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk"))
os.environ.setdefault("FLOWFORGE_ADMIN_EMAIL", "admin@test.io")
os.environ.setdefault("FLOWFORGE_ADMIN_PASSWORD", "admin-pass")


def load_service(name: str):
    spec = importlib.util.spec_from_file_location(f"svc_{name}", ROOT / "services" / name / "app.py")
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

    # Demo services served in-process; the native adapter reaches them through these mounts.
    adapter_http.MOUNTS.clear()
    adapter_http.MOUNTS["http://text-stats"] = httpx.ASGITransport(app=load_service("text_stats").app)
    adapter_http.MOUNTS["http://slow-counter"] = httpx.ASGITransport(app=load_service("slow_counter").app)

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
