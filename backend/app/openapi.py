"""Turn an OpenAPI 3 document into services of the `rest` adapter (one per operation)."""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

import yaml

from .contract import CONTRACT_VERSION, Manifest

METHODS = ("get", "post", "put", "patch", "delete")
NAME_MAX = 100
ARTIFACT = {"type": "object", "format": "artifact", "title": "Artifact", "required": ["$artifact"], "properties": {
    "$artifact": {"type": "string"}, "filename": {"type": ["string", "null"]},
    "content_type": {"type": ["string", "null"]}, "size": {"type": ["integer", "null"]}}}
BINARY_TYPES = re.compile(r"^(application/(octet-stream|pdf|zip|gzip|x-[\w.+-]+)|image/|audio/|video/)")


class OpenAPIError(ValueError):
    pass


def load(text: str | bytes | dict) -> dict:
    """Parse a JSON or YAML OpenAPI document."""
    if isinstance(text, dict):
        doc = text
    else:
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise OpenAPIError(f"not JSON or YAML: {e}") from e
    if not isinstance(doc, dict):
        raise OpenAPIError("not an OpenAPI document")
    if "swagger" in doc:
        raise OpenAPIError("Swagger 2.0 is not supported: convert it to OpenAPI 3 first (e.g. with swagger2openapi)")
    if not str(doc.get("openapi", "")).startswith("3."):
        raise OpenAPIError("not an OpenAPI 3 document (no 'openapi: 3.x' field)")
    if not isinstance(doc.get("paths"), dict):
        raise OpenAPIError("the document has no paths")
    return doc


# --------------------------------------------------------------------------- schemas
class _Resolver:
    def __init__(self, doc: dict):
        self.doc = doc
        self.v31 = str(doc.get("openapi", "")).startswith("3.1")

    def ref(self, ref: str) -> Any:
        if not ref.startswith("#/"):
            raise OpenAPIError(f"external reference not supported: {ref}")
        node: Any = self.doc
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or part not in node:
                raise OpenAPIError(f"unresolved reference: {ref}")
            node = node[part]
        return node

    def deref(self, obj: Any) -> Any:
        """A parameter/response/body object (not a schema), following $ref."""
        seen = 0
        while isinstance(obj, dict) and "$ref" in obj:
            obj = self.ref(obj["$ref"])
            seen += 1
            if seen > 20:
                raise OpenAPIError("reference loop")
        return obj

    def schema(self, s: Any, depth: int = 0, stack: tuple = ()) -> dict:
        """An OpenAPI schema as plain JSON Schema: $refs inlined (recursion cut), 3.0 quirks converted."""
        if not isinstance(s, dict):
            return {}
        if "$ref" in s:
            ref = s["$ref"]
            if ref in stack or depth > 12:
                return {"description": f"(recursive: {ref.rsplit('/', 1)[-1]})"}
            target = self.schema(self.ref(ref), depth + 1, (*stack, ref))
            extra = {k: v for k, v in s.items() if k != "$ref"}
            return {**target, **extra} if extra else target
        out: dict = {}
        for k, v in s.items():
            if k in ("properties", "patternProperties", "$defs", "definitions") and isinstance(v, dict):
                out[k] = {n: self.schema(x, depth + 1, stack) for n, x in v.items()}
            elif k in ("items", "additionalProperties", "not", "contains", "propertyNames") and isinstance(v, dict):
                out[k] = self.schema(v, depth + 1, stack)
            elif k in ("allOf", "anyOf", "oneOf", "prefixItems") and isinstance(v, list):
                out[k] = [self.schema(x, depth + 1, stack) for x in v]
            elif k in ("nullable", "discriminator", "xml", "externalDocs", "example"):
                continue
            else:
                out[k] = copy.deepcopy(v)
        if "example" in s and "examples" not in out:
            out["examples"] = [s["example"]]
        if s.get("nullable") is True and "type" in out:
            t = out["type"]
            out["type"] = [*t, "null"] if isinstance(t, list) else [t, "null"]
        if out.get("format") == "binary" or (out.get("type") == "string" and out.get("contentMediaType") and not self.v31):
            out = {**ARTIFACT, **({"description": out["description"]} if out.get("description") else {})}
        if isinstance(out.get("exclusiveMinimum"), bool):  # 3.0 boolean form
            if out.pop("exclusiveMinimum") and "minimum" in out:
                out["exclusiveMinimum"] = out.pop("minimum")
        if isinstance(out.get("exclusiveMaximum"), bool):
            if out.pop("exclusiveMaximum") and "maximum" in out:
                out["exclusiveMaximum"] = out.pop("maximum")
        return out


# ------------------------------------------------------------------------- operations
@dataclass
class Operation:
    key: str  # "GET /books/{id}"
    name: str
    title: str
    method: str
    path: str
    summary: str
    supported: bool = True
    reason: str | None = None
    manifest: dict | None = None
    adapter_config: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("key", "name", "title", "method", "path", "summary", "supported",
                                              "reason", "manifest", "adapter_config")}


def slug(text: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", text)
    s = re.sub(r"[^a-z0-9._-]+", "-", s.lower()).strip("-._")
    return s or "op"


def base_url_of(doc: dict, source_url: str | None) -> str | None:
    servers = doc.get("servers") or []
    url = servers[0].get("url") if servers and isinstance(servers[0], dict) else None
    if url:
        for name, var in ((servers[0].get("variables") or {}).items()):
            url = url.replace("{" + name + "}", str((var or {}).get("default", "")))
    if url and re.match(r"^https?://", url):
        return url.rstrip("/")
    if source_url:
        return urljoin(source_url, url or "/").rstrip("/")
    return None


def _security(doc: dict, op: dict) -> dict:
    """The first API key / bearer scheme the operation accepts, as RestAuth settings."""
    reqs = op.get("security", doc.get("security")) or []
    schemes = (doc.get("components") or {}).get("securitySchemes") or {}
    for req in reqs:
        for name in req or {}:
            sc = schemes.get(name) or {}
            if sc.get("type") == "http" and str(sc.get("scheme", "")).lower() == "bearer":
                return {"type": "bearer", "config_field": "api_key"}
            if sc.get("type") == "apiKey" and sc.get("in") in ("header", "query"):
                return {"type": sc["in"], "name": sc.get("name"), "config_field": "api_key"}
            if sc.get("type") == "oauth2" or sc.get("type") == "openIdConnect":
                return {"type": "bearer", "config_field": "api_key"}
    return {"type": "none"}


def _media(content: dict | None, prefer: tuple[str, ...]) -> tuple[str | None, dict]:
    content = content or {}
    for ct in prefer:
        for k, v in content.items():
            if k.split(";")[0].strip().lower() == ct or (ct.endswith("+json") and k.lower().endswith("+json")):
                return k.split(";")[0].strip().lower(), v or {}
    if content:
        k, v = next(iter(content.items()))
        return k.split(";")[0].strip().lower(), v or {}
    return None, {}


def operations(doc: dict, source_url: str | None = None, prefix: str = "") -> list[Operation]:
    r = _Resolver(doc)
    info = doc.get("info") or {}
    version = re.sub(r"\s+", "-", str(info.get("version") or "1.0.0"))[:50]
    api_tags = slug(info.get("title") or "api")
    base = base_url_of(doc, source_url)
    ops: list[Operation] = []
    for path, item in doc["paths"].items():
        item = r.deref(item) or {}
        common = item.get("parameters") or []
        for method in METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            key = f"{method.upper()} {path}"
            opid = op.get("operationId") or f"{method}-{path}"
            name = slug(f"{prefix}-{opid}" if prefix else opid)[:NAME_MAX]
            title = op.get("summary") or opid
            o = Operation(key=key, name=name, title=str(title)[:200], method=method.upper(), path=path,
                          summary=str(op.get("summary") or op.get("description") or ""))
            try:
                _build(r, doc, op, common, o, version, base, api_tags)
            except OpenAPIError as e:
                o.supported, o.reason = False, str(e)
            ops.append(o)
    names = [o.name for o in ops]
    for o in ops:  # operationIds are unique, generated names may not be
        if names.count(o.name) > 1:
            o.name = slug(f"{o.name}-{o.method}")[:NAME_MAX]
    return ops


def _build(r: _Resolver, doc: dict, op: dict, common: list, o: Operation, version: str, base: str | None,
           api_tag: str) -> None:
    props: dict[str, dict] = {}
    required: list[str] = []
    params = []
    seen = set()
    for p in [*(op.get("parameters") or []), *common]:  # operation-level wins
        p = r.deref(p)
        if not isinstance(p, dict) or (p.get("name"), p.get("in")) in seen:
            continue
        seen.add((p.get("name"), p.get("in")))
        where = p.get("in")
        if where == "cookie":
            if p.get("required"):
                raise OpenAPIError(f"required cookie parameter '{p['name']}' is not supported")
            continue
        if where == "header" and p["name"].lower() in ("authorization", "content-type", "accept"):
            continue
        sch = r.schema(p.get("schema") or (_media(p.get("content"), ("application/json",))[1].get("schema")) or {})
        if p.get("description") and "description" not in sch:
            sch["description"] = p["description"]
        name = p["name"]
        if name in props:
            name = f"{where}_{name}"
        props[name] = sch
        if p.get("required") or where == "path":
            required.append(name)
        params.append({"name": p["name"], "in": where, **({"input": name} if name != p["name"] else {})})

    body_cfg: dict = {"body": "none"}
    rb = r.deref(op.get("requestBody")) if op.get("requestBody") else None
    if rb:
        ct, media = _media(rb.get("content"), ("application/json", "+json", "multipart/form-data",
                                                "application/x-www-form-urlencoded"))
        if ct is None:
            raise OpenAPIError("request body without a content type")
        sch = r.schema(media.get("schema") or {})
        kind = ("json" if ct == "application/json" or ct.endswith("+json") else
                "multipart" if ct == "multipart/form-data" else
                "form" if ct == "application/x-www-form-urlencoded" else None)
        if kind is None:
            if BINARY_TYPES.match(ct) or ct.startswith("text/"):
                raise OpenAPIError(f"request bodies of type {ct} are not supported yet")
            raise OpenAPIError(f"request body type {ct} is not supported")
        body_props = sch.get("properties") if sch.get("type", "object") == "object" else None
        flat = isinstance(body_props, dict) and body_props and not (set(body_props) & set(props)) \
            and not sch.get("oneOf") and not sch.get("anyOf")
        if flat:
            props.update(body_props)
            if rb.get("required"):
                required += [k for k in sch.get("required") or [] if k in body_props]
            body_cfg = {"body": kind, "body_fields": list(body_props)}
        elif kind != "json":
            raise OpenAPIError(f"{ct} body must be an object with properties")
        else:
            bname = "body" if "body" not in props else "request_body"
            props[bname] = sch
            if rb.get("required"):
                required.append(bname)
            body_cfg = {"body": "json", "body_input": bname}
        if kind == "multipart":
            body_cfg["file_fields"] = [k for k, v in body_props.items() if v.get("format") == "artifact"]

    # response: the first 2xx
    responses = op.get("responses") or {}
    code = next((c for c in sorted(map(str, responses)) if c.startswith("2")), None) or ("default" if "default" in responses else None)
    out_cfg: dict = {"output": "none"}
    out_schema: dict = {"type": "object", "properties": {}}
    if code and code != "204":
        resp = r.deref(responses.get(code) if code in responses else responses.get(int(code))) or {}
        ct, media = _media(resp.get("content"), ("application/json", "+json"))
        if ct is None:
            pass
        elif ct == "application/json" or ct.endswith("+json"):
            sch = r.schema(media.get("schema") or {})
            if sch.get("type") == "object" or (not sch.get("type") and sch.get("properties")):
                out_cfg, out_schema = {"output": "json"}, {**sch, "type": "object"}
            else:
                out_cfg = {"output": "json", "output_key": "result"}
                out_schema = {"type": "object", "properties": {"result": sch}}
        elif ct.startswith("text/") and not ct.startswith("text/csv"):
            out_cfg = {"output": "text", "output_key": "text"}
            out_schema = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
        else:
            out_cfg = {"output": "file", "output_key": "file"}
            out_schema = {"type": "object", "properties": {"file": {**ARTIFACT, "x-content-type": ct}}, "required": ["file"]}

    auth = _security(doc, op)
    config_schema = None
    if auth["type"] != "none":
        config_schema = {"type": "object", "properties": {"api_key": {
            "type": "string", "format": "password", "x-secret": True, "title": "API key",
            "description": "Secret, set on an instance. Without it, the token given when registering the service is used."}}}

    if not base:
        raise OpenAPIError("no server URL: give the API's base URL")
    input_schema = {"type": "object", "properties": props, **({"required": sorted(set(required))} if required else {})}
    tags = [api_tag, "rest", *[slug(t) for t in op.get("tags") or []]]
    raw = {
        "contract_version": CONTRACT_VERSION, "name": o.name, "version": version, "title": o.title,
        "description": str(op.get("description") or op.get("summary") or "")[:5000], "mode": "sync",
        "input_schema": input_schema, "output_schema": out_schema, "tags": list(dict.fromkeys(tags)),
        **({"config_schema": config_schema} if config_schema else {}),
    }
    try:
        o.manifest = Manifest.model_validate(raw).model_dump(exclude_none=True)
    except ValueError as e:
        raise OpenAPIError(f"cannot make a service of it: {str(e).splitlines()[0]}") from e
    o.adapter_config = {"base_url": base, "method": o.method, "path": o.path, "params": params,
                        **body_cfg, **out_cfg, "auth": auth}
    json.dumps(o.adapter_config)  # must be serialisable
