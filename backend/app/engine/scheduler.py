"""Graph scheduling, independent of Temporal so it can be tested on its own.

Nodes start as soon as their parents are done, so independent branches run in parallel.
A node is skipped when a parent failed (after its retries), and also when a parent was skipped,
unless its trigger is "none_failed" (then it runs, and the skipped parent's outputs are absent).
A node skips itself by raising NodeSkipped (its condition is false); that does not fail the run.
Inside a Temporal workflow this code must stay deterministic: no I/O, no clocks, no randomness,
and completions are handled in a stable order.
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

RunNode = Callable[[dict, dict], Awaitable[Any]]  # (node, context) -> outputs


STREAM_SOURCE = re.compile(r"^\s*nodes\.([a-z_][a-z0-9_]*)\.stream\s*$")


def stream_source(for_each: str | None) -> str | None:
    """`for_each: nodes.<id>.stream` consumes what node <id> emits while it runs."""
    m = STREAM_SOURCE.match(for_each or "")
    return m.group(1) if m else None


class NodeSkipped(Exception):
    """Raised by a node that decides not to run (its condition is false)."""


class NodeFailed(Exception):
    """A node failure decided in the workflow itself (bad condition, loop over a non-list…)."""


@dataclass
class GraphResult:
    status: str  # succeeded | failed | cancelled
    nodes: dict[str, str] = field(default_factory=dict)  # node id -> succeeded | failed | skipped | cancelled
    outputs: dict[str, Any] = field(default_factory=dict)  # node id -> outputs (a list for loops)
    errors: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"status": self.status, "nodes": self.nodes, "outputs": self.outputs, "errors": self.errors}


def _parents(graph: dict) -> dict[str, list[str]]:
    parents: dict[str, list[str]] = {n["id"]: [] for n in graph.get("nodes", [])}
    for e in graph.get("edges", []):
        if e["target"] in parents and e["source"] in parents:
            parents[e["target"]].append(e["source"])
    return parents


def _ancestors(parents: dict[str, list[str]], node: str) -> set[str]:
    seen: set[str] = set()
    stack = list(parents.get(node, []))
    while stack:
        p = stack.pop()
        if p not in seen:
            seen.add(p)
            stack.extend(parents.get(p, []))
    return seen


def context_for(node_id: str, parents: dict[str, list[str]], params: dict, outputs: dict[str, dict]) -> dict:
    """What a node's mappings can read: params and its ancestors' outputs."""
    ups = sorted(_ancestors(parents, node_id))
    return {"params": params, "nodes": {a: {"outputs": outputs[a]} for a in ups if a in outputs}}


def full_context(params: dict, outputs: dict[str, dict]) -> dict:
    return {"params": params, "nodes": {k: {"outputs": v} for k, v in sorted(outputs.items())}}


async def execute(graph: dict, params: dict, run_node: RunNode) -> GraphResult:
    nodes = {n["id"]: n for n in graph.get("nodes", [])}
    parents = _parents(graph)
    result = GraphResult(status="running")
    running: dict[str, asyncio.Task] = {}
    order = sorted(nodes)  # stable iteration order
    sources = {n: s for n in nodes if (s := stream_source(nodes[n].get("for_each"))) and s in parents[n]}

    def blocked(n: str) -> bool:
        if (src := sources.get(n)) and result.nodes.get(src) in ("failed", "cancelled", "skipped"):
            return True
        states = [result.nodes.get(p) for p in parents[n]]
        if any(s in ("failed", "cancelled") for s in states):
            return True
        return "skipped" in states and nodes[n].get("trigger", "all_succeeded") != "none_failed"

    def ready(n: str) -> bool:
        # A stream consumer starts as soon as its source has started.
        return all(result.nodes.get(p) in ("succeeded", "skipped") or (p == sources.get(n) and p in running)
                   for p in parents[n])

    def settle_blocked() -> None:
        changed = True
        while changed:
            changed = False
            for n in order:
                if n in result.nodes or n in running:
                    continue
                if blocked(n):
                    result.nodes[n] = "skipped"
                    changed = True

    try:
        while True:
            settle_blocked()
            started = True
            while started:  # starting a stream source can make its consumers ready
                started = False
                for n in order:
                    if n in result.nodes or n in running:
                        continue
                    if ready(n):
                        ctx = context_for(n, parents, params, result.outputs)
                        running[n] = asyncio.ensure_future(run_node(nodes[n], ctx))
                        started = True
            if not running:
                break
            await asyncio.wait(list(running.values()), return_when=asyncio.FIRST_COMPLETED)
            for n in sorted(k for k, t in running.items() if t.done()):
                task = running.pop(n)
                try:
                    out = task.result()
                    result.outputs[n] = {} if out is None else out
                    result.nodes[n] = "succeeded"
                except NodeSkipped:
                    result.nodes[n] = "skipped"
                except asyncio.CancelledError:
                    result.nodes[n] = "cancelled"
                except Exception as e:  # noqa: BLE001  (activity failures)
                    result.nodes[n] = "failed"
                    result.errors[n] = error_message(e)
    except asyncio.CancelledError:
        for t in running.values():
            t.cancel()
        await asyncio.gather(*running.values(), return_exceptions=True)
        for n in order:
            result.nodes.setdefault(n, "cancelled")
        result.status = "cancelled"
        raise RunCancelled(result) from None

    statuses = set(result.nodes.values())
    result.status = "cancelled" if "cancelled" in statuses else "failed" if "failed" in statuses else "succeeded"
    return result


class RunCancelled(Exception):
    def __init__(self, result: GraphResult):
        super().__init__("run cancelled")
        self.result = result


def error_message(e: BaseException) -> str:
    """The innermost message (Temporal wraps activity errors)."""
    while getattr(e, "cause", None) is not None:
        e = e.cause  # type: ignore[assignment]
    return getattr(e, "message", None) or str(e) or type(e).__name__


def resolve_outputs(expressions: dict[str, str], context: dict, search: Callable[[str, Any], Any]) -> tuple[dict, dict]:
    """Evaluate the workflow outputs; returns (outputs, errors)."""
    out, errors = {}, {}
    for name, expr in expressions.items():
        if not expr.strip():
            continue
        try:
            out[name] = search(expr, context)
        except Exception as e:  # noqa: BLE001
            errors[name] = str(e).splitlines()[0]
    return out, errors
