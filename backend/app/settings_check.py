"""Checks of the settings a run uses: parameters, per-node config overrides and secrets.

Used when saving an instance (to show what is missing) and when starting a run (to refuse a run
that would fail on its first node for want of a value).
"""
from __future__ import annotations

from dataclasses import dataclass

from .contract import secret_fields, validate_instance
from .workflow import Graph, ServiceInfo


@dataclass
class SettingIssue:
    level: str  # "error" | "warning"
    message: str
    node_id: str | None = None
    field: str | None = None  # "params", "config.<name>", "secrets.<name>"
    hard: bool = False  # never acceptable (refused when saving), as opposed to "not set yet"

    def to_dict(self) -> dict:
        return {"level": self.level, "message": self.message, "node_id": self.node_id, "field": self.field}


def check_settings(graph: Graph, services: dict, params: dict, config: dict[str, dict],
                   secrets: dict[str, set[str]], *, version: int, params_required: bool) -> list[SettingIssue]:
    """`services` maps service ids to ServiceInfo; `secrets` lists the secret fields that have a value."""
    issues: list[SettingIssue] = []
    for err in validate_instance(graph.params_schema, params):
        missing = "required property" in err
        err = err.removeprefix("(root): ")
        issues.append(SettingIssue("error" if params_required or not missing else "warning",
                                   f"parameters {err}" + ("" if params_required or not missing else " (can be given when starting a run)"),
                                   field="params", hard=not missing))

    node_ids = {n.id for n in graph.nodes}
    for nid in sorted((set(config) | set(secrets)) - node_ids):
        if config.get(nid) or secrets.get(nid):
            issues.append(SettingIssue("warning", f"node '{nid}' is not in v{version}: its settings are ignored", nid))

    for n in graph.nodes:
        info: ServiceInfo | None = services.get(n.service_id)
        if info is None:
            issues.append(SettingIssue("error", f"service of node '{n.id}' is not registered", n.id))
            continue
        schema = info.config_schema or {}
        secret_names = secret_fields(schema)
        overrides = config.get(n.id) or {}
        have_secrets = secrets.get(n.id) or set()
        for k in sorted(set(overrides) & secret_names):
            issues.append(SettingIssue("error", f"'{k}' is a secret of {info.ref}: set it as a secret, not as config",
                                       n.id, f"config.{k}", hard=True))
        for k in sorted(have_secrets - secret_names):
            issues.append(SettingIssue("error", f"'{k}' is not a secret field of {info.ref}", n.id, f"secrets.{k}", hard=True))
        merged = {**n.config, **{k: v for k, v in overrides.items() if k not in secret_names}}
        if schema:
            relaxed = {k: v for k, v in schema.items() if k != "required"}
            for err in validate_instance(relaxed, merged):
                where, _, msg = err.partition(": ")
                issues.append(SettingIssue("error", f"config {where}: {msg}", n.id,
                                           "config" if where == "(root)" else f"config.{where.split('/')[0]}", hard=True))
        for k in schema.get("required") or []:
            if k in merged or k in have_secrets:
                continue
            if k in secret_names:
                issues.append(SettingIssue("error", f"secret '{k}' of node '{n.id}' is not set", n.id, f"secrets.{k}"))
            else:
                issues.append(SettingIssue("error", f"config '{k}' of node '{n.id}' is not set", n.id, f"config.{k}"))
    return issues


def merged_graph(graph: Graph, config: dict[str, dict]) -> Graph:
    """The graph with per-node config overrides applied (secrets are not included)."""
    g = graph.model_copy(deep=True)
    for n in g.nodes:
        if config.get(n.id):
            n.config = {**n.config, **config[n.id]}
    return g
