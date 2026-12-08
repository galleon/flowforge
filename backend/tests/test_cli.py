"""Administration commands (python -m app.cli)."""
import pytest

from app import cli, db

from .conftest import login


async def test_cli_users(api, monkeypatch):
    assert await (cli.create_user("Ops@Test.io", "admin", "Ops", "ops-pass-1")) == "created admin ops@test.io"
    await login(api, "ops@test.io", "ops-pass-1")
    with pytest.raises(SystemExit):
        await cli.create_user("ops@test.io", "viewer", None, "whatever-1")
    with pytest.raises(SystemExit, match="8 characters"):
        await cli.create_user("x@test.io", "viewer", None, "short")
    # a disabled admin with a forgotten password gets back in
    h = await login(api)
    uid = next(u["id"] for u in (await api.get("/api/users", headers=h)).json() if u["email"] == "ops@test.io")
    await api.patch(f"/api/users/{uid}", headers=h, json={"is_active": False})
    monkeypatch.setenv("FLOWFORGE_CLI_PASSWORD", "new-pass-22")
    assert "account active" in await cli.set_password("ops@test.io", None, True)
    await login(api, "ops@test.io", "new-pass-22")
    listing = await cli.list_users()
    assert "ops@test.io" in listing and "admin" in listing and db.engine is not None
