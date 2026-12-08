"""A fake OpenAI-compatible server (stands in for a NIM or vLLM): models, embeddings, chat."""
import hashlib
import json
import math
import re

import httpx
import pytest

import rag_common
from app.adapters import http as adapter_http


BASE = "http://models/v1"


def embed_text(t: str, dims: int = 64) -> list[float]:
    v = [0.0] * dims
    words = re.findall(r"\w+", t.lower())
    for w in words:
        h = int.from_bytes(hashlib.blake2b(w.encode(), digest_size=8).digest(), "big")
        v[h % dims] += 1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


class FakeServer:
    def __init__(self, served=("embed-1", "chat-1")):
        self.served = list(served)
        self.requests: list[dict] = []
        self.replies: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.requests.append({"path": path, "body": body, "auth": request.headers.get("authorization")})
        if path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": [{"id": m} for m in self.served]})
        if path.endswith("/embeddings"):
            if body["model"] not in self.served:
                return httpx.Response(404, json={"error": "no such model"})
            return httpx.Response(200, json={"data": [{"index": i, "embedding": embed_text(t)}
                                                      for i, t in enumerate(body["input"])]})
        if path.endswith("/chat/completions"):
            text = self.replies.pop(0) if self.replies else "Hello from chat-1"
            chunks = [{"model": body["model"], "choices": [{"delta": {"content": text[i:i + 5]}, "finish_reason": None}]}
                      for i in range(0, len(text), 5)]
            chunks.append({"model": body["model"], "choices": [{"delta": {}, "finish_reason": "stop"}]})
            chunks.append({"model": body["model"], "choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 5}})
            sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())
        return httpx.Response(404)


@pytest.fixture
def model_server(api, monkeypatch):
    fake = FakeServer()
    transport = httpx.MockTransport(fake.handler)
    adapter_http.MOUNTS["http://models"] = transport  # the platform's checks
    monkeypatch.setattr(rag_common, "TRANSPORT", transport)  # the RAG services
    fake.transport = transport  # for the llm service: claude.module.OPENAI_TRANSPORT = …
    return fake


async def declare(api, h, name="embedder", kind="embedding", model="embed-1", **extra):
    r = await api.post("/api/models", headers=h, json={"name": name, "kind": kind, "protocol": "openai",
                                                       "base_url": BASE, "model": model, **extra})
    assert r.status_code == 201, r.text
    return r.json()
