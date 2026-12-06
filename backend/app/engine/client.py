"""Connection to Temporal, shared by the API (start/cancel runs) and the worker."""
from __future__ import annotations

import asyncio

from temporalio.client import Client

from ..config import get_settings

_client: Client | None = None
_lock = asyncio.Lock()


class EngineUnavailable(Exception):
    pass


async def get_client() -> Client:
    global _client
    if _client is not None:
        return _client
    s = get_settings()
    if not s.temporal_address:
        raise EngineUnavailable("the workflow engine is not configured (FLOWFORGE_TEMPORAL_ADDRESS)")
    async with _lock:
        if _client is None:
            try:
                _client = await asyncio.wait_for(Client.connect(s.temporal_address, namespace=s.temporal_namespace), 10)
            except Exception as e:
                raise EngineUnavailable(f"cannot reach the workflow engine: {e}") from e
    return _client


def set_client(client: Client | None) -> None:
    """Tests inject a client connected to a test server."""
    global _client
    _client = client


def temporal_id(run_id: str) -> str:
    return f"run-{run_id}"
