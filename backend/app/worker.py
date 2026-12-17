"""The workflow worker: `python -m app.worker`. Runs graph workflows and node activities."""
from __future__ import annotations

import asyncio
import logging

from temporalio.worker import Worker

from . import db
from .config import get_settings
from .engine.activities import ALL as ACTIVITIES
from .engine.cleanup import CleanupWorkflow, clean_up, ensure_schedule
from .engine.client import get_client
from .engine.workflows import RunWorkflow

log = logging.getLogger("flowforge.worker")


def build_worker(client, task_queue: str | None = None) -> Worker:
    return Worker(
        client,
        task_queue=task_queue or get_settings().temporal_task_queue,
        workflows=[RunWorkflow, CleanupWorkflow],
        activities=[*ACTIVITIES, clean_up],
        max_concurrent_activities=100,
    )


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await db.migrate()  # the worker may start before the API
    for attempt in range(60):
        try:
            client = await get_client()
            break
        except Exception as e:  # noqa: BLE001
            log.warning("waiting for Temporal (%s)", e)
            await asyncio.sleep(2)
    else:
        raise SystemExit("Temporal unreachable")
    try:
        s = get_settings()
        await ensure_schedule(client, s.cleanup_cron, s.temporal_task_queue)
    except Exception as e:  # noqa: BLE001  (a bad cron: say so, run anyway)
        log.error("clean-up not scheduled: %s", e)
    log.info("worker listening on task queue %s", get_settings().temporal_task_queue)
    await build_worker(client).run()


if __name__ == "__main__":
    asyncio.run(main())
