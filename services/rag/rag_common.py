"""Shared by rag-ingest and rag-search: text extraction, chunking, embedders, vector stores.

Embeddings come from a model declared on the platform (Models page: embedgemma2 on vLLM, a NIM,
Voyage AI…), which the platform resolves into ctx.models before each call: the services hold
no model of their own. Store: pgvector when RAG_DATABASE_URL is set (postgresql://…), otherwise
in memory (tests and trials: lost on restart). Each collection remembers the model it was built
with, so searches embed the query the same way.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Protocol

import httpx
from pydantic import BaseModel, Field

from flowforge_sdk import ServiceError

COLLECTION_RE = r"^[a-z0-9][a-z0-9_-]{0,62}$"
VOYAGE_URL = "https://api.voyageai.com/v1"
#: Test hook: an httpx transport standing in for the embedding servers.
TRANSPORT = None


class Hit(BaseModel):
    text: str
    score: float = Field(description="Cosine similarity, 1 = same meaning")
    document: str = Field(description="Name of the source document")
    doc_id: str
    chunk: int = Field(description="Position of the passage in its document (0, 1, …)")
    metadata: dict = Field(default_factory=dict)


# --------------------------------------------------------------------------- text
TEXT_SUFFIXES = (".txt", ".md", ".markdown", ".csv", ".json", ".html", ".htm", ".xml", ".yaml", ".yml", ".rst")
TEXT_TYPES = ("text/", "application/json", "application/xml", "application/yaml", "application/x-yaml")


def extract_text(data: bytes, filename: str, content_type: str | None) -> str:
    """Text files only: PDFs, Office files and images go through the Docling node first."""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith(TEXT_TYPES) or filename.lower().endswith(TEXT_SUFFIXES):
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("latin-1")
    raise ServiceError(f"{filename}: {ct or 'this file type'} is not text: convert it with the Docling node "
                       f"(PDF, Word, PowerPoint, HTML, images) and map its markdown here", "unsupported_file")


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


HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def chunk_markdown(text: str, size: int, overlap: int) -> list[str]:
    """Markdown (Docling's output): passages stay within a section and start with the path of
    headings above them ("Report > Results > Costs"), so a passage carries its context."""
    sections: list[tuple[list[str], list[str]]] = [([], [])]
    trail: list[tuple[int, str]] = []
    in_code = False
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.lstrip().startswith("```"):
            in_code = not in_code
        m = None if in_code else HEADING.match(line)
        if m:
            level = len(m.group(1))
            trail = [t for t in trail if t[0] < level] + [(level, m.group(2).strip())]
            sections.append(([t[1] for t in trail], []))
        else:
            sections[-1][1].append(line)
    out: list[str] = []
    for path, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            continue
        head = " > ".join(path)
        room = max(200, size - len(head) - 2) if head else size
        out += [f"{head}\n\n{c}" if head else c for c in chunk_text(body, room, min(overlap, room // 2))]
    return out


def looks_like_markdown(text: str, filename: str = "") -> bool:
    return filename.lower().endswith((".md", ".markdown")) or bool(re.search(r"^#{1,6} \S", text, re.M))


# ---------------------------------------------------------------------- embeddings
async def embed(model: dict, texts: list[str], *, query: bool, ctx=None) -> list[list[float]]:
    """Embed with a declared model (ctx.model(...)): OpenAI-compatible servers (NIM, vLLM, TEI…)
    or Voyage AI. The model's query/document prefixes are added (EmbeddingGemma expects them).
    With `ctx`, each request's tokens are reported (ctx.usage)."""
    if not texts:
        return []
    prefix = model.get("query_prefix" if query else "document_prefix") or ""
    texts = [prefix + t for t in texts]
    protocol = model.get("protocol", "openai")
    base = (model.get("base_url") or (VOYAGE_URL if protocol == "voyage" else "")).rstrip("/")
    headers = {"Authorization": f"Bearer {model['api_key']}"} if model.get("api_key") else {}
    out: list[list[float]] = []
    async with httpx.AsyncClient(timeout=300, transport=TRANSPORT) as c:
        for i in range(0, len(texts), 64):
            body: dict = {"model": model["model"], "input": texts[i:i + 64]}
            if protocol == "voyage":
                body["input_type"] = "query" if query else "document"
            try:
                r = await c.post(f"{base}/embeddings", headers=headers, json=body)
            except httpx.HTTPError as e:
                raise ServiceError(f"embedding model {model['name']} unreachable: {e}", "unreachable", retryable=True) from e
            if r.status_code == 429 or r.status_code >= 500:
                raise ServiceError(f"embedding model {model['name']}: HTTP {r.status_code}", "embedding_failed", retryable=True)
            if r.status_code >= 400:
                raise ServiceError(f"embedding model {model['name']}: HTTP {r.status_code}: {r.text[:300]}", "embedding_failed")
            answer = r.json()
            out += [d["embedding"] for d in sorted(answer["data"], key=lambda d: d["index"])]
            u = answer.get("usage") or {}
            tokens = u.get("prompt_tokens") or u.get("total_tokens") or 0
            if ctx is not None and tokens:
                ctx.usage(answer.get("model") or model["model"], tokens, 0, declared=model["name"])
    return out


# ------------------------------------------------------------------------- stores
@dataclass
class CollectionInfo:
    name: str
    embedder: str  # name of the declared model
    model: str  # model id at its endpoint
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
    # Browsing (rag-collections, rag-documents)
    async def list_collections(self) -> list[dict]: ...
    async def list_documents(self, collection: str, name: str | None, offset: int, limit: int,
                             doc_id: str | None = None) -> tuple[int, list[dict]]: ...
    async def passages(self, collection: str, doc_id: str) -> list[str] | None: ...


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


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
        self.docs[collection][doc_id] = {"name": name, "metadata": metadata, "chunks": list(zip(chunks, vectors)),
                                         "created_at": _now()}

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

    async def list_collections(self):
        out = []
        for name, info in sorted(self.collections.items()):
            docs = self.docs.get(name, {}).values()
            out.append({"name": name, "embedding_model": info.embedder, "model": info.model, "dims": info.dims,
                        **(await self.stats(name)), "created_at": None,
                        "updated_at": max((d["created_at"] for d in docs), default=None)})
        return out

    async def list_documents(self, collection, name, offset, limit, doc_id=None):
        docs = [{"doc_id": k, "name": d["name"], "metadata": d["metadata"], "chunks": len(d["chunks"]),
                 "created_at": d["created_at"]}
                for k, d in self.docs.get(collection, {}).items()
                if (not name or name.lower() in d["name"].lower()) and (doc_id is None or k == doc_id)]
        docs.sort(key=lambda d: d["name"])
        return len(docs), docs[offset:offset + limit]

    async def passages(self, collection, doc_id):
        d = self.docs.get(collection, {}).get(doc_id)
        return None if d is None else [t for t, _ in d["chunks"]]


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

    async def list_collections(self):
        pool = await self._pool()
        rows = await pool.fetch(
            """SELECT c.name, c.embedder, c.model, c.dims, c.created_at, count(d.doc_id) AS documents,
                      coalesce(sum(d.chunks), 0) AS chunks, max(d.created_at) AS updated_at
               FROM rag.collections c LEFT JOIN rag.documents d ON d.collection = c.name
               GROUP BY c.name ORDER BY c.name""")
        return [{"name": r["name"], "embedding_model": r["embedder"], "model": r["model"], "dims": r["dims"],
                 "documents": r["documents"], "chunks": int(r["chunks"]), "created_at": _iso(r["created_at"]),
                 "updated_at": _iso(r["updated_at"])} for r in rows]

    async def list_documents(self, collection, name, offset, limit, doc_id=None):
        pool = await self._pool()
        like = f"%{name}%" if name else None
        where = "collection = $1 AND ($2::text IS NULL OR name ILIKE $2) AND ($3::text IS NULL OR doc_id = $3)"
        total = await pool.fetchval(f"SELECT count(*) FROM rag.documents WHERE {where}", collection, like, doc_id)
        rows = await pool.fetch(f"SELECT doc_id, name, metadata, chunks, created_at FROM rag.documents WHERE {where} "
                                "ORDER BY name, doc_id OFFSET $4 LIMIT $5", collection, like, doc_id, offset, limit)
        return total, [{"doc_id": r["doc_id"], "name": r["name"], "chunks": r["chunks"], "created_at": _iso(r["created_at"]),
                        "metadata": json.loads(r["metadata"]) if isinstance(r["metadata"], str) else r["metadata"]}
                       for r in rows]

    async def passages(self, collection, doc_id):
        pool = await self._pool()
        if not await self.has_document(collection, doc_id):
            return None
        rows = await pool.fetch("SELECT text FROM rag.chunks WHERE collection = $1 AND doc_id = $2 ORDER BY idx",
                                collection, doc_id)
        return [r["text"] for r in rows]


def _iso(t) -> str | None:
    return t.isoformat() if t is not None else None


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
