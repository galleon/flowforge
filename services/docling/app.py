"""Docling: converts documents (PDF, Word, PowerPoint, Excel, HTML, images) to Markdown.

Calls a docling-serve container (compose profile `docling`) at DOCLING_URL. Layout, reading
order and tables are kept, scanned pages go through OCR. The `document` output maps straight
into the `documents` input of rag-ingest; with "Reuse earlier results" on, a file already
converted (same content) is not converted again.
"""
import os
import time
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from flowforge_sdk import Artifact, Context, Service, ServiceError

DOCLING_URL = os.environ.get("DOCLING_URL", "http://docling:5001")
#: Test hook: an httpx transport standing in for docling-serve.
TRANSPORT = None


class Inputs(BaseModel):
    file: Artifact = Field(description="PDF, DOCX, PPTX, XLSX, HTML, Markdown or an image (PNG, JPEG, TIFF…)")


class Document(BaseModel):
    name: str
    text: str = Field(description="The document as Markdown")
    metadata: dict = Field(default_factory=dict)


class Outputs(BaseModel):
    markdown: str = Field(description="The document as Markdown (tables as Markdown tables)")
    document: Document = Field(description="Name, text and metadata: map it into rag-ingest's documents")
    file: Artifact = Field(description="The Markdown as a .md file")
    seconds: float = Field(description="Conversion time")


class Config(BaseModel):
    ocr: bool = Field(True, description="Read text in scanned pages and images (slower)")
    table_mode: Literal["fast", "accurate"] = Field("accurate", description="Table structure recognition")
    timeout_s: int = Field(900, ge=10, le=7200, description="Longest conversion")


svc = Service(name="docling", version="1.0.0", mode="async", inputs=Inputs, outputs=Outputs, config=Config,
              title="Docling: convert to Markdown", tags=["documents", "rag", "genai"],
              description="Converts PDF, Office, HTML and image files to Markdown with Docling (layout, tables, OCR).")


@svc.handler
async def run(inputs: Inputs, config: Config, ctx: Context) -> Outputs:
    name = inputs.file.filename or "document"
    ctx.progress(0.05, f"reading {name}")
    data = await ctx.aread_artifact(inputs.file)
    ctx.progress(0.1, "converting with Docling")
    form = {"to_formats": "md", "do_ocr": str(config.ocr).lower(), "table_mode": config.table_mode,
            "image_export_mode": "placeholder"}
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(base_url=DOCLING_URL, timeout=config.timeout_s, transport=TRANSPORT) as c:
            r = await c.post("/v1/convert/file", data=form,
                             files={"files": (name, data, inputs.file.content_type or "application/octet-stream")})
    except httpx.TimeoutException as e:
        raise ServiceError(f"Docling took longer than {config.timeout_s}s", "timeout", retryable=True) from e
    except httpx.HTTPError as e:
        raise ServiceError(f"Docling unreachable at {DOCLING_URL} (start the `docling` compose profile): {e}",
                           "unreachable", retryable=True) from e
    if r.status_code == 429 or r.status_code >= 500:
        raise ServiceError(f"Docling: HTTP {r.status_code}: {r.text[:300]}", "conversion_failed", retryable=True)
    if r.status_code >= 400:
        raise ServiceError(f"Docling: HTTP {r.status_code}: {r.text[:300]}", "conversion_failed")
    body = r.json()
    doc = body.get("document") or {}
    md = doc.get("md_content")
    if body.get("status") not in (None, "success", "partial_success") or md is None:
        errors = "; ".join(str(e.get("error_message", e)) for e in body.get("errors") or []) or body.get("status")
        raise ServiceError(f"Docling could not convert {name}: {errors}", "conversion_failed")
    if body.get("status") == "partial_success":
        ctx.log(f"{name}: partly converted", "warning")
    seconds = round(time.perf_counter() - t0, 2)
    stem = name.rsplit(".", 1)[0]
    out = await ctx.awrite_artifact(md.encode(), f"{stem}.md", "text/markdown")
    return Outputs(markdown=md, document=Document(name=name, text=md, metadata={"source": name}), file=out,
                   seconds=seconds)


app = svc.app
