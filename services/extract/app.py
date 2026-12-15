"""Extract: fields from a document, as JSON matching a schema set on the node.

The document (PDF, Office, image… or text) is converted to Markdown with Docling, then a chat
model declared on the platform (gemma4…) reads it and answers with JSON constrained to the
node's `output_schema` (the server enforces it while generating: vLLM, NIM and other
OpenAI-compatible servers with `response_format: json_schema`). The answer is validated against
the full schema; when it does not match, the model is asked again with the errors.

The same service serves any document type: an invoice, a purchase order, a CV, a delivery note:
only the schema and the instructions change. `data` is typed by the schema in the workflow
editor, so downstream nodes map its fields directly.
"""
import copy
import json
import os
import time
from typing import Any, Literal

import httpx
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, Field

from flowforge_sdk import Artifact, Context, Service, ServiceError, model_field

DOCLING_URL = os.environ.get("DOCLING_URL", "http://docling:5001")
#: Test hooks: httpx transports standing in for docling-serve and for the chat model server.
DOCLING_TRANSPORT = None
MODEL_TRANSPORT = None

TEXT_TYPES = ("text/", "application/json", "application/xml", "application/yaml")
# JSON Schema keywords constrained decoding does not take: left out of what is sent, checked here.
UNSUPPORTED = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength",
               "maxLength", "pattern", "minItems", "maxItems", "uniqueItems", "minProperties", "maxProperties",
               "patternProperties", "dependentRequired", "dependentSchemas", "if", "then", "else", "not",
               "contains", "minContains", "maxContains", "unevaluatedProperties", "unevaluatedItems",
               "propertyNames", "examples", "default", "$schema", "$id", "title"}
FORMATS = {"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"}

DEFAULT_INSTRUCTIONS = (
    "You extract data from a document. Fill every field of the JSON schema from the document only: "
    "copy names, identifiers and references exactly as written, give amounts and quantities as plain "
    "numbers (no currency signs or thousands separators), dates as YYYY-MM-DD. When a value is not "
    "in the document, use null if the schema allows it, otherwise your best reading of the document. "
    "Never invent line items."
)


class Inputs(BaseModel):
    file: Artifact | None = Field(None, description="The document: PDF, DOCX, XLSX, PPTX, HTML, an image, or text")
    text: str | None = Field(None, description="Or the document's text (Markdown) directly, instead of a file")
    hints: str | None = Field(None, description="Extra instructions for this document (optional)")


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0


class Outputs(BaseModel):
    data: Any = Field(None, description="The extracted fields, typed by the output_schema config",
                      json_schema_extra={"x-schema-from-config": "output_schema"})
    markdown: str = Field(description="The document as Markdown (what the model read)")
    model: str = Field(description="The model that answered")
    attempts: int = Field(description="Model calls needed to get an answer matching the schema")
    usage: Usage
    seconds: float = Field(description="Total time (conversion and extraction)")


class Config(BaseModel):
    chat_model: str | None = model_field("chat", description="The chat model that reads the document (e.g. gemma4)")
    output_schema: dict = Field(description="JSON Schema of the fields to extract (an object). Descriptions on the "
                                            "properties guide the model: say what each field is and where to find it")
    instructions: str = Field(DEFAULT_INSTRUCTIONS, description="System prompt: how to read the document and fill "
                                                                "the fields")
    retries: int = Field(2, ge=0, le=5, description="Times to ask the model again when its answer breaks the schema")
    max_tokens: int = Field(8000, ge=256, le=64000, description="Longest answer, in tokens")
    ocr: bool = Field(True, description="Docling: read text in scanned pages and images")
    table_mode: Literal["fast", "accurate"] = Field("accurate", description="Docling: table structure recognition")
    max_chars: int = Field(120_000, ge=1000, le=2_000_000, description="Longest Markdown sent to the model "
                                                                        "(longer documents are cut)")
    timeout_s: int = Field(900, ge=10, le=7200, description="Longest conversion, and longest model call")


svc = Service(name="extract", version="1.0.0", mode="async", inputs=Inputs, outputs=Outputs, config=Config,
              title="Extract fields from a document",
              description="Docling reads the document, a declared chat model fills a JSON Schema you set on the node; "
                          "the answer is constrained and validated against it.",
              tags=["documents", "genai", "extraction"], token=os.getenv("SERVICE_TOKEN") or None)


def wire_schema(schema: dict) -> dict:
    """The schema as constrained decoding takes it: unsupported keywords dropped, objects closed."""
    def walk(s: Any) -> Any:
        if isinstance(s, list):
            return [walk(x) for x in s]
        if not isinstance(s, dict):
            return s
        out: dict = {}
        for k, v in s.items():
            if k in UNSUPPORTED or k.startswith("x-") or k == "additionalProperties":
                continue
            if k == "format" and v not in FORMATS:
                continue
            if k in ("properties", "$defs", "definitions") and isinstance(v, dict):
                out[k] = {name: walk(x) for name, x in v.items()}
            elif k in ("items", "anyOf", "allOf", "oneOf", "prefixItems"):
                out["anyOf" if k == "oneOf" else k] = walk(v)
            else:
                out[k] = copy.deepcopy(v)
        if out.get("type") == "object" or "properties" in out:
            out["additionalProperties"] = False
        return out

    return walk(schema)


def check_schema(schema: dict) -> Draft202012Validator:
    try:
        Draft202012Validator.check_schema(schema)
    except Exception as e:  # noqa: BLE001
        raise ServiceError(f"output_schema is not a valid JSON Schema: {e}", "invalid_config") from e
    if schema.get("type") != "object":
        raise ServiceError("output_schema must describe an object (wrap lists in a property)", "invalid_config")
    return Draft202012Validator(schema, format_checker=FormatChecker())


def schema_errors(validator: Draft202012Validator, data: Any, limit: int = 8) -> list[str]:
    errors = sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path))[:limit]
    return [f"{'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}" for e in errors]


async def to_markdown(inputs: Inputs, config: Config, ctx: Context) -> tuple[str, str]:
    """The document as Markdown, and its name."""
    if inputs.file is None:
        if not (inputs.text or "").strip():
            raise ServiceError("give the document as `file` or `text`", "invalid_inputs")
        return inputs.text, "document"
    name = inputs.file.filename or "document"
    data = await ctx.aread_artifact(inputs.file)
    ctype = (inputs.file.content_type or "").split(";")[0].lower()
    if ctype.startswith(TEXT_TYPES) or name.lower().endswith((".md", ".txt")):
        return data.decode("utf-8", "replace"), name
    ctx.progress(0.1, f"converting {name} with Docling")
    form = {"to_formats": "md", "do_ocr": str(config.ocr).lower(), "table_mode": config.table_mode,
            "image_export_mode": "placeholder"}
    try:
        async with httpx.AsyncClient(base_url=DOCLING_URL, timeout=config.timeout_s, transport=DOCLING_TRANSPORT) as c:
            r = await c.post("/v1/convert/file", data=form,
                             files={"files": (name, data, ctype or "application/octet-stream")})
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
    md = (body.get("document") or {}).get("md_content")
    if body.get("status") not in (None, "success", "partial_success") or md is None:
        errors = "; ".join(str(e.get("error_message", e)) for e in body.get("errors") or []) or body.get("status")
        raise ServiceError(f"Docling could not convert {name}: {errors}", "conversion_failed")
    if body.get("status") == "partial_success":
        ctx.log(f"{name}: partly converted", "warning")
    return md, name


async def chat(m: dict, messages: list[dict], schema: dict, config: Config) -> tuple[str, str, str, Usage, int]:
    """One constrained chat completion (streamed, OpenAI-compatible): text, model, finish reason, usage
    (prompt tokens include the cached ones) and cached prompt tokens."""
    body = {"model": m["model"], "messages": messages, "max_tokens": config.max_tokens, "temperature": 0,
            "stream": True, "stream_options": {"include_usage": True},
            "response_format": {"type": "json_schema", "json_schema": {"name": "extraction", "schema": schema,
                                                                       "strict": True}}}
    headers = {"Authorization": f"Bearer {m['api_key']}"} if m.get("api_key") else {}
    text, model, finish, usage, cached = [], m["model"], "", Usage(), 0
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(config.timeout_s, connect=10), transport=MODEL_TRANSPORT) as c:
            async with c.stream("POST", f"{m['base_url'].rstrip('/')}/chat/completions", headers=headers,
                                json=body) as r:
                if r.status_code >= 400:
                    detail = (await r.aread()).decode(errors="replace")[:300]
                    raise ServiceError(f"{m['name']}: HTTP {r.status_code}: {detail}", f"api_{r.status_code}",
                                       retryable=r.status_code == 429 or r.status_code >= 500)
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    chunk = json.loads(data)
                    model = chunk.get("model") or model
                    for ch in chunk.get("choices") or []:
                        if piece := (ch.get("delta") or {}).get("content"):
                            text.append(piece)
                        finish = ch.get("finish_reason") or finish
                    if u := chunk.get("usage"):
                        usage = Usage(input_tokens=u.get("prompt_tokens") or 0,
                                      output_tokens=u.get("completion_tokens") or 0)
                        cached = min(usage.input_tokens, (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    except httpx.HTTPError as e:
        raise ServiceError(f"cannot reach {m['name']} at {m['base_url']}: {e}", "unreachable", retryable=True) from e
    return "".join(text), model, finish, usage, cached


@svc.handler
async def run(inputs: Inputs, config: Config, ctx: Context) -> Outputs:
    t0 = time.perf_counter()
    validator = check_schema(config.output_schema)
    m = ctx.model(config.chat_model, "chat")
    markdown, name = await to_markdown(inputs, config, ctx)
    if len(markdown) > config.max_chars:
        ctx.log(f"{name}: {len(markdown)} characters, cut to {config.max_chars}", "warning")
    doc = markdown[:config.max_chars]

    system = config.instructions + (f"\n\n{inputs.hints}" if inputs.hints else "")
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": f"<document name=\"{name}\">\n{doc}\n</document>\n\n"
                                            "Answer with the JSON object only."}]
    wire = wire_schema(config.output_schema)
    total = Usage()
    problem = ""
    for attempt in range(1, config.retries + 2):
        ctx.progress(0.4 + 0.5 * (attempt - 1) / (config.retries + 1), f"reading with {m['name']} (attempt {attempt})")
        text, model, finish, usage, cached = await chat(m, messages, wire, config)
        ctx.usage(model, usage.input_tokens - cached, usage.output_tokens, cache_read_tokens=cached, declared=m["name"])
        total = Usage(input_tokens=total.input_tokens + usage.input_tokens,
                      output_tokens=total.output_tokens + usage.output_tokens)
        if finish == "length":
            problem = f"the answer was cut at max_tokens ({config.max_tokens})"
            ctx.log(problem, "warning")
            continue
        try:
            data = json.loads(text)
        except ValueError:
            problem = f"the answer is not JSON: {text[:200]}"
        else:
            errors = schema_errors(validator, data)
            if not errors:
                ctx.log(f"{model}: {total.input_tokens} tokens in, {total.output_tokens} out, {attempt} attempt(s)")
                return Outputs(data=data, markdown=markdown, model=model, attempts=attempt, usage=total,
                               seconds=round(time.perf_counter() - t0, 2))
            problem = "the answer does not match the schema: " + "; ".join(errors)
        ctx.log(f"attempt {attempt}: {problem}", "warning")
        messages = messages[:2] + [{"role": "assistant", "content": text},
                                   {"role": "user", "content": f"{problem}. Answer again with corrected JSON only."}]
    raise ServiceError(f"no answer matching the schema after {config.retries + 1} attempt(s): {problem}",
                       "invalid_output", retryable=True)


app = svc.app
