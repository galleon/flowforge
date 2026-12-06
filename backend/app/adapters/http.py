import httpx

#: Test hook: base URL prefix -> transport (e.g. httpx.ASGITransport(app=...)).
MOUNTS: dict[str, httpx.AsyncBaseTransport] = {}


def make_client(base_url: str, headers: dict | None = None, timeout: float = 30.0) -> httpx.AsyncClient:
    mounts = {prefix: t for prefix, t in MOUNTS.items()} or None
    return httpx.AsyncClient(base_url=base_url, headers=headers or {}, timeout=timeout, mounts=mounts)
