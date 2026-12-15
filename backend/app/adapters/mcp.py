"""Adapter for MCP servers: one service per tool, called over the streamable HTTP transport.

A tool's `inputSchema` becomes the service inputs. When the tool declares an `outputSchema`, the
service outputs are its `structuredContent`, typed by that schema (the workflow editor can map
from each field). Otherwise the outputs are the text the tool returned, its content blocks, and
`data`: that text parsed as JSON when it is JSON.

A tool that reports an error (`isError`) fails the node with the tool's message. Each call opens
a short session (initialize, tools/call, close): MCP servers keep no state Flowforge relies on.
"""
from __future__ import annotations

import json
import re
from typing import Any

import httpx
from pydantic import BaseModel, Field, HttpUrl

from ..config import get_settings
from .base import Adapter, AdapterError, InvokeResult, register
from .http import make_client

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "flowforge", "version": "1.0.0"}
SEMVER = re.compile(r"^\d+\.\d+\.\d+([-+][0-9A-Za-z.-]+)?$")
#: Outputs of a tool without an outputSchema.
TEXT_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string", "description": "The text the tool returned"},
        "data": {"description": "That text parsed as JSON (null when it is not JSON)"},
        "content": {"type": "array", "items": {"type": "object"}, "description": "The content blocks, as returned"},
    },
    "required": ["text", "content"],
}


class McpConfig(BaseModel):
    url: HttpUrl = Field(description="The MCP server endpoint (streamable HTTP), e.g. http://odoo-mcp:8000/mcp")
    tool: str = Field(min_length=1, description="Name of the tool this service calls")
    prefix: str = Field("", description="Prefix of the service name (`<prefix>.<tool>`), usually the server's name")
    structured: bool = Field(False, description="The tool declares an output schema: outputs are its structured content")
    headers: dict[str, str] = Field(default_factory=dict, description="Fixed headers sent to the server")
    timeout_s: float | None = Field(None, gt=0, description="Longest call (default: the platform's service timeout)")


class McpError(Exception):
    def __init__(self, message: str, code: str = "mcp_error", retryable: bool = False):
        super().__init__(message)
        self.message, self.code, self.retryable = message, code, retryable

    def to_adapter(self) -> AdapterError:
        return AdapterError(self.message, code=self.code, retryable=self.retryable)


class McpSession:
    """A minimal MCP client over streamable HTTP: JSON-RPC requests, JSON or SSE answers."""

    def __init__(self, url: str, headers: dict[str, str] | None = None, token: str | None = None,
                 timeout: float = 30.0):
        self.url = url
        self.headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                        **(headers or {})}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.timeout = timeout
        self.session_id: str | None = None
        self.server_info: dict = {}
        self.instructions: str | None = None
        self._next_id = 0
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> McpSession:
        self._client = make_client("", timeout=self.timeout)
        try:
            result = await self.request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                                       "clientInfo": CLIENT_INFO})
            self.server_info = result.get("serverInfo") or {}
            self.instructions = result.get("instructions")
            version = result.get("protocolVersion")
            if version:
                self.headers["MCP-Protocol-Version"] = version
            await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            await self._client.aclose()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        assert self._client is not None
        try:
            if self.session_id:
                await self._client.delete(self.url, headers=self._headers(), timeout=5)
        except httpx.HTTPError:
            pass  # closing is a courtesy; the server expires idle sessions
        finally:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        return {**self.headers, **({"Mcp-Session-Id": self.session_id} if self.session_id else {})}

    async def _post(self, message: dict) -> httpx.Response:
        assert self._client is not None
        try:
            r = await self._client.post(self.url, headers=self._headers(), json=message, follow_redirects=True)
        except httpx.TimeoutException as e:
            raise McpError(f"timeout calling the MCP server at {self.url}", "timeout", retryable=True) from e
        except httpx.HTTPError as e:
            raise McpError(f"cannot reach the MCP server at {self.url}: {e}", "unreachable", retryable=True) from e
        if r.status_code in (401, 403):
            raise McpError(f"the MCP server refused the credentials (HTTP {r.status_code})", "auth_failed")
        if r.status_code == 404 and self.session_id:
            raise McpError("the MCP server dropped the session", "session_expired", retryable=True)
        if r.status_code >= 400:
            raise McpError(f"MCP server: HTTP {r.status_code}: {r.text[:300]}", f"http_{r.status_code}",
                           retryable=r.status_code >= 500 or r.status_code == 429)
        if sid := r.headers.get("mcp-session-id"):
            self.session_id = sid
        return r

    async def request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        rid = self._next_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            message["params"] = params
        r = await self._post(message)
        ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype == "text/event-stream":
            answers = list(_sse_messages(r.text))
        else:
            try:
                body = r.json()
            except ValueError as e:
                raise McpError(f"MCP server: expected JSON, got {ctype or 'no content type'}", "bad_response") from e
            answers = body if isinstance(body, list) else [body]
        for a in answers:
            if isinstance(a, dict) and a.get("id") == rid and ("result" in a or "error" in a):
                if "error" in a:
                    err = a["error"] or {}
                    raise McpError(f"MCP {method}: {err.get('message') or err}", f"rpc_{err.get('code', 'error')}")
                return a["result"] or {}
        raise McpError(f"MCP server sent no answer to {method}", "bad_response", retryable=True)

    async def list_tools(self) -> list[dict]:
        tools: list[dict] = []
        cursor = None
        for _ in range(100):  # pages
            result = await self.request("tools/list", {"cursor": cursor} if cursor else None)
            tools += result.get("tools") or []
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    async def call_tool(self, name: str, arguments: dict) -> dict:
        return await self.request("tools/call", {"name": name, "arguments": arguments})


def _sse_messages(text: str):
    """The JSON payloads of the `message` events of an SSE body."""
    data: list[str] = []
    event = "message"
    for line in text.splitlines() + [""]:
        if not line:
            if data and event == "message":
                try:
                    yield json.loads("\n".join(data))
                except ValueError:
                    pass
            data, event = [], "message"
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif line.startswith("event:"):
            event = line[6:].strip()


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9_.-]+", "-", text.lower()).strip("-_.")
    return s or "mcp"


def _object_schema(schema: Any) -> dict:
    if not isinstance(schema, dict) or schema.get("type") not in (None, "object"):
        return {"type": "object", "properties": {}}
    return {**schema, "type": "object"}


def tool_manifest(tool: dict, server_info: dict, prefix: str) -> dict:
    """The Flowforge manifest of one MCP tool."""
    name = tool["name"]
    version = str(server_info.get("version") or "")
    annotations = tool.get("annotations") or {}
    title = tool.get("title") or annotations.get("title") or name
    out = tool.get("outputSchema")
    description = (tool.get("description") or "").strip()
    return {
        "contract_version": "1",
        "name": slug(f"{prefix}.{name}" if prefix else name),
        "version": version if SEMVER.match(version) else "1.0.0",
        "title": title,
        "description": description[:2000],
        "mode": "sync",
        "input_schema": _object_schema(tool.get("inputSchema")),
        "output_schema": _object_schema(out) if out else TEXT_OUTPUT_SCHEMA,
        "config_schema": {"type": "object", "properties": {}},
        "tags": ["mcp", *([slug(prefix)] if prefix else []),
                 *(["read-only"] if annotations.get("readOnlyHint") else [])],
    }


def tool_outputs(result: dict, structured: bool) -> dict:
    """A tools/call result as service outputs (raises when the tool reported an error)."""
    content = result.get("content") or []
    text = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if result.get("isError"):
        raise McpError(text.strip()[:2000] or "the tool reported an error", "tool_error")
    if structured:
        sc = result.get("structuredContent")
        if isinstance(sc, dict):
            return sc
        if sc is not None:
            return {"result": sc}
        try:  # servers that declare an outputSchema but only send the JSON as text
            value = json.loads(text)
        except ValueError as e:
            raise McpError("the tool declared an output schema but returned no structured content",
                           "bad_response") from e
        return value if isinstance(value, dict) else {"result": value}
    try:
        data = json.loads(text) if text.strip() else None
    except ValueError:
        data = None
    return {"text": text, "data": data, "content": content}


@register
class McpAdapter(Adapter):
    kind = "mcp"
    config_model = McpConfig

    def _session(self) -> McpSession:
        t = self.config.timeout_s or get_settings().service_timeout_s
        return McpSession(str(self.config.url), headers=self.config.headers, token=self.target.auth_token, timeout=t)

    async def describe(self) -> dict:
        try:
            async with self._session() as s:
                tools = await s.list_tools()
                info = s.server_info
        except McpError as e:
            raise e.to_adapter() from e
        tool = next((t for t in tools if t.get("name") == self.config.tool), None)
        if tool is None:
            raise AdapterError(f"the MCP server has no tool '{self.config.tool}'", code="no_such_tool")
        return tool_manifest(tool, info, self.config.prefix)

    async def health(self) -> bool:
        try:
            async with self._session():
                return True
        except McpError:
            return False

    async def invoke(self, inputs: dict, config: dict, context: dict) -> InvokeResult:
        arguments = {k: v for k, v in inputs.items() if v is not None}
        try:
            async with self._session() as s:
                result = await s.call_tool(self.config.tool, arguments)
            return InvokeResult(status="succeeded", outputs=tool_outputs(result, self.config.structured))
        except McpError as e:
            raise e.to_adapter() from e


async def server_tools(url: str, token: str | None = None, headers: dict | None = None) -> tuple[dict, list[dict]]:
    """Server info and tools of an MCP server (for the import dialog)."""
    async with McpSession(url, headers=headers, token=token, timeout=30) as s:
        return {**s.server_info, "instructions": s.instructions}, await s.list_tools()
