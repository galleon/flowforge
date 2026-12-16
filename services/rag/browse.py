"""rag-collections and rag-documents: what the vector collections hold, read-only.

One process, two services (register each by its URL, as the Storage page does):
    http://rag-browse:8000/collections    rag-collections: the collections, with their model and size
    http://rag-browse:8000/documents      rag-documents: a collection's documents, or one document's passages

Agents can use them as tools too ("which documents does the handbook have?").
"""
from fastapi import FastAPI
from pydantic import BaseModel, Field

from flowforge_sdk import Context, Service, ServiceError
from rag_common import COLLECTION_RE, get_store


class NoInputs(BaseModel):
    pass


class Collection(BaseModel):
    name: str
    embedding_model: str = Field(description="The declared model it was built with: search it with this one")
    model: str = Field(description="That model's id at its endpoint")
    dims: int
    documents: int
    chunks: int = Field(description="Passages")
    created_at: str | None = None
    updated_at: str | None = Field(None, description="When a document was last added or replaced")


class CollectionsOut(BaseModel):
    collections: list[Collection]


collections = Service(name="rag-collections", version="1.0.0", mode="sync", inputs=NoInputs, outputs=CollectionsOut,
                      title="RAG: collections", tags=["rag", "browse"],
                      description="Lists the vector collections: their embedding model, documents and passages.")


@collections.handler
async def list_collections(inputs: NoInputs, config: BaseModel, ctx: Context) -> CollectionsOut:
    return CollectionsOut(collections=[Collection(**c) for c in await get_store().list_collections()])


class DocumentsIn(BaseModel):
    collection: str = Field(pattern=COLLECTION_RE, description="The collection")
    doc_id: str | None = Field(None, description="A document's id: its passages, in order, instead of the list")
    name: str | None = Field(None, description="Only documents whose name contains this")
    offset: int = Field(0, ge=0)
    limit: int = Field(50, ge=1, le=500)


class Document(BaseModel):
    doc_id: str
    name: str
    chunks: int = Field(description="Passages")
    metadata: dict = Field(default_factory=dict)
    created_at: str | None = Field(None, description="When it was added (or last replaced)")


class DocumentsOut(BaseModel):
    collection: str
    total: int = Field(description="Documents matching, all pages")
    documents: list[Document]
    passages: list[str] | None = Field(None, description="The passages of doc_id, when given")


documents = Service(name="rag-documents", version="1.0.0", mode="sync", inputs=DocumentsIn, outputs=DocumentsOut,
                    title="RAG: documents", tags=["rag", "browse"],
                    description="Lists the documents of a vector collection, or the passages of one of them.")


@documents.handler
async def list_documents(inputs: DocumentsIn, config: BaseModel, ctx: Context) -> DocumentsOut:
    store = get_store()
    if await store.collection(inputs.collection) is None:
        raise ServiceError(f"no collection {inputs.collection!r}", "no_collection")
    if inputs.doc_id:
        passages = await store.passages(inputs.collection, inputs.doc_id)
        if passages is None:
            raise ServiceError(f"no document {inputs.doc_id!r} in {inputs.collection!r}", "no_document")
        _, doc = await store.list_documents(inputs.collection, None, 0, 1, doc_id=inputs.doc_id)
        return DocumentsOut(collection=inputs.collection, total=1, documents=[Document(**d) for d in doc], passages=passages)
    total, docs = await store.list_documents(inputs.collection, inputs.name, inputs.offset, inputs.limit)
    return DocumentsOut(collection=inputs.collection, total=total, documents=[Document(**d) for d in docs])


app = FastAPI(title="RAG browsing")
app.mount("/collections", collections.app)
app.mount("/documents", documents.app)
