"""Run change notifications, for live run views.

Whoever changes a run in the database (the worker, mostly) also says "run X changed"; the API's
event streams wake up, read what changed and send it. Between processes this goes through
Postgres LISTEN/NOTIFY (delivered when the transaction commits); within one process (tests, an
in-process worker) through an in-memory fan-out. Streams re-read every few seconds anyway, so a
lost notification only delays an update.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import defaultdict
from collections.abc import AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

CHANNEL = "flowforge_runs"
APPROVALS = "approvals"  # topic: an approval request opened or closed (wakes the approval streams)
log = logging.getLogger("flowforge.events")
_waiters: dict[str, set[asyncio.Event]] = defaultdict(set)


def publish(run_id: str) -> None:
    """Wake the streams of this run that are open in this process."""
    for ev in list(_waiters.get(run_id, ())):
        ev.set()


async def notify(session: AsyncSession, run_id: str) -> None:
    """Announce a change to other processes; call before committing it (sent on commit)."""
    if session.bind.dialect.name == "postgresql":
        await session.execute(text("SELECT pg_notify(:c, :r)"), {"c": CHANNEL, "r": run_id})


@contextlib.asynccontextmanager
async def subscribe(*topics: str) -> AsyncIterator[asyncio.Event]:
    """One event, set when any of the topics (run ids, or names like APPROVALS) changes."""
    ev = asyncio.Event()
    for t in topics:
        _waiters[t].add(ev)
    try:
        yield ev
    finally:
        for t in topics:
            _waiters[t].discard(ev)
            if not _waiters[t]:
                _waiters.pop(t, None)


async def listen(database_url: str) -> None:
    """Relay Postgres notifications to this process's streams (runs for the API's lifetime)."""
    import asyncpg

    dsn = database_url.replace("+asyncpg", "")
    while True:
        conn = None
        try:
            conn = await asyncpg.connect(dsn)
            await conn.add_listener(CHANNEL, lambda _c, _pid, _ch, payload: publish(payload))
            log.info("listening for run changes")
            while True:  # also notices a dead connection
                await asyncio.sleep(15)
                await conn.execute("SELECT 1")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("run change listener: %s (reconnecting)", e)
            await asyncio.sleep(2)
        finally:
            if conn is not None and not conn.is_closed():
                with contextlib.suppress(Exception):
                    await conn.close()
