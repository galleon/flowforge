"""rag-search: finds the passages of a collection closest in meaning to a query.

The query is embedded with the model the collection was built with (see rag-ingest). Map the hits into an
LLM prompt with a template, e.g.
  {% for h in nodes.search.outputs.hits %}[{{ loop.index }}] {{ h.document }}: {{ h.text }}
  {% endfor %}
"""
from pydantic import BaseModel, Field

from flowforge_sdk import Context, Service, ServiceError, model_field
from rag_common import COLLECTION_RE, Hit, embed, get_store


class Inputs(BaseModel):
    query: str = Field(min_length=1, description="What to look for, in words")
    top_k: int = Field(5, ge=1, le=100, description="How many passages to return")
    documents: list[str] | None = Field(None, description="Only search these documents (by name)")


class Outputs(BaseModel):
    hits: list[Hit] = Field(description="Best passages first")
    collection: str


class Config(BaseModel):
    collection: str = Field("default", pattern=COLLECTION_RE, description="Collection to search")
    embedding_model: str | None = model_field("embedding", description="The embedding model the collection was "
                                                                       "built with (e.g. embedgemma2)")
    min_score: float = Field(0.0, ge=-1, le=1, description="Leave out passages less similar than this")


svc = Service(name="rag-search", version="1.0.0", mode="sync", inputs=Inputs, outputs=Outputs, config=Config,
              title="RAG: search", tags=["rag", "genai"],
              description="Returns the passages of a vector collection closest in meaning to a query.")


@svc.handler
async def run(inputs: Inputs, config: Config, ctx: Context) -> Outputs:
    store = get_store()
    info = await store.collection(config.collection)
    if info is None:
        raise ServiceError(f"no collection {config.collection!r}: add documents to it with rag-ingest first",
                           "no_collection")
    model = ctx.model(config.embedding_model, "embedding")
    if (info.embedder, info.model) != (model["name"], model["model"]):
        raise ServiceError(f"collection {config.collection!r} was built with {info.embedder} ({info.model}): "
                           f"search it with that model", "embedder_mismatch")
    (vector,) = await embed(model, [inputs.query], query=True, ctx=ctx)
    hits = await store.search(info, vector, inputs.top_k, inputs.documents)
    return Outputs(hits=[h for h in hits if h.score >= config.min_score], collection=config.collection)


app = svc.app
