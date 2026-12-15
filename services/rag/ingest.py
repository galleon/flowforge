"""rag-ingest: adds documents to a collection of a vector store, for rag-search to find.

Text files and texts (e.g. the markdown of the Docling node, for PDFs and Office files) are cut
into passages (along Markdown headings when there are some), embedded with a declared model and
stored. A document already in the collection (same content) is not embedded again, so a
workflow can index the same folder on every run and only pay for what is new.
"""
import hashlib

from pydantic import BaseModel, Field

from flowforge_sdk import Artifact, Context, Service, ServiceError, model_field
from rag_common import (COLLECTION_RE, CollectionInfo, chunk_markdown, chunk_text, embed, extract_text, get_store,
                        looks_like_markdown)


class Document(BaseModel):
    name: str = Field(description="Shown as the source of the passages found")
    text: str
    metadata: dict = Field(default_factory=dict)


class Inputs(BaseModel):
    files: list[Artifact] = Field(default_factory=list, description="Text, Markdown or JSON files (convert PDFs and "
                                                                   "Office files with the Docling node)")
    documents: list[Document] = Field(default_factory=list, description="Texts given directly")
    metadata: dict = Field(default_factory=dict, description="Added to every document (source, date…)")


class Indexed(BaseModel):
    name: str
    doc_id: str = Field(description="Fingerprint of the content")
    status: str = Field(description="indexed, or unchanged when it was already in the collection")
    chunks: int


class Outputs(BaseModel):
    collection: str
    documents: list[Indexed]
    indexed: int = Field(description="Documents embedded by this call")
    unchanged: int = Field(description="Documents already in the collection, skipped")
    chunks: int = Field(description="Passages embedded by this call")
    total_documents: int = Field(description="Documents in the collection now")


class Config(BaseModel):
    collection: str = Field("default", pattern=COLLECTION_RE, description="Collection to add to (created if needed)")
    embedding_model: str | None = model_field("embedding", description="Embedding model declared on the platform "
                                                                       "(e.g. embedgemma2)")
    chunk_size: int = Field(1200, ge=200, le=8000, description="Passage length, in characters")
    chunk_overlap: int = Field(200, ge=0, le=2000, description="Characters repeated between passages")
    reindex: bool = Field(False, description="Embed documents again even when already in the collection")


svc = Service(name="rag-ingest", version="1.0.0", mode="async", inputs=Inputs, outputs=Outputs, config=Config,
              title="RAG: add documents", tags=["rag", "genai"],
              description="Cuts documents into passages, embeds them and stores them in a vector collection; "
                          "documents already there are skipped.")


@svc.handler
async def run(inputs: Inputs, config: Config, ctx: Context) -> Outputs:
    store = get_store()
    model = ctx.model(config.embedding_model, "embedding")
    info = await store.collection(config.collection)
    if info and (info.embedder, info.model) != (model["name"], model["model"]):
        raise ServiceError(f"collection {config.collection!r} was built with {info.embedder} ({info.model}): use that "
                           f"model, or another collection", "embedder_mismatch")

    docs: list[tuple[str, str, dict]] = []  # name, text, metadata
    for i, f in enumerate(inputs.files):
        ctx.progress(i / max(1, len(inputs.files)) * 0.2, f"reading {f.filename or 'file'}")
        data = await ctx.aread_artifact(f)
        docs.append((f.filename or f"file-{i + 1}", extract_text(data, f.filename or "", f.content_type), {}))
    docs += [(d.name, d.text, d.metadata) for d in inputs.documents]
    if not docs:
        raise ServiceError("nothing to index: map files or documents", "no_input")

    results: list[Indexed] = []
    embedded = 0
    for i, (name, text, meta) in enumerate(docs):
        ctx.check_cancelled()
        doc_id = hashlib.sha256(text.encode()).hexdigest()[:32]
        if info and not config.reindex and await store.has_document(config.collection, doc_id):
            results.append(Indexed(name=name, doc_id=doc_id, status="unchanged", chunks=0))
            continue
        overlap = min(config.chunk_overlap, config.chunk_size // 2)
        chunks = (chunk_markdown if looks_like_markdown(text, name) else chunk_text)(text, config.chunk_size, overlap)
        if not chunks:
            ctx.log(f"{name}: no text, skipped", "warning")
            results.append(Indexed(name=name, doc_id=doc_id, status="empty", chunks=0))
            continue
        ctx.progress(0.2 + 0.8 * i / len(docs), f"embedding {name} ({len(chunks)} passages)")
        vectors = await embed(model, chunks, query=False, ctx=ctx)
        if info is None:
            info = CollectionInfo(config.collection, model["name"], model["model"], len(vectors[0]))
            await store.create_collection(info)
        await store.put_document(config.collection, doc_id, name, {**inputs.metadata, **meta}, chunks, vectors)
        embedded += len(chunks)
        results.append(Indexed(name=name, doc_id=doc_id, status="indexed", chunks=len(chunks)))
        ctx.log(f"{name}: {len(chunks)} passages")

    stats = await store.stats(config.collection) if info else {"documents": 0}
    return Outputs(collection=config.collection, documents=results,
                   indexed=sum(r.status == "indexed" for r in results),
                   unchanged=sum(r.status == "unchanged" for r in results),
                   chunks=embedded, total_documents=stats["documents"])


app = svc.app
