"""Text templates for node inputs: Jinja syntax over the run context.

    Summarise for {{ params.audience }}:
    {% for hit in nodes.search.outputs.hits %}- {{ hit.title }}: {{ hit.text }}
    {% endfor %}

Templates see the same context as JMESPath mappings (params, nodes.<id>.outputs, item, index).
They render in a sandbox (no attribute tricks, no file or network access); a missing value
renders as an empty string. Filters: Jinja's, plus `json` (compact JSON, non-ASCII kept).
Functions: `today()` (the date, "2026-12-16"; `today("%A %d %B %Y")`, `today(tz="Asia/Riyadh")`) and
`now()` (the time, ISO 8601), so that a prompt can say what day it is.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from jinja2 import ChainableUndefined, TemplateError, nodes
from jinja2.sandbox import SandboxedEnvironment

MAX_TEMPLATE = 100_000  # characters of template
MAX_OUTPUT = 1_000_000  # characters rendered
ROOTS = ("params", "nodes", "item", "index")
BUILTINS = {"range", "dict", "lipsum", "cycler", "joiner", "namespace", "loop", "true", "false", "none",
            "True", "False", "None", "today", "now"}
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _json(value, indent: int | None = None) -> str:
    return json.dumps(value, ensure_ascii=False, indent=indent, default=str)


def _clock(tz: str | None) -> datetime:
    try:
        zone = ZoneInfo(tz) if tz else timezone.utc
    except Exception:  # noqa: BLE001
        raise ValueError(f"unknown time zone {tz!r}") from None
    return datetime.now(zone)


def _today(fmt: str = "%Y-%m-%d", tz: str | None = None) -> str:
    return _clock(tz).strftime(fmt)


def _now(tz: str | None = None) -> str:
    return _clock(tz).isoformat(timespec="seconds")


def _env() -> SandboxedEnvironment:
    env = SandboxedEnvironment(undefined=ChainableUndefined, autoescape=False, keep_trailing_newline=True,
                               trim_blocks=True, lstrip_blocks=True)
    env.filters["json"] = _json
    env.filters["tojson"] = _json  # Jinja's own HTML-escapes <, > and &: wrong for prompts
    env.globals.update(today=_today, now=_now)
    return env


ENV = _env()


class TemplateFailed(ValueError):
    pass


def render(template: str, context: dict) -> str:
    if len(template) > MAX_TEMPLATE:
        raise TemplateFailed(f"template longer than {MAX_TEMPLATE} characters")
    try:
        out = ENV.from_string(template).render(**context)
    except TemplateError as e:
        raise TemplateFailed(_message(e)) from e
    except Exception as e:  # noqa: BLE001  (errors raised by filters on bad data)
        raise TemplateFailed(f"{type(e).__name__}: {e}") from e
    if len(out) > MAX_OUTPUT:
        raise TemplateFailed(f"rendered text longer than {MAX_OUTPUT} characters")
    return out


def _message(e: TemplateError) -> str:
    line = getattr(e, "lineno", None)
    return f"{e.message or type(e).__name__}" + (f" (line {line})" if line else "")


# --------------------------------------------------------------------------- checking
@dataclass
class Reference:
    root: str
    expression: str  # the JMESPath equivalent, e.g. nodes.search.outputs.hits[0]
    line: int


def _part(name) -> str:
    if isinstance(name, int):
        return f"[{name}]"
    return f".{name}" if _IDENT.match(str(name)) else '."' + str(name).replace('"', '\\"') + '"'


def _chain(node) -> tuple[str, list] | None:
    """Name.attr[0]["key"] → (root, parts), or None when it is not a plain path."""
    parts: list = []
    while True:
        if isinstance(node, nodes.Getattr):
            parts.append(node.attr)
            node = node.node
        elif isinstance(node, nodes.Getitem) and isinstance(node.arg, nodes.Const) \
                and isinstance(node.arg.value, (str, int)):
            parts.append(node.arg.value)
            node = node.node
        elif isinstance(node, nodes.Name):
            return node.name, list(reversed(parts))
        else:
            return None


def check(template: str) -> tuple[str | None, list[Reference], set[str]]:
    """Parse a template: (syntax error or None, the context paths it reads, unknown root names)."""
    if len(template) > MAX_TEMPLATE:
        return f"template longer than {MAX_TEMPLATE} characters", [], set()
    try:
        ast = ENV.parse(template)
    except TemplateError as e:
        return _message(e), [], set()
    bound: set[str] = set()
    for n in ast.find_all((nodes.For, nodes.Assign, nodes.AssignBlock, nodes.Macro, nodes.CallBlock)):
        targets = [n.target] if isinstance(n, (nodes.For, nodes.Assign, nodes.AssignBlock)) else n.args
        for t in targets:
            for name in t.find_all(nodes.Name) if not isinstance(t, nodes.Name) else [t]:
                bound.add(name.name)
        if isinstance(n, nodes.Macro):
            bound.add(n.name)
    refs: list[Reference] = []
    unknown: set[str] = set()

    def visit(node, called: bool = False) -> None:
        c = _chain(node) if isinstance(node, (nodes.Getattr, nodes.Getitem, nodes.Name)) else None
        if c is not None:
            root, parts = c
            if called and parts:  # x.items(): a method, not a field
                parts = parts[:-1]
            if root in ROOTS:
                refs.append(Reference(root, root + "".join(_part(p) for p in parts), node.lineno))
            elif root not in bound and root not in BUILTINS and not (called and not parts):
                unknown.add(root)
            if isinstance(node, nodes.Getitem):  # walk computed indexes
                visit(node.arg)
            return
        for child in node.iter_child_nodes():
            visit(child, called=isinstance(node, nodes.Call) and child is node.node)

    visit(ast)
    return None, refs, unknown
