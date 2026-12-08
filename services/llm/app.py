"""LLM node: one Claude call, streamed, with optional structured output.

Map `prompt` (usually from a template) and optionally `system` and `files`. With the
`output_schema` config (a JSON Schema), the model answers with JSON matching it, returned as
`data`: the workflow editor types `nodes.<id>.outputs.data` from that schema.

The API key comes from the `api_key` secret (set on an instance) or ANTHROPIC_API_KEY.
"""

import base64
import copy
import json
import os
from typing import Any, Literal

import anthropic
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient
from jsonschema import Draft202012Validator
from pydantic import BaseModel, Field, SecretStr

from flowforge_sdk import Artifact, Context, Service, ServiceError

#: Test hook: an httpx2 transport standing in for the Claude API.
TRANSPORT = None

DEFAULT_MODEL = "claude-opus-5-5"
# Models that accept server-side refusal fallbacks (fallbacks: "default").
FALLBACK_MODELS = ("claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5")
FALLBACK_BETA = "server-side-fallback-2026-07-01"
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
TEXT_TYPES = ("text/", "application/json", "application/xml", "application/yaml", "application/x-yaml")
# JSON Schema keywords structured outputs do not take: dropped from what is sent, checked here instead.
UNSUPPORTED = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength",
               "maxLength", "pattern", "minItems", "maxItems", "uniqueItems", "minProperties", "maxProperties",
               "patternProperties", "dependentRequired", "dependentSchemas", "if", "then", "else", "not",
               "contains", "minContains", "maxContains", "unevaluatedProperties", "unevaluatedItems",
               "propertyNames", "examples", "default", "$schema", "$id", "title"}
FORMATS = {"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"}


class Inputs(BaseModel):
    prompt: str = Field(min_length=1, description="The request to the model (often filled from a template)")
    system: str | None = Field(None, description="System prompt: role, rules and style for the model")
    files: list[Artifact] = Field(default_factory=list,
                                  description="Files the model reads: images (PNG, JPEG, GIF, WebP), PDFs, text")


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


class Outputs(BaseModel):
    text: str = Field(description="The answer as text (the JSON itself with an output schema)")
    data: Any = Field(None, description="The structured answer, typed by the output_schema config (null without one)",
                      json_schema_extra={"x-schema-from-config": "output_schema"})
    model: str = Field(description="The model that answered (a fallback model if the first one declined)")
    stop_reason: str
    usage: Usage


class Emitted(BaseModel):
    text: str = Field(description="A piece of the answer, as it is written")


class Config(BaseModel):
    model: str = Field(DEFAULT_MODEL, description="Claude model id, e.g. claude-opus-5-5, claude-sonnet-5-5, claude-haiku-5-5")
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = Field(
        "medium", description="How hard the model thinks: low for simple tasks, high or more for hard reasoning. "
                              "Empty for models without effort (Haiku 4.5)")
    max_tokens: int = Field(64000, ge=1, le=128000, description="Longest answer, in tokens")
    output_schema: dict | None = Field(
        None, description="JSON Schema of the answer: the model replies with JSON matching it, returned as `data`")
    fallback: bool = Field(True, description="If the model declines for safety reasons, let the API answer with a "
                                             "fallback model (Opus 5.5, Sonnet 5.5, Fable models)")
    api_key: SecretStr | None = Field(None, description="Anthropic API key. Default: ANTHROPIC_API_KEY of the service")


svc = Service(
    name="llm",
    version="1.0.0",
    mode="stream",
    title="LLM (Claude)",
    description="Calls a Claude model with a prompt (and files), streaming the answer. "
                "Set an output schema for a typed JSON answer.",
    inputs=Inputs,
    outputs=Outputs,
    config=Config,
    emits=Emitted,
    tags=["llm", "genai", "anthropic"],
    token=os.getenv("SERVICE_TOKEN") or None,
)


def api_schema(schema: dict) -> dict:
    """The schema as structured outputs take it: unsupported keywords dropped, objects closed."""
    def walk(s: Any) -> Any:
        if isinstance(s, list):
            return [walk(x) for x in s]
        if not isinstance(s, dict):
            return s
        out = {}
        for k, v in s.items():
            if k in UNSUPPORTED or k.startswith("x-"):
                continue
            if k == "format" and v not in FORMATS:
                continue
            if k in ("properties", "$defs", "definitions") and isinstance(v, dict):
                out[k] = {name: walk(x) for name, x in v.items()}
            elif k in ("items", "anyOf", "allOf", "oneOf", "prefixItems"):
                out["anyOf" if k == "oneOf" else k] = walk(v)
            elif k == "additionalProperties":
                continue
            else:
                out[k] = copy.deepcopy(v)
        if out.get("type") == "object" or "properties" in out:
            out["additionalProperties"] = False
        return out

    return walk(schema)


async def _content(inputs: Inputs, ctx: Context) -> list[dict]:
    blocks: list[dict] = []
    for f in inputs.files:
        ctype = (f.content_type or "application/octet-stream").split(";")[0].lower()
        data = await ctx.aread_artifact(f)
        name = f.filename or f.ref.rsplit("/", 1)[-1]
        if ctype in IMAGE_TYPES:
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": ctype,
                                                       "data": base64.standard_b64encode(data).decode()}})
        elif ctype == "application/pdf":
            blocks.append({"type": "document", "title": name, "source": {
                "type": "base64", "media_type": "application/pdf", "data": base64.standard_b64encode(data).decode()}})
        elif ctype.startswith(TEXT_TYPES):
            blocks.append({"type": "text", "text": f"<file name=\"{name}\">\n{data.decode('utf-8', 'replace')}\n</file>"})
        else:
            raise ServiceError(f"{name}: {ctype} files are not supported (images, PDF and text are)", "unsupported_file")
    blocks.append({"type": "text", "text": inputs.prompt})
    return blocks


def _client(config: Config) -> AsyncAnthropic:
    key = config.api_key.get_secret_value() if config.api_key else None
    http = DefaultAsyncHttpxClient(transport=TRANSPORT) if TRANSPORT is not None else None
    return AsyncAnthropic(api_key=key, http_client=http) if key else AsyncAnthropic(http_client=http)


@svc.handler
async def run(inputs: Inputs, config: Config, ctx: Context) -> Outputs:
    schema = config.output_schema or None
    if schema is not None:
        try:
            Draft202012Validator.check_schema(schema)
        except Exception as e:  # noqa: BLE001
            raise ServiceError(f"output_schema is not a valid JSON Schema: {e}", "invalid_config") from e
        if schema.get("type") not in (None, "object"):
            raise ServiceError("output_schema must describe an object (wrap lists in a property)", "invalid_config")

    output_config: dict = {}
    if config.effort:
        output_config["effort"] = config.effort
    if schema is not None:
        output_config["format"] = {"type": "json_schema", "schema": api_schema(schema)}
    kwargs: dict = {"model": config.model, "max_tokens": config.max_tokens,
                    "messages": [{"role": "user", "content": await _content(inputs, ctx)}]}
    if inputs.system:
        kwargs["system"] = inputs.system
    if output_config:
        kwargs["output_config"] = output_config
    if config.fallback and config.model in FALLBACK_MODELS:
        kwargs.update(betas=[FALLBACK_BETA], fallbacks="default")

    client = _client(config)
    ctx.log(f"calling {config.model}" + (f" (effort {config.effort})" if config.effort else ""))
    try:
        async with client.beta.messages.stream(**kwargs) as stream:
            async for piece in stream.text_stream:
                ctx.emit({"text": piece})
            final = await stream.get_final_message()
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
        raise ServiceError(f"the API key was refused: {e.message}", "auth_failed") from e
    except anthropic.NotFoundError as e:
        raise ServiceError(f"unknown model or endpoint: {e.message}", "not_found") from e
    except anthropic.BadRequestError as e:
        raise ServiceError(f"request refused by the API: {e.message}", "bad_request") from e
    except anthropic.RateLimitError as e:
        raise ServiceError("rate limited by the API", "rate_limited", retryable=True) from e
    except anthropic.APIStatusError as e:
        raise ServiceError(f"API error {e.status_code}: {e.message}", f"api_{e.status_code}",
                           retryable=e.status_code >= 500) from e
    except anthropic.APIConnectionError as e:
        raise ServiceError(f"cannot reach the API: {e}", "unreachable", retryable=True) from e
    except TypeError as e:
        if "authentication" not in str(e):
            raise
        raise ServiceError("no API key: set the api_key secret on the instance, or ANTHROPIC_API_KEY on the "
                           "llm service", "no_api_key") from e
    finally:
        await client.close()

    u = final.usage
    usage = Usage(input_tokens=u.input_tokens or 0, output_tokens=u.output_tokens or 0,
                  cache_read_input_tokens=getattr(u, "cache_read_input_tokens", None) or 0,
                  cache_creation_input_tokens=getattr(u, "cache_creation_input_tokens", None) or 0)
    ctx.log(f"{final.model}: {usage.input_tokens} tokens in, {usage.output_tokens} out, stop: {final.stop_reason}")
    if final.model != config.model:
        ctx.log(f"{config.model} declined; {final.model} answered", "warning")

    if final.stop_reason == "refusal":
        details = getattr(final, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        raise ServiceError("the model declined to answer" + (f" ({category})" if category else ""), "refusal")
    text = "".join(b.text for b in final.content if b.type == "text")
    data = None
    if schema is not None:
        if final.stop_reason == "max_tokens":
            raise ServiceError("the answer was cut at max_tokens before the JSON was complete: raise max_tokens",
                               "max_tokens")
        try:
            data = json.loads(text)
        except ValueError as e:
            raise ServiceError(f"the answer is not JSON: {text[:200]}", "invalid_output", retryable=True) from e
        errors = sorted(Draft202012Validator(schema).iter_errors(data), key=lambda e: list(e.path))
        if errors:
            where = "/".join(map(str, errors[0].absolute_path)) or "(root)"
            raise ServiceError(f"the answer does not match output_schema at {where}: {errors[0].message}",
                               "invalid_output", retryable=True)
    elif final.stop_reason == "max_tokens":
        ctx.log("the answer was cut at max_tokens", "warning")
    return Outputs(text=text, data=data, model=final.model, stop_reason=final.stop_reason or "", usage=usage)


app = svc.app
