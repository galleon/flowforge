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
    tags: list[str] = Field(default_factory=list)

    @field_validator("input_schema", "output_schema", "config_schema")
    @classmethod
    def _valid_schema(cls, v: dict | None, info):
        return v if v is None else check_object_schema(v, info.field_name)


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


def secret_fields(config_schema: dict | None) -> set[str]:
    """Top-level config properties flagged as secrets (x-secret or format=password)."""
    if not config_schema:
        return set()
    out = set()
    for k, prop in (config_schema.get("properties") or {}).items():
        if isinstance(prop, dict) and (prop.get("x-secret") or prop.get("format") == "password"):
            out.add(k)
    return out
