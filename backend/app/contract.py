"""The service manifest (see docs/service-contract.md) and JSON Schema helpers."""
from typing import Any, Literal

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, Field, field_validator

CONTRACT_VERSION = "1"
EMPTY_OBJECT = {"type": "object", "properties": {}}


def check_object_schema(schema: dict, what: str) -> dict:
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as e:
        raise ValueError(f"{what} is not a valid JSON Schema: {e.message}") from e
    if schema.get("type") != "object":
        raise ValueError(f"{what} must have type 'object'")
    return schema


class Manifest(BaseModel):
    contract_version: Literal["1"] = CONTRACT_VERSION
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9\-_.]*$", max_length=100)
    version: str = Field(min_length=1, max_length=50)
    title: str | None = None
    description: str = ""
    mode: Literal["sync", "async", "stream"]
    input_schema: dict = Field(default_factory=lambda: dict(EMPTY_OBJECT))
    output_schema: dict = Field(default_factory=lambda: dict(EMPTY_OBJECT))
    config_schema: dict | None = None
    stream_schema: dict | None = Field(None, description="stream mode: JSON Schema of each `data` event (ctx.emit)")
    tags: list[str] = Field(default_factory=list)

    @field_validator("input_schema", "output_schema", "config_schema")
    @classmethod
    def _valid_schema(cls, v: dict | None, info):
        return v if v is None else check_object_schema(inline_refs(v), info.field_name)

    @field_validator("stream_schema")
    @classmethod
    def _valid_stream_schema(cls, v: dict | None) -> dict | None:
        if v is None:
            return v
        v = inline_refs(v)
        try:
            Draft202012Validator.check_schema(v)
        except SchemaError as e:
            raise ValueError(f"stream_schema: {e.message}") from e
        return v


def inline_refs(schema: dict, max_depth: int = 12) -> dict:
    """Replace local "$ref": "#/$defs/X" with the definition itself.

    Tools such as Pydantic put nested models in $defs; the editor and the validator need the
    full shape in place. Recursive definitions are left as a $ref past max_depth.
    """
    defs = {**(schema.get("definitions") or {}), **(schema.get("$defs") or {})}

    def walk(node: Any, depth: int) -> Any:
        if isinstance(node, list):
            return [walk(x, depth) for x in node]
        if not isinstance(node, dict):
            return node
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(("#/$defs/", "#/definitions/")) and depth < max_depth:
            target = defs.get(ref.rsplit("/", 1)[1])
            if isinstance(target, dict):
                siblings = {k: v for k, v in node.items() if k != "$ref"}
                # The definition's title names the type ("Artifact"), not this field.
                body = {k: v for k, v in target.items() if k != "title"}
                return walk({**body, **siblings}, depth + 1)
        return {k: walk(v, depth) for k, v in node.items() if k not in ("$defs", "definitions") or depth > 0}

    out = walk(schema, 0)
    if '"$ref": "#/' in __import__("json").dumps(out):  # recursive: keep the definitions
        out = {**out, "$defs": schema.get("$defs") or {}, **({"definitions": schema["definitions"]} if "definitions" in schema else {})}
    return out


# ----------------------------------------------------------------------------- files
ARTIFACT_KEY = "$artifact"


def is_artifact_schema(schema: Any) -> bool:
    """A file field: {"format": "artifact"} (possibly wrapped in anyOf with null)."""
    if not isinstance(schema, dict):
        return False
    if schema.get("format") == "artifact":
        return True
    alts = [a for a in (schema.get("anyOf") or schema.get("oneOf") or []) if isinstance(a, dict) and a.get("type") != "null"]
    return len(alts) == 1 and is_artifact_schema(alts[0])


def is_artifact_ref(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get(ARTIFACT_KEY), str)


def map_artifacts(data: Any, fn) -> Any:
    """Return a copy of `data` where every artifact reference is replaced by fn(ref)."""
    if is_artifact_ref(data):
        return fn(data)
    if isinstance(data, dict):
        return {k: map_artifacts(v, fn) for k, v in data.items()}
    if isinstance(data, list):
        return [map_artifacts(v, fn) for v in data]
    return data


def find_artifacts(data: Any) -> list[dict]:
    found: list[dict] = []
    map_artifacts(data, lambda ref: found.append(ref) or ref)
    return found


def validate_instance(schema: dict | None, data: Any) -> list[str]:
    """Return a list of human-readable validation errors (empty if valid)."""
    if not schema:
        return []
    v = Draft202012Validator(schema, format_checker=FormatChecker())
    errors = []
    for e in sorted(v.iter_errors(data), key=lambda e: list(e.path)):
        where = "/".join(str(p) for p in e.path) or "(root)"
        errors.append(f"{where}: {e.message}")
    return errors


FROM_CONFIG = "x-schema-from-config"


def node_output_schema(output_schema: dict | None, config: dict | None) -> dict:
    """The outputs of one node: an output property marked {"x-schema-from-config": "<field>"} takes
    the JSON Schema given in that config field (e.g. an LLM node's structured output)."""
    output_schema = output_schema or {}
    props = output_schema.get("properties")
    if not isinstance(props, dict):
        return output_schema
    changed = {}
    for name, p in props.items():
        field = p.get(FROM_CONFIG) if isinstance(p, dict) else None
        value = (config or {}).get(field) if field else None
        if isinstance(value, dict) and value:
            changed[name] = {**value, FROM_CONFIG: field}
    return {**output_schema, "properties": {**props, **changed}} if changed else output_schema


def schema_fields_from_config(output_schema: dict | None) -> set[str]:
    props = (output_schema or {}).get("properties") or {}
    return {p[FROM_CONFIG] for p in props.values() if isinstance(p, dict) and isinstance(p.get(FROM_CONFIG), str)}


def secret_fields(config_schema: dict | None) -> set[str]:
    """Top-level config properties flagged as secrets (x-secret or format=password)."""
    if not config_schema:
        return set()
    out = set()
    for k, prop in (config_schema.get("properties") or {}).items():
        alts = [prop, *(prop.get("anyOf") or prop.get("oneOf") or [])] if isinstance(prop, dict) else []
        if any(isinstance(p, dict) and (p.get("x-secret") or p.get("format") == "password") for p in alts):
            out.add(k)  # also Optional[SecretStr]: anyOf [{format: password}, null]
    return out
