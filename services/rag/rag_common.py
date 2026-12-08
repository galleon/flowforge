"""Shared by rag-ingest and rag-search: text extraction, chunking, embedders, vector stores.

Store: pgvector when RAG_DATABASE_URL is set (postgresql://…), otherwise in memory (for
tests and trials: lost on restart). Each collection remembers the embedder it was built with,
so searches embed the query the same way.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import os
import re
from dataclasses import dataclass, field
from typing import Literal, Protocol

import httpx
from pydantic import BaseModel, Field, SecretStr

from flowforge_sdk import ServiceError

COLLECTION_RE = r"^[a-z0-9][a-z0-9_-]{0,62}$"
Embedder = Literal["local", "voyage", "hash"]
DEFAULT_MODELS = {"local": "BAAI/bge-small-en-v1.5", "voyage": "voyage-3.5", "hash": "hash-512"}
VOYAGE_URL = "https://api.voyageai.com/v1/embeddings"
#: Test hook: an httpx transport standing in for the Voyage API.
TRANSPORT = None


class Hit(BaseModel):
    text: str
    score: float = Field(description="Cosine similarity, 1 = same meaning")
    document: str = Field(description="Name of the source document")
    doc_id: str
    chunk: int = Field(description="Position of the passage in its document (0, 1, …)")
    metadata: dict = Field(default_factory=dict)


# --------------------------------------------------------------------------- text
TEXT_TYPES = ("text/", "application/json", "application/xml", "application/yaml", "application/x-yaml")


def extract_text(data: bytes, filename: str, content_type: str | None) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    name = filename.lower()
    if ct == "application/pdf" or name.endswith(".pdf"):
        try:
            from pypdf import PdfReader
        except ImportError as e:  # pragma: no cover
            raise ServiceError("PDF support needs pypdf", "unsupported_file") from e
        try:
            reader = PdfReader(io.BytesIO(data))
            return "\n\n".join((p.extract_text() or "") for p in reader.pages)
        except Exception as e:
            raise ServiceError(f"{filename}: cannot read the PDF ({e})", "bad_file") from e
    if ct.startswith(TEXT_TYPES) or name.endswith((".txt", ".md", ".markdown", ".csv", ".json", ".html", ".htm", ".xml", ".yaml", ".yml", ".rst")) or not ct:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("latin-1")
    raise ServiceError(f"{filename}: unsupported file type {ct or '?'} (text, Markdown, JSON, PDF)", "unsupported_file")


def chunk_text(text: str, size: int, overlap: int) -> list[str]:
    """Passages of about `size` characters, cut at paragraph, then sentence, then word bounds,
    each starting with the last `overlap` characters of the previous one."""
    text = re.sub(r"[ \t]+", " ", text.replace("\r\n", "\n")).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    if not text:
        return []
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            window = text[start:end]
            for sep in ("\n\n", "\n", ". ", " "):
                cut = window.rfind(sep)
                if cut > size // 2:
                    end = start + cut + len(sep)
                    break
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(text):
            break
        nxt = max(end - overlap, start + 1)
        sp = text.find(" ", nxt)  # start on a word
        start = sp + 1 if 0 <= sp < end else nxt
    return chunks


# ---------------------------------------------------------------------- embedders
def _normalize(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def hash_embed(texts: list[str], dims: int = 512) -> list[list[float]]:
    """Lexical embedding by feature hashing (words and word pairs): offline and exact
    repeatable, but matches words, not meaning. For tests and demos."""
    out = []
    for t in texts:
        v = [0.0] * dims
        words = re.findall(r"\w+", t.lower())
        for f in words + [a + " " + b for a, b in zip(words, words[1:])]:
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "big")
            v[h % dims] += 1.0 if (h >> 32) & 1 else -1.0
        out.append(_normalize(v))
    return out


_local_models: dict[str, object] = {}


def _local_embed(model: str, texts: list[str], query: bool) -> list[list[float]]:
    try:
        from fastembed import TextEmbedding
    except ImportError as e:
        raise ServiceError("the local embedder needs fastembed (installed in the rag image)", "no_embedder") from e
    m = _local_models.get(model)
    if m is None:
        m = _local_models[model] = TextEmbedding(model_name=model, cache_dir=os.environ.get("FASTEMBED_CACHE_PATH"))
    vecs = m.query_embed(texts) if query else m.embed(texts)
    return [[float(x) for x in v] for v in vecs]


async def embed(embedder: str, model: str, texts: list[str], *, query: bool, api_key: SecretStr | None) -> list[list[float]]:
    if not texts:
        return []
    if embedder == "hash":
        return hash_embed(texts, int(model.rsplit("-", 1)[-1]) if model.startswith("hash-") else 512)
    if embedder == "local":
        return await asyncio.to_thread(_local_embed, model, texts, query)
    if embedder == "voyage":
        key = api_key.get_secret_value() if api_key else os.environ.get("VOYAGE_API_KEY")
        if not key:
            raise ServiceError("no Voyage API key: set the api_key secret on the instance, or VOYAGE_API_KEY on the "
                               "rag services", "no_api_key")
        out: list[list[float]] = []
        async with httpx.AsyncClient(timeout=120, transport=TRANSPORT) as c:
            for i in range(0, len(texts), 128):
                try:
                    r = await c.post(VOYAGE_URL, headers={"Authorization": f"Bearer {key}"},
                                     json={"input": texts[i:i + 128], "model": model,
                                           "input_type": "query" if query else "document"})
                except httpx.HTTPError as e:
                    raise ServiceError(f"cannot reach Voyage AI: {e}", "unreachable", retryable=True) from e
                if r.status_code in (429,) or r.status_code >= 500:
                    raise ServiceError(f"Voyage AI: HTTP {r.status_code}", "embedding_failed", retryable=True)
                if r.status_code >= 400:
                    raise ServiceError(f"Voyage AI: HTTP {r.status_code}: {r.text[:300]}", "embedding_failed")
                out += [d["embedding"] for d in sorted(r.json()["data"], key=lambda d: d["index"])]
        return out
    raise ServiceError(f"unknown embedder {embedder!r}", "bad_config")


# ------------------------------------------------------------------------- stores
@dataclass
class CollectionInfo:
    name: str
    embedder: str
    model: str
    dims: int


class Store(Protocol):
    async def collection(self, name: str) -> CollectionInfo | None: ...
    async def create_collection(self, info: CollectionInfo) -> None: ...
    async def has_document(self, collection: str, doc_id: str) -> bool: ...
    async def put_document(self, collection: str, doc_id: str, name: str, metadata: dict,
                           chunks: list[str], vectors: list[list[float]]) -> None: ...
    async def search(self, info: CollectionInfo, vector: list[float], top_k: int,
                     documents: list[str] | None) -> list[Hit]: ...
    async def stats(self, collection: str) -> dict: ...


@dataclass
class MemoryStore:
    collections: dict[str, CollectionInfo] = field(default_factory=dict)
    docs: dict[str, dict[str, dict]] = field(default_factory=dict)  # collection -> doc_id -> doc

    async def collection(self, name):
        return self.collections.get(name)

    async def create_collection(self, info):
        self.collections.setdefault(info.name, info)
        self.docs.setdefault(info.name, {})

    async def has_document(self, collection, doc_id):
        return doc_id in self.docs.get(collection, {})

    async def put_document(self, collection, doc_id, name, metadata, chunks, vectors):
        self.docs[collection][doc_id] = {"name": name, "metadata": metadata, "chunks": list(zip(chunks, vectors))}

    async def search(self, info, vector, top_k, documents):
        scored = []
        for doc_id, d in self.docs.get(info.name, {}).items():
            if documents and d["name"] not in documents:
                continue
            for i, (text, v) in enumerate(d["chunks"]):
                score = sum(a * b for a, b in zip(vector, v))
                scored.append(Hit(text=text, score=round(score, 6), document=d["name"], doc_id=doc_id, chunk=i,
                                  metadata=d["metadata"]))
        return sorted(scored, key=lambda h: -h.score)[:top_k]

    async def stats(self, collection):
        docs = self.docs.get(collection, {})
        return {"documents": len(docs), "chunks": sum(len(d["chunks"]) for d in docs.values())}


def _vec(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"


class PgStore:
    """pgvector: one table of passages for all collections, with an HNSW index per collection
    (a partial index on its dimension)."""

    def __init__(self, dsn: str):
        self.dsn = dsn
        self.pool = None
        self._lock = asyncio.Lock()

    async def _pool(self):
        if self.pool is None:
            async with self._lock:
                if self.pool is None:
                    import asyncpg
                    try:
                        pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=5)
                    except Exception as e:
                        raise ServiceError(f"vector store unreachable: {e}", "store_unreachable", retryable=True) from e
                    async with pool.acquire() as c:
                        await c.execute("""
                            CREATE EXTENSION IF NOT EXISTS vector;
                            CREATE SCHEMA IF NOT EXISTS rag;
                            CREATE TABLE IF NOT EXISTS rag.collections (
                                name text PRIMARY KEY, embedder text NOT NULL, model text NOT NULL,
                                dims int NOT NULL, created_at timestamptz NOT NULL DEFAULT now());
                            CREATE TABLE IF NOT EXISTS rag.documents (
                                collection text NOT NULL REFERENCES rag.collections ON DELETE CASCADE,
                                doc_id text NOT NULL, name text NOT NULL, metadata jsonb NOT NULL DEFAULT '{}',
                                chunks int NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
                                PRIMARY KEY (collection, doc_id));
                            CREATE TABLE IF NOT EXISTS rag.chunks (
                                collection text NOT NULL, doc_id text NOT NULL, idx int NOT NULL,
                                text text NOT NULL, embedding vector NOT NULL,
                                PRIMARY KEY (collection, doc_id, idx),
                                FOREIGN KEY (collection, doc_id) REFERENCES rag.documents ON DELETE CASCADE);
                        """)
                    self.pool = pool
        return self.pool

    async def collection(self, name):
        pool = await self._pool()
        r = await pool.fetchrow("SELECT name, embedder, model, dims FROM rag.collections WHERE name = $1", name)
        return CollectionInfo(**dict(r)) if r else None

    async def create_collection(self, info):
        pool = await self._pool()
        index = "chunks_hnsw_" + hashlib.sha1(info.name.encode()).hexdigest()[:16]
        async with pool.acquire() as c, c.transaction():
            await c.execute("INSERT INTO rag.collections (name, embedder, model, dims) VALUES ($1, $2, $3, $4) "
                            "ON CONFLICT DO NOTHING", info.name, info.embedder, info.model, info.dims)
            # names are checked against COLLECTION_RE: safe as a literal
            await c.execute(f"CREATE INDEX IF NOT EXISTS {index} ON rag.chunks USING hnsw "
                            f"((embedding::vector({info.dims})) vector_cosine_ops) WHERE collection = '{info.name}'")

    async def has_document(self, collection, doc_id):
        pool = await self._pool()
        return bool(await pool.fetchval("SELECT 1 FROM rag.documents WHERE collection = $1 AND doc_id = $2",
                                        collection, doc_id))

    async def put_document(self, collection, doc_id, name, metadata, chunks, vectors):
        pool = await self._pool()
        async with pool.acquire() as c, c.transaction():
            await c.execute("DELETE FROM rag.documents WHERE collection = $1 AND doc_id = $2", collection, doc_id)
            await c.execute("INSERT INTO rag.documents (collection, doc_id, name, metadata, chunks) "
                            "VALUES ($1, $2, $3, $4::jsonb, $5)", collection, doc_id, name, json.dumps(metadata), len(chunks))
            await c.executemany("INSERT INTO rag.chunks (collection, doc_id, idx, text, embedding) "
                                "VALUES ($1, $2, $3, $4, $5::vector)",
                                [(collection, doc_id, i, t, _vec(v)) for i, (t, v) in enumerate(zip(chunks, vectors))])

    async def search(self, info, vector, top_k, documents):
        pool = await self._pool()
        d = info.dims
        rows = await pool.fetch(
            f"""SELECT c.text, c.doc_id, c.idx, d.name, d.metadata,
                       1 - (c.embedding::vector({d}) <=> $2::vector({d})) AS score
                FROM rag.chunks c JOIN rag.documents d USING (collection, doc_id)
                WHERE c.collection = $1 AND ($4::text[] IS NULL OR d.name = ANY($4))
                ORDER BY c.embedding::vector({d}) <=> $2::vector({d}) LIMIT $3""",
            info.name, _vec(vector), top_k, documents or None)
        return [Hit(text=r["text"], score=round(float(r["score"]), 6), document=r["name"], doc_id=r["doc_id"],
                    chunk=r["idx"], metadata=json.loads(r["metadata"]) if isinstance(r["metadata"], str) else r["metadata"])
                for r in rows]

    async def stats(self, collection):
        pool = await self._pool()
        r = await pool.fetchrow("SELECT count(*) AS documents, coalesce(sum(chunks), 0) AS chunks "
                                "FROM rag.documents WHERE collection = $1", collection)
        return {"documents": r["documents"], "chunks": int(r["chunks"])}


_store: Store | None = None


def get_store() -> Store:
    global _store
    if _store is None:
        dsn = os.environ.get("RAG_DATABASE_URL")
        _store = PgStore(dsn) if dsn else MemoryStore()
    return _store


def set_store(store: Store | None) -> None:
    """Test hook."""
    global _store
    _store = store
