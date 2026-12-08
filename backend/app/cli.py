"""Administration commands, run where the API runs (e.g. `docker compose exec api python -m app.cli …`).

  python -m app.cli create-user EMAIL --role admin [--name "Full Name"] [--password …]
  python -m app.cli set-password EMAIL [--password …]
  python -m app.cli list-users

Without --password, the password is asked on the terminal (or read from FLOWFORGE_CLI_PASSWORD).
These commands work even when no admin can sign in (forgotten password, last admin disabled).
"""
import argparse
import asyncio
import getpass
import os
import sys

from sqlalchemy import select

from . import db
from .models import Role, User
from .security import hash_password


def _password(given: str | None) -> str:
    pw = given or os.environ.get("FLOWFORGE_CLI_PASSWORD")
    if not pw:
        pw = getpass.getpass("Password: ")
        if pw != getpass.getpass("Again: "):
            sys.exit("passwords differ")
    if len(pw) < 8:
        sys.exit("the password needs at least 8 characters")
    return pw


async def _find(session, email: str) -> User | None:
    return (await session.execute(select(User).where(User.email == email.lower()))).scalar_one_or_none()


async def create_user(email: str, role: str, name: str | None, password: str | None) -> str:
    async with db.SessionLocal() as s:
        if await _find(s, email):
            sys.exit(f"{email} exists: use set-password, or change its role in the Users page")
        s.add(User(email=email.lower(), full_name=name, role=Role(role), hashed_password=hash_password(_password(password))))
        await s.commit()
    return f"created {role} {email.lower()}"


async def set_password(email: str, password: str | None, activate: bool) -> str:
    async with db.SessionLocal() as s:
        user = await _find(s, email)
        if user is None:
            sys.exit(f"no user {email}")
        user.hashed_password = hash_password(_password(password))
        if activate:
            user.is_active = True
        await s.commit()
    return f"password of {user.email} changed" + (" (account active)" if activate else "")


async def list_users() -> str:
    async with db.SessionLocal() as s:
        users = (await s.execute(select(User).order_by(User.created_at))).scalars().all()
    return "\n".join(f"{u.email:40} {u.role.value:7} {'active' if u.is_active else 'disabled'}" for u in users)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m app.cli", description="Flowforge administration")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-user", help="add a user (any role), e.g. a first or rescue admin")
    c.add_argument("email")
    c.add_argument("--role", choices=[r.value for r in Role], default="viewer")
    c.add_argument("--name")
    c.add_argument("--password", help="avoid: it stays in the shell history; prompted when omitted")
    sp = sub.add_parser("set-password", help="reset a password (and re-enable the account with --activate)")
    sp.add_argument("email")
    sp.add_argument("--password")
    sp.add_argument("--activate", action="store_true")
    sub.add_parser("list-users")
    a = p.parse_args(argv)
    if a.cmd == "create-user":
        out = create_user(a.email, a.role, a.name, a.password)
    elif a.cmd == "set-password":
        out = set_password(a.email, a.password, a.activate)
    else:
        out = list_users()

    async def run():
        try:
            await db.migrate()  # a fresh database works too
            return await out
        finally:
            await db.engine.dispose()

    print(asyncio.run(run()))


if __name__ == "__main__":
    main()
