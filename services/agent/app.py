"""Agent node: a model that calls tools in a loop until it has an answer.

The tools are services registered on the platform, listed in the `tools` config (names, e.g.
`odoo.search_records`, `text-stats`): REST and MCP services included. The platform hands them to
this service with a token for this call; each tool call goes back through the platform, which
checks the inputs, signs file URLs and invokes the service. Their token usage counts here too.

Claude by default (adaptive thinking); or a chat model declared on the platform (`chat_model`) that
does OpenAI-style tool calling. With `output_schema`, the agent ends by calling a `final_answer`
tool whose input must match it: the answer comes out as `data`, typed in the editor.
"""

import asyncio
import copy
import json
import os
import uuid
from typing import Any, Literal

import anthropic
import httpx
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient
from jsonschema import Draft202012Validator
from pydantic import BaseModel, Field, SecretStr

from flowforge_sdk import HISTORY_HELP, Context, Service, ServiceError, Turn, history_messages, model_field

#: Test hooks: the Claude API (httpx2), a declared model's server and the platform's tool endpoint (httpx).
TRANSPORT = None
OPENAI_TRANSPORT = None
TOOLS_TRANSPORT = None

DEFAULT_MODEL = "claude-opus-5-5"
FINAL = "final_answer"
MAX_RESULT_CHARS = 40_000  # a tool result longer than this is cut before the model reads it
PARALLEL_TOOLS = 4
APPROVAL_POLL_FACTOR = 1.0  # (tests: shorter waits between asks while a call waits for approval)


class Inputs(BaseModel):
    prompt: str = Field(min_length=1, description="The task (often filled from a template)")
    system: str | None = Field(None, description="System prompt: role, rules, what the tools are for")
    history: list[Turn] = Field(default_factory=list, description=HISTORY_HELP)
    tool_arguments: dict[str, dict[str, Any]] = Field(
        default_factory=dict, json_schema_extra={"x-tool-arguments": True},
        description="Arguments the platform sets on every call of a tool, hidden from the model: {service name: "
                    "{argument: value}}, e.g. {\"hr.my_time_off\": {\"employee_email\": params.chat.user.email}} "
                    "to scope a tool to the person asking")


class Step(BaseModel):
    turn: int
    tool: str
    input: dict[str, Any]
    ok: bool
    output: Any = Field(None, description="The tool's outputs (when ok)")
    error: str | None = None


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0


class Outputs(BaseModel):
    text: str = Field(description="The agent's last words (the JSON answer with an output schema)")
    data: Any = Field(None, description="The structured answer, typed by the output_schema config (null without one)",
                      json_schema_extra={"x-schema-from-config": "output_schema"})
    steps: list[Step] = Field(description="Every tool call, in order")
    turns: int = Field(description="Model calls made")
    stop_reason: Literal["end_turn", "final_answer"]
    model: str
    usage: Usage = Field(description="Tokens of the agent's own model calls (tools' calls are in the node's usage)")


class ToolApproval(BaseModel):
    tools: list[str] = Field(default_factory=list, json_schema_extra={"x-services": True},
                             description="Tools whose every call waits for a person's approval (who may edit the "
                                         "arguments, or refuse: the agent is told why). For tools that change things")
    approvers: list[str] = Field(default_factory=list,
                                 description="E-mails of the editors or admins who may decide. Empty: any editor or admin")
    expires_after_h: float = Field(24, ge=0, title="Expires after (hours)",
                                   description="Then the call is refused. 0: a week at most")


class Config(BaseModel):
    tools: list[str] = Field(default_factory=list, json_schema_extra={"x-services": True},
                             description="Services the agent may call, by name (name@version for one version)")
    chat_model: str | None = model_field("chat", description="A chat model declared on the platform that does tool "
                                                             "calling. Empty: Claude, with the settings below")
    model: str = Field(DEFAULT_MODEL, description="Claude model id, e.g. claude-opus-5-5, claude-sonnet-5-5, claude-haiku-5-5")
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = Field(
        "medium", description="How hard Claude thinks at each turn. Empty for models without effort (Haiku 4.5)")
    max_turns: int = Field(12, ge=1, le=50, description="Most model calls before giving up")
    max_tokens: int = Field(16000, ge=256, le=64000, description="Longest model answer per turn, in tokens")
    output_schema: dict | None = Field(
        None, description="JSON Schema of the answer: the agent ends with a final_answer matching it, returned as `data`")
    tool_config: dict[str, dict[str, Any]] = Field(
        default_factory=dict, json_schema_extra={"x-tool-config": True}, title="Tool config",
        description="Config of the tools, by service name, e.g. {\"rag-search\": {\"collection\": \"hr\", "
                    "\"embedding_model\": \"embedgemma2\"}} (not for secrets)")
    tool_approval: ToolApproval = Field(default_factory=ToolApproval, json_schema_extra={"x-tool-approval": True}, title="Tool approval",
                                        description="Tool calls that need a person's approval first")
    api_key: SecretStr | None = Field(None, description="Anthropic API key. Default: ANTHROPIC_API_KEY of the service")


svc = Service(
    name="agent",
    version="1.0.0",
    mode="async",
    title="Agent",
    description="A model that calls tools in a loop until it is done: any registered service (REST and MCP ones "
                "included) can be a tool. Claude, or a declared chat model with tool calling.",
    inputs=Inputs,
    outputs=Outputs,
    config=Config,
    tags=["agent", "llm", "genai", "tools", "anthropic"],
    token=os.getenv("SERVICE_TOKEN") or None,
)


# ---------------------------------------------------------------------------- tools
def _clean_schema(schema: dict) -> dict:
    """A service's input schema as a tool's: platform keywords (x-…) dropped."""
    def walk(s: Any) -> Any:
        if isinstance(s, dict):
            return {k: walk(v) for k, v in s.items() if not k.startswith("x-")}
        if isinstance(s, list):
            return [walk(v) for v in s]
        return s
    out = walk(copy.deepcopy(schema)) or {}
    out.setdefault("type", "object")
    return out


class Toolbox:
    def __init__(self, ctx: Context, schema: dict | None):
        info = ctx.tools
        self.ctx, self.url, self.token = ctx, info.get("url"), info.get("token")
        self.tools = {t["name"]: t for t in info.get("list") or []}
        self.schema = schema
        self.validator = Draft202012Validator(schema) if schema else None
        self.steps: list[Step] = []
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(960, connect=10), transport=TOOLS_TRANSPORT)
        self.limit = asyncio.Semaphore(PARALLEL_TOOLS)
        if FINAL in self.tools:
            raise ServiceError(f"a tool is named {FINAL}: that name is reserved", "invalid_config")

    def specs(self) -> list[dict]:
        out = [{"name": n, "description": t["description"] or n, "input_schema": _clean_schema(t["input_schema"])}
               for n, t in self.tools.items()]
        if self.schema is not None:
            out.append({"name": FINAL, "description": "Give the final answer, matching the required schema. Call it "
                        "once, when the task is done.", "input_schema": _clean_schema(self.schema)})
        return out

    def check_final(self, data: Any) -> str | None:
        errors = sorted(self.validator.iter_errors(data), key=lambda e: list(e.path)) if self.validator else []
        if not errors:
            return None
        where = "/".join(map(str, errors[0].absolute_path)) or "(root)"
        return f"the answer does not match the schema at {where}: {errors[0].message}"

    async def call(self, turn: int, name: str, args: Any, call_id: str | None, note: str = "") -> tuple[str, bool]:
        """Run one tool call: (what the model reads, failed). A call that needs approval waits for it."""
        if not isinstance(args, dict):
            return self._record(turn, name, {}, error="the tool input must be a JSON object")
        if name not in self.tools:
            return self._record(turn, name, args, error=f"no tool named {name}")
        call_id = call_id or f"call-{uuid.uuid4().hex}"
        self.ctx.log(f"turn {turn}: {name}({_short(args)})")
        payload = {"tool": name, "inputs": args, "call_id": call_id, "note": note[:8000] or None}
        said = False
        while True:
            async with self.limit:
                try:
                    r = await self.http.post(self.url, json=payload, headers={"Authorization": f"Bearer {self.token}"})
                except httpx.HTTPError as e:
                    raise ServiceError(f"cannot reach the platform to call {name}: {e}", "unreachable",
                                       retryable=True) from e
            if r.status_code in (401, 403):
                raise ServiceError(f"the platform refused the tool call: {r.text[:200]}", "tools_refused")
            if r.status_code >= 400:
                return self._record(turn, name, args, error=f"HTTP {r.status_code}: {r.text[:300]}")
            body = r.json()
            if body.get("status") != "waiting":
                break
            if not said:
                self.ctx.log(f"turn {turn}: {name} waits for a person's approval")
                said = True
            await asyncio.sleep(float(body.get("retry_after_s") or 3) * APPROVAL_POLL_FACTOR)
        for u in body.get("usage") or []:  # model calls the tool made count for this node
            self.ctx.usage(u.get("model") or "unknown", u.get("input_tokens") or 0, u.get("output_tokens") or 0,
                           cache_read_tokens=u.get("cache_read_tokens") or 0,
                           cache_write_tokens=u.get("cache_write_tokens") or 0, declared=u.get("declared"),
                           cost_usd=u.get("cost_usd"))
        if body.get("error"):
            err = body["error"]
            return self._record(turn, name, args, error=f"{err.get('message') or err} ({err.get('code', 'error')})")
        if body.get("note"):  # the approver changed the arguments, or commented
            out = {"result": body.get("outputs"), "note": body["note"]}
            return self._record(turn, name, args, output=out)
        return self._record(turn, name, args, output=body.get("outputs"))

    def _record(self, turn: int, name: str, args: dict, output: Any = None, error: str | None = None) -> tuple[str, bool]:
        self.steps.append(Step(turn=turn, tool=name, input=args, ok=error is None, output=output, error=error))
        if error:
            self.ctx.log(f"turn {turn}: {name} failed: {error}", "warning")
            return f"Error: {error}", True
        text = json.dumps(output, ensure_ascii=False, default=str)
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + f"… [cut: {len(text)} characters in all]"
        return text, False

    async def close(self) -> None:
        await self.http.aclose()


def _short(args: dict) -> str:
    s = json.dumps(args, ensure_ascii=False, default=str)
    return s if len(s) <= 160 else s[:157] + "…"


# --------------------------------------------------------------------------- claude
def _client(config: Config) -> AsyncAnthropic:
    key = config.api_key.get_secret_value() if config.api_key else None
    http = DefaultAsyncHttpxClient(transport=TRANSPORT) if TRANSPORT is not None else None
    return AsyncAnthropic(api_key=key, http_client=http) if key else AsyncAnthropic(http_client=http)


async def _claude_turn(client: AsyncAnthropic, kwargs: dict, messages: list):
    try:
        return await client.messages.create(messages=messages, **kwargs)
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
                           "agent service", "no_api_key") from e


async def _run_claude(inputs: Inputs, config: Config, box: Toolbox, ctx: Context) -> Outputs:
    kwargs: dict = {"model": config.model, "max_tokens": config.max_tokens, "tools": box.specs(),
                    "thinking": {"type": "adaptive"}}
    if inputs.system:
        kwargs["system"] = inputs.system
    if config.effort:
        kwargs["output_config"] = {"effort": config.effort}
    if not kwargs["tools"]:
        del kwargs["tools"]
    messages: list = history_messages(inputs.history) + [{"role": "user", "content": inputs.prompt}]
    client = _client(config)
    total = Usage()
    nudged = False
    try:
        for turn in range(1, config.max_turns + 1):
            ctx.progress(min(0.95, turn / config.max_turns), f"turn {turn}")
            resp = await _claude_turn(client, kwargs, messages)
            u = resp.usage
            cr, cw = getattr(u, "cache_read_input_tokens", None) or 0, getattr(u, "cache_creation_input_tokens", None) or 0
            ctx.usage(resp.model, u.input_tokens or 0, u.output_tokens or 0, cache_read_tokens=cr, cache_write_tokens=cw)
            total = Usage(input_tokens=total.input_tokens + (u.input_tokens or 0) + cr + cw,
                          output_tokens=total.output_tokens + (u.output_tokens or 0))
            messages.append({"role": "assistant", "content": resp.content})  # thinking and tool_use blocks included
            uses = [b for b in resp.content if b.type == "tool_use"]
            text = "".join(b.text for b in resp.content if b.type == "text")
            if resp.stop_reason == "refusal":
                raise ServiceError("the model declined to go on", "refusal")
            if resp.stop_reason == "max_tokens":
                raise ServiceError(f"a turn was cut at max_tokens ({config.max_tokens}): raise max_tokens", "max_tokens")
            if resp.stop_reason == "pause_turn":
                continue
            final = next((b for b in uses if b.name == FINAL), None)
            if final is not None:
                problem = box.check_final(final.input)
                if problem is None:
                    ctx.log(f"turn {turn}: final answer")
                    return Outputs(text=json.dumps(final.input, ensure_ascii=False), data=final.input, steps=box.steps,
                                   turns=turn, stop_reason="final_answer", model=resp.model, usage=total)
            if not uses:
                if box.schema is None:
                    return Outputs(text=text, steps=box.steps, turns=turn, stop_reason="end_turn", model=resp.model,
                                   usage=total)
                if nudged:
                    raise ServiceError("the agent ended without calling final_answer", "no_final_answer", retryable=True)
                nudged = True
                messages.append({"role": "user", "content": f"Now call {FINAL} with the answer."})
                continue
            results = await asyncio.gather(*[
                _claude_result(box, turn, b, text) if b.name != FINAL else _final_error(box, b) for b in uses])
            messages.append({"role": "user", "content": list(results)})
    finally:
        await client.close()
    raise ServiceError(f"no answer after {config.max_turns} turns: raise max_turns or simplify the task", "max_turns")


async def _claude_result(box: Toolbox, turn: int, block, note: str = "") -> dict:
    text, failed = await box.call(turn, block.name, block.input, block.id, note)
    return {"type": "tool_result", "tool_use_id": block.id, "content": text, "is_error": failed}


async def _final_error(box: Toolbox, block) -> dict:
    return {"type": "tool_result", "tool_use_id": block.id, "is_error": True,
            "content": f"{box.check_final(block.input)}. Fix it and call {FINAL} again."}


# --------------------------------------------------------------- declared models
async def _run_openai(m: dict, inputs: Inputs, config: Config, box: Toolbox, ctx: Context) -> Outputs:
    tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                               "parameters": t["input_schema"]}} for t in box.specs()]
    messages: list[dict] = ([{"role": "system", "content": inputs.system}] if inputs.system else []) + \
                           history_messages(inputs.history) + [{"role": "user", "content": inputs.prompt}]
    headers = {"Authorization": f"Bearer {m['api_key']}"} if m.get("api_key") else {}
    url = f"{m['base_url'].rstrip('/')}/chat/completions"
    total, nudged = Usage(), False
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10), transport=OPENAI_TRANSPORT) as c:
        for turn in range(1, config.max_turns + 1):
            ctx.progress(min(0.95, turn / config.max_turns), f"turn {turn}")
            body: dict = {"model": m["model"], "messages": messages, "max_tokens": config.max_tokens}
            if tools:
                body |= {"tools": tools, "tool_choice": "auto"}
            try:
                r = await c.post(url, headers=headers, json=body)
            except httpx.HTTPError as e:
                raise ServiceError(f"cannot reach {m['name']}: {e}", "unreachable", retryable=True) from e
            if r.status_code >= 400:
                raise ServiceError(f"{m['name']}: HTTP {r.status_code}: {r.text[:300]}", f"api_{r.status_code}",
                                   retryable=r.status_code == 429 or r.status_code >= 500)
            answer = r.json()
            u = answer.get("usage") or {}
            cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
            ctx.usage(answer.get("model") or m["model"], max(0, (u.get("prompt_tokens") or 0) - cached),
                      u.get("completion_tokens") or 0, cache_read_tokens=cached, declared=m["name"])
            total = Usage(input_tokens=total.input_tokens + (u.get("prompt_tokens") or 0),
                          output_tokens=total.output_tokens + (u.get("completion_tokens") or 0))
            choice = (answer.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            calls = msg.get("tool_calls") or []
            messages.append({"role": "assistant", "content": msg.get("content") or "", **({"tool_calls": calls} if calls else {})})
            if choice.get("finish_reason") == "length":
                raise ServiceError(f"a turn was cut at max_tokens ({config.max_tokens}): raise max_tokens", "max_tokens")
            parsed = []
            for call in calls:
                fn = call.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = None
                parsed.append((call.get("id"), fn.get("name"), args))
            final = next((p for p in parsed if p[1] == FINAL and isinstance(p[2], dict)), None)
            if final is not None and box.check_final(final[2]) is None:
                return Outputs(text=json.dumps(final[2], ensure_ascii=False), data=final[2], steps=box.steps, turns=turn,
                               stop_reason="final_answer", model=answer.get("model") or m["model"], usage=total)
            if not calls:
                if box.schema is None:
                    return Outputs(text=msg.get("content") or "", steps=box.steps, turns=turn, stop_reason="end_turn",
                                   model=answer.get("model") or m["model"], usage=total)
                if nudged:
                    raise ServiceError("the agent ended without calling final_answer", "no_final_answer", retryable=True)
                nudged = True
                messages.append({"role": "user", "content": f"Now call {FINAL} with the answer."})
                continue

            async def one(cid, name, args):
                if name == FINAL:
                    problem = "the input is not JSON" if args is None else box.check_final(args)
                    return {"role": "tool", "tool_call_id": cid, "content": f"Error: {problem}. Fix it and call {FINAL} again."}
                if args is None:
                    text, _ = box._record(turn, name or "?", {}, error="the arguments are not valid JSON")
                else:
                    text, _ = await box.call(turn, name, args, cid, msg.get("content") or "")
                return {"role": "tool", "tool_call_id": cid, "content": text}
            messages += await asyncio.gather(*[one(*p) for p in parsed])
    raise ServiceError(f"no answer after {config.max_turns} turns: raise max_turns or simplify the task", "max_turns")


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
    box = Toolbox(ctx, schema)
    if config.tools and not box.url:
        raise ServiceError("no tools were handed over: this platform does not support agent tools", "no_tools")
    ctx.log(f"tools: {', '.join(box.tools) or 'none'}")
    try:
        if config.chat_model:
            return await _run_openai(ctx.model(config.chat_model, "chat"), inputs, config, box, ctx)
        return await _run_claude(inputs, config, box, ctx)
    finally:
        await box.close()


app = svc.app
