"""Workflow graph format and design-time validation.

A graph is a DAG of nodes. Each node calls one registered service (pinned by id, i.e. by
name@version). Node inputs are JMESPath expressions evaluated on the run context
(see docs/service-contract.md §5):

    {"params": {...}, "nodes": {"<node_id>": {"outputs": {...}}}, "item": ..., "index": 0}

Control flow, per node: `when` (run only if this expression is truthy, otherwise the node is
skipped), `for_each` (run once per element of this list, with `item` and `index` set; the outputs
become a list), `trigger` (what a skipped parent means) and `max_parallel` (loop concurrency).

Validation never raises: it returns a list of issues. Errors block publishing a version;
warnings are shown in the editor but do not block.
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass
from fnmatch import fnmatch
from typing import Any, Literal

import jmespath
from jmespath.exceptions import JMESPathError
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, Field, field_validator, model_serializer, model_validator

from .experience import ChatExperience
from .engine.scheduler import stream_source
from .model_registry import model_fields
from . import templates as tpl
from .contract import (EMPTY_OBJECT, check_object_schema, is_artifact_schema, node_output_schema,
                       schema_fields_from_config, secret_fields, validate_instance)

NODE_ID_PATTERN = r"^[a-z_][a-z0-9_]*$"  # a bare JMESPath identifier: nodes.<id>.outputs…
CONTEXT_ROOTS = ("params", "nodes", "item", "index")
MAX_ITEMS = 1000  # loop items per node and run


# ------------------------------------------------------------------------------ format
class Position(BaseModel):
    x: float = 0
    y: float = 0


class Node(BaseModel):
    id: str = Field(pattern=NODE_ID_PATTERN, max_length=64)
    service_id: uuid.UUID
    # "name@version", filled in by the server so a version stays readable if the service goes away.
    service: str | None = None
    label: str = ""
    position: Position = Field(default_factory=Position)
    inputs: dict[str, str] = Field(default_factory=dict, description="input property -> JMESPath expression")
    templates: dict[str, str] = Field(default_factory=dict,
                                      description="input property -> text template (Jinja) over the same context")
    config: dict[str, Any] = Field(default_factory=dict, description="non-secret config defaults")
    retries: int = Field(2, ge=0, le=20, description="extra attempts after a retryable failure")
    timeout_s: float | None = Field(None, gt=0, le=7 * 86400, description="limit for one attempt (default: 24 h)")
    when: str = Field("", max_length=2000, description="JMESPath condition; the node is skipped when it is falsy")
    for_each: str = Field("", max_length=2000, description="JMESPath giving a list; the node runs once per element")
    max_parallel: int = Field(4, ge=1, le=100, description="loop items running at the same time")
    cache: bool = Field(False, description="reuse the outputs of an earlier call with the same service version, "
                                           "inputs (files by content) and config instead of calling again")
    cache_ttl_s: int | None = Field(None, gt=0, description="how long cached outputs stay valid (default: forever)")
    trigger: Literal["all_succeeded", "none_failed"] = Field(
        "all_succeeded", description="all_succeeded: skipped if a parent was skipped; none_failed: runs unless a parent failed")


class Edge(BaseModel):
    source: str
    target: str


class Graph(BaseModel):
    chat_experience: ChatExperience | None = None

    @classmethod
    def for_execution(cls, raw: dict):
        return cls.model_validate({**raw, "chat_experience": ChatExperience.stored(raw.get("chat_experience"))})

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        # Keep legacy draft/version equality and exported graph shape.
        data = handler(self)
        if self.chat_experience is None:
            data.pop("chat_experience", None)
        return data

    params_schema: dict = Field(default_factory=lambda: dict(EMPTY_OBJECT),
                                description="JSON Schema of the workflow run parameters")
    nodes: list[Node] = Field(default_factory=list)
    edges: list[Edge] = Field(default_factory=list)
    outputs: dict[str, str] = Field(default_factory=dict, description="workflow output -> JMESPath expression")

    @field_validator("params_schema")
    @classmethod
    def _params(cls, v: dict) -> dict:
        return check_object_schema(v, "params_schema")

    @model_validator(mode="after")
    def _dedupe_edges(self) -> "Graph":
        seen, edges = set(), []
        for e in self.edges:
            if (e.source, e.target) not in seen:
                seen.add((e.source, e.target))
                edges.append(e)
        self.edges = edges
        return self


@dataclass
class Issue:
    level: Literal["error", "warning"]
    message: str
    node_id: str | None = None
    field: str | None = None  # "inputs.<name>", "config.<name>", "outputs.<name>", "edges", "params_schema"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ServiceInfo:
    """What the validator needs to know about a service."""

    ref: str  # name@version
    input_schema: dict
    output_schema: dict
    config_schema: dict | None
    mode: str = "sync"
    stream_schema: dict | None = None


# ----------------------------------------------------------------------- schema helpers
def _types(schema: Any) -> set[str] | None:
    """The JSON types a schema allows, or None when unknown/unconstrained.

    Files are their own type, "artifact", so they only map onto file inputs.
    """
    if not isinstance(schema, dict):
        return None
    if is_artifact_schema(schema):
        return {"artifact"}
    t = schema.get("type")
    if isinstance(t, str):
        return {t}
    if isinstance(t, list) and t:
        return set(t)
    if "const" in schema:
        return {_json_type(schema["const"])}
    if "enum" in schema and schema["enum"]:
        return {_json_type(v) for v in schema["enum"]}
    alts = schema.get("anyOf") or schema.get("oneOf")
    if isinstance(alts, list) and alts:  # a union (e.g. Optional[int]: anyOf integer, null)
        found = [_types(a) for a in alts]
        if all(found):
            return set().union(*found)
    return None


def _json_type(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    return "object"


def _describe(schema: Any) -> str:
    t = _types(schema)
    if not t:
        return "any"
    out = []
    for x in sorted(t):
        if x == "artifact":
            out.append(f"file<{_content_type(schema)}>" if _content_type(schema) else "file")
        elif x == "array" and isinstance(schema.get("items"), dict) and _types(schema["items"]):
            out.append(f"array<{_describe(schema['items'])}>")
        else:
            out.append(x)
    return " | ".join(out)


def compatible(src: Any, dst: Any) -> bool:
    """Can a value matching `src` be given where `dst` is expected? Unknown types pass."""
    s, d = _types(src), _types(dst)
    if s is None or d is None:
        return True
    if s == {"artifact"} and d == {"artifact"}:
        return _content_types_match(_content_type(src), _content_type(dst))
    for t in s - {"null"}:
        if t in d or (t == "integer" and "number" in d):
            continue
        return False
    if "array" in s and "array" in d and isinstance(src, dict) and isinstance(dst, dict):
        return compatible(src.get("items"), dst.get("items"))
    return True


def _content_type(schema: dict) -> str | None:
    if schema.get("x-content-type"):
        return schema["x-content-type"]
    for alt in schema.get("anyOf") or schema.get("oneOf") or []:
        if isinstance(alt, dict) and alt.get("x-content-type"):
            return alt["x-content-type"]
    return None


def _content_types_match(src: str | None, dst: str | None) -> bool:
    """image/png fits image/*; unknown on either side passes."""
    if not src or not dst:
        return True
    return fnmatch(src, dst) or fnmatch(dst, src)


_FUNCTION_TYPES = {
    "length": "integer", "to_string": "string", "join": "string", "type": "string",
    "to_number": "number", "sum": "number", "avg": "number", "abs": "number", "ceil": "number", "floor": "number",
    "contains": "boolean", "starts_with": "boolean", "ends_with": "boolean", "not_null": None,
    "keys": "array", "values": "array", "sort": "array", "reverse": "array", "to_array": "array",
}


class _Missing:
    def __init__(self, path: str):
        self.path = path


def _prop(schema: Any, name: str, path: str) -> Any:
    if not isinstance(schema, dict):
        return None
    props = schema.get("properties")
    if isinstance(props, dict) and name in props:
        return props[name]
    if _types(schema) and "object" not in _types(schema):  # a field of a list, a string…: always null
        return _Missing(path)
    # Only report a missing field when the schema clearly closes the object.
    if isinstance(props, dict) and schema.get("additionalProperties") is False:
        return _Missing(path)
    if isinstance(schema.get("additionalProperties"), dict):
        return schema["additionalProperties"]
    return None


def _items(schema: Any) -> Any:
    return schema.get("items") if isinstance(schema, dict) and isinstance(schema.get("items"), dict) else None


def infer(ast: dict, schema: Any, path: str = "") -> Any:
    """Infer the JSON Schema of a JMESPath AST applied to data matching `schema`.

    Returns a schema dict, None (unknown) or _Missing (a field that cannot exist).
    """
    if isinstance(schema, _Missing):
        return schema
    kind, kids = ast.get("type"), ast.get("children") or []
    if kind == "field":
        return _prop(schema, ast["value"], f"{path}.{ast['value']}".lstrip("."))
    if kind == "subexpression":
        cur = schema
        for k in kids:
            cur = infer(k, cur, path)
            if isinstance(cur, _Missing):
                return cur
            path = _extend(path, k)
        return cur
    if kind == "index_expression":
        left = infer(kids[0], schema, path)
        return left if isinstance(left, _Missing) else _items(left)
    if kind == "index":
        return _items(schema)
    if kind == "projection":
        left = infer(kids[0], schema, path)
        if isinstance(left, _Missing):
            return left
        right = infer(kids[1], _items(left), _extend(path, kids[0]) + "[*]")
        if isinstance(right, _Missing):
            return right
        return {"type": "array", "items": right} if right is not None else {"type": "array"}
    if kind == "flatten":
        left = infer(kids[0], schema, path)
        if isinstance(left, _Missing) or left is None:
            return left
        inner = _items(left)
        return {"type": "array", "items": _items(inner)} if _types(inner) == {"array"} else left
    if kind in ("current", "identity"):
        return schema
    if kind == "literal":
        return {"type": _json_type(ast.get("value"))}
    if kind == "function_expression":
        name = ast.get("value")
        if name in ("sum", "max", "min") and kids:  # sum of integers is an integer
            arg = infer(kids[0], schema, path)
            if isinstance(arg, _Missing):
                return arg
            if _types(_items(arg)) == {"integer"}:
                return {"type": "integer"}
        t = _FUNCTION_TYPES.get(name)
        return {"type": t} if t else None
    if kind in ("comparator", "and_expression", "or_expression", "not_expression"):
        return {"type": "boolean"} if kind != "or_expression" else None
    return None


def _extend(path: str, ast: dict) -> str:
    if ast.get("type") == "field":
        return f"{path}.{ast['value']}".lstrip(".")
    return path


def referenced_nodes(ast: Any) -> set[str]:
    """Node ids an expression reads (nodes.<id>…)."""
    found: set[str] = set()

    def walk(n: Any) -> None:
        if not isinstance(n, dict):
            return
        kids = n.get("children") or []
        if n.get("type") == "subexpression" and len(kids) >= 2:
            a, b = kids[0], kids[1]
            if a.get("type") == "field" and a.get("value") == "nodes" and b.get("type") == "field":
                found.add(b["value"])
        for k in kids:
            walk(k)

    walk(ast)
    return found


def root_fields(ast: Any) -> set[str]:
    """The top-level context fields an expression starts from."""
    roots: set[str] = set()

    def walk(n: Any, at_root: bool) -> None:
        if not isinstance(n, dict):
            return
        kind, kids = n.get("type"), n.get("children") or []
        if kind == "field" and at_root:
            roots.add(n["value"])
        elif kind in ("subexpression", "index_expression", "projection", "flatten", "filter_projection"):
            # Only the left-most child is evaluated against the context.
            if kids:
                walk(kids[0], at_root)
        elif kind in ("function_expression", "comparator", "and_expression", "or_expression",
                      "not_expression", "multi_select_list", "multi_select_dict", "key_val_pair", "pipe"):
            for i, k in enumerate(kids):
                walk(k, at_root and not (kind == "pipe" and i > 0))
        elif kind == "expref":
            return

    walk(ast, True)
    return roots


# --------------------------------------------------------------------------- validation
def context_schema(graph: Graph, services: dict[uuid.UUID, ServiceInfo]) -> dict:
    nodes = {}
    for n in graph.nodes:
        s = services.get(n.service_id)
        out = node_output_schema(s.output_schema, n.config) if s else {}
        if n.for_each.strip():
            out = {"type": "array", "items": out}  # one entry per item
        nodes[n.id] = {"type": "object", "properties": {"outputs": out}}
    return {
        "type": "object",
        "properties": {
            "params": graph.params_schema,
            "nodes": {"type": "object", "properties": nodes, "additionalProperties": False},
            "item": {},
            "index": {"type": "integer"},
        },
    }


def loop_context(ctx: dict, for_each: str) -> dict:
    """The context schema inside a loop: `item` typed from the list expression."""
    try:
        listed = infer(jmespath.compile(for_each).parsed, ctx)
    except JMESPathError:
        listed = None
    item = _items(listed) if isinstance(listed, dict) else None
    return {**ctx, "properties": {**ctx["properties"], "item": item or {}}}


def ancestors(graph: Graph) -> dict[str, set[str]]:
    parents: dict[str, set[str]] = defaultdict(set)
    for e in graph.edges:
        parents[e.target].add(e.source)
    memo: dict[str, set[str]] = {}

    def up(n: str, seen: frozenset) -> set[str]:
        if n in memo:
            return memo[n]
        out: set[str] = set()
        for p in parents.get(n, ()):
            if p in seen:
                continue  # cycle, reported separately
            out |= {p} | up(p, seen | {p})
        memo[n] = out
        return out

    return {n.id: up(n.id, frozenset({n.id})) for n in graph.nodes}


def find_cycle(graph: Graph) -> list[str] | None:
    children: dict[str, list[str]] = defaultdict(list)
    for e in graph.edges:
        children[e.source].append(e.target)
    state: dict[str, int] = {}
    stack: list[str] = []

    def dfs(n: str) -> list[str] | None:
        state[n] = 1
        stack.append(n)
        for c in children.get(n, ()):
            if state.get(c) == 1:
                return stack[stack.index(c):] + [c]
            if c not in state and (cyc := dfs(c)):
                return cyc
        stack.pop()
        state[n] = 2
        return None

    for n in graph.nodes:
        if n.id not in state and (cyc := dfs(n.id)):
            return cyc
    return None


def topological_order(graph: Graph) -> list[str]:
    indeg = {n.id: 0 for n in graph.nodes}
    children: dict[str, list[str]] = defaultdict(list)
    for e in graph.edges:
        if e.source in indeg and e.target in indeg:
            children[e.source].append(e.target)
            indeg[e.target] += 1
    ready = [n for n, d in indeg.items() if d == 0]
    order = []
    while ready:
        n = ready.pop(0)
        order.append(n)
        for c in children[n]:
            indeg[c] -= 1
            if indeg[c] == 0:
                ready.append(c)
    return order


def _check_expression(expr: str, *, ctx_schema: dict, target: Any, allowed_nodes: set[str] | None,
                      node_ids: set[str], node_id: str | None, field: str, loop: bool = False) -> list[Issue]:
    issues: list[Issue] = []

    def add(level, msg):
        issues.append(Issue(level, msg, node_id, field))

    try:
        ast = jmespath.compile(expr).parsed
    except JMESPathError as e:
        add("error", f"invalid JMESPath: {str(e).splitlines()[0]}")
        return issues

    for root in sorted(root_fields(ast) - set(CONTEXT_ROOTS)):
        add("warning", f"'{root}' is not part of the context (use params, nodes or item); it evaluates to null")
    if not loop and root_fields(ast) & {"item", "index"}:
        where = "in 'for each' itself" if field == "for_each" else "unless the node has 'for each'"
        add("warning", f"'item' and 'index' are not set {where}: they evaluate to null")

    for ref in sorted(referenced_nodes(ast)):
        if ref not in node_ids:
            add("error", f"unknown node '{ref}'")
        elif allowed_nodes is not None and ref not in allowed_nodes:
            add("error", f"node '{ref}' is not upstream: connect it to this node with an edge")

    inferred = infer(ast, ctx_schema)
    if isinstance(inferred, _Missing):
        if not any(i.level == "error" for i in issues):  # an unknown node is already reported
            add("warning", f"'{inferred.path}' does not exist in the source schema")
    elif target is not None and not compatible(inferred, target):
        add("warning", f"type mismatch: expression gives {_describe(inferred)}, expected {_describe(target)}")
    return issues


def validate_graph(graph: Graph, services: dict[uuid.UUID, ServiceInfo],
                   models: dict[str, dict] | None = None) -> list[Issue]:
    """`models`: the declared models (name -> {kind, last_health}), to check config fields that
    name one (x-model). None: not checked."""
    issues: list[Issue] = []
    if graph.chat_experience:
        message = (graph.params_schema.get("properties") or {}).get("message")
        if not isinstance(message, dict) or message.get("type") not in ("string", ["string"]) or "reply" not in graph.outputs:
            issues.append(Issue("error", "Chat experience requires a text message parameter and a reply output"))
    ids = [n.id for n in graph.nodes]
    node_ids = set(ids)
    for dup in sorted({i for i in ids if ids.count(i) > 1}):
        issues.append(Issue("error", f"duplicate node id '{dup}'", dup))

    for e in graph.edges:
        for end in (e.source, e.target):
            if end not in node_ids:
                issues.append(Issue("error", f"edge {e.source} → {e.target} references unknown node '{end}'", None, "edges"))
        if e.source == e.target:
            issues.append(Issue("error", "a node cannot depend on itself", e.source, "edges"))
    if cyc := find_cycle(graph):
        issues.append(Issue("error", "cycle: " + " → ".join(cyc), cyc[0], "edges"))

    ctx = context_schema(graph, services)
    ups = ancestors(graph)
    parents_of: dict[str, set[str]] = defaultdict(set)
    for e in graph.edges:
        parents_of[e.target].add(e.source)

    for n in graph.nodes:
        svc = services.get(n.service_id)
        if svc is None:
            issues.append(Issue("error", f"service {n.service or n.service_id} is not registered", n.id))
            continue
        props = svc.input_schema.get("properties") or {}
        closed = svc.input_schema.get("additionalProperties") is False
        node_ctx = ctx
        common = dict(allowed_nodes=ups[n.id], node_ids=node_ids, node_id=n.id)
        if n.when.strip():
            issues += _check_expression(n.when, ctx_schema=ctx, target=None, field="when", **common)
        src = stream_source(n.for_each)
        if src:  # consume what a stream node emits, while it runs
            src_node = next((x for x in graph.nodes if x.id == src), None)
            src_svc = services.get(src_node.service_id) if src_node else None
            if src_node is None:
                issues.append(Issue("error", f"unknown node '{src}'", n.id, "for_each"))
            elif src not in parents_of[n.id]:
                issues.append(Issue("error", f"connect '{src}' to this node with an edge to use its stream", n.id, "for_each"))
            elif src_svc and src_svc.mode != "stream":
                issues.append(Issue("error", f"'{src}' ({src_svc.ref}) is not a stream service: it emits nothing", n.id, "for_each"))
            elif src_node.for_each.strip():
                issues.append(Issue("error", f"'{src}' is a loop: streaming from a loop is not supported", n.id, "for_each"))
            item = (src_svc.stream_schema if src_svc else None) or {}
            node_ctx = {**ctx, "properties": {**ctx["properties"], "item": item}}
            if src_node is not None:
                for expr in [*n.inputs.values(), n.when]:
                    try:
                        refs = referenced_nodes(jmespath.compile(expr).parsed) if expr.strip() else set()
                    except JMESPathError:
                        refs = set()
                    if src in refs:
                        issues.append(Issue("warning", f"'{src}' is still running while this node consumes its stream: "
                                                       f"its outputs are null here (use item)", n.id, "inputs"))
                        break
        elif n.for_each.strip():
            issues += _check_expression(n.for_each, ctx_schema=ctx, target={"type": "array"}, field="for_each", **common)
        if n.cache and any(stream_source(x.for_each) == n.id for x in graph.nodes):
            issues.append(Issue("error", "a node whose stream another node consumes cannot be cached: "
                                         "a cached result emits nothing", n.id, "cache"))
            node_ctx = loop_context(ctx, n.for_each)
        for name, expr in n.inputs.items():
            if not expr.strip():
                continue
            if name not in props and closed:
                issues.append(Issue("warning", f"'{name}' is not an input of {svc.ref}", n.id, f"inputs.{name}"))
            issues += _check_expression(expr, ctx_schema=node_ctx, target=props.get(name), field=f"inputs.{name}",
                                        loop=bool(n.for_each.strip()), **common)
        for name, text in n.templates.items():
            issues += _check_template(name, text, n, props, closed, svc, node_ctx, common)
        for name in svc.input_schema.get("required") or []:
            if not n.inputs.get(name, "").strip() and not n.templates.get(name, "").strip():
                issues.append(Issue("error", f"required input '{name}' is not mapped", n.id, f"inputs.{name}"))

        for field in sorted(schema_fields_from_config(svc.output_schema)):
            value = n.config.get(field)
            if value in (None, {}):
                continue
            try:
                Draft202012Validator.check_schema(value)
            except SchemaError as e:
                issues.append(Issue("error", f"config {field}: not a valid JSON Schema: {e.message}", n.id, f"config.{field}"))
        if models is not None:
            for field, kind in sorted(model_fields(svc.config_schema).items()):
                name = n.config.get(field)
                if not name:
                    continue
                m = models.get(name)
                if m is None:
                    issues.append(Issue("error", f"config {field}: no model named '{name}' is declared (see Models)",
                                        n.id, f"config.{field}"))
                elif m["kind"] != kind:
                    issues.append(Issue("error", f"config {field}: '{name}' is a {m['kind']} model, a {kind} model "
                                                 f"is needed", n.id, f"config.{field}"))
                elif m.get("last_health") == "down":
                    issues.append(Issue("warning", f"config {field}: model '{name}' is down at the last check",
                                        n.id, f"config.{field}"))
        secrets = secret_fields(svc.config_schema)
        for name in sorted(secrets & set(n.config)):
            issues.append(Issue("error", f"'{name}' is a secret: set it on the workflow instance, not in the workflow",
                                n.id, f"config.{name}"))
        if svc.config_schema:
            # Required config can still come from the instance (step 3): only check what is set.
            relaxed = {k: v for k, v in svc.config_schema.items() if k != "required"}
            for err in validate_instance(relaxed, {k: v for k, v in n.config.items() if k not in secrets}):
                where, _, msg = err.partition(": ")
                f = "config" if where == "(root)" else f"config.{where.split('/')[0]}"
                issues.append(Issue("error", f"config {where}: {msg}", n.id, f))

    for name, expr in graph.outputs.items():
        issues += _check_expression(expr, ctx_schema=ctx, target=None, allowed_nodes=None,
                                    node_ids=node_ids, node_id=None, field=f"outputs.{name}")
    return issues


def _check_template(name: str, text: str, n: Node, props: dict, closed: bool, svc: ServiceInfo, ctx: dict,
                    common: dict) -> list[Issue]:
    issues: list[Issue] = []
    field = f"inputs.{name}"
    if not text.strip():
        return issues
    if n.inputs.get(name, "").strip():
        issues.append(Issue("error", f"'{name}' has both an expression and a template: keep one", n.id, field))
    if name not in props and closed:
        issues.append(Issue("warning", f"'{name}' is not an input of {svc.ref}", n.id, field))
    error, refs, unknown = tpl.check(text)
    if error:
        return [*issues, Issue("error", f"invalid template: {error}", n.id, field)]
    for root in sorted(unknown):
        issues.append(Issue("warning", f"'{root}' is not part of the context (use params, nodes or item); "
                                       f"it renders as an empty string", n.id, field))
    seen: set[str] = set()
    loop = bool(n.for_each.strip())
    for ref in refs:
        for i in _check_expression(ref.expression, ctx_schema=ctx, target=None, field=field, loop=loop, **common):
            if i.message not in seen:
                seen.add(i.message)
                issues.append(Issue(i.level, f"{i.message} (template line {ref.line})" if "line" not in i.message
                                    else i.message, n.id, field))
    target = props.get(name)
    if target is not None and not compatible({"type": "string"}, target):
        issues.append(Issue("warning", f"type mismatch: a template gives a string, expected {_describe(target)}", n.id, field))
    return issues


def evaluate(expression: str, context: Any) -> Any:
    return jmespath.search(expression, context)
