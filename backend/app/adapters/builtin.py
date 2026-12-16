"""Built-in services (human approval…): run by the engine itself, never called over HTTP."""
from __future__ import annotations

from typing import ClassVar

from pydantic import BaseModel

from .base import Adapter, AdapterError, InvokeResult, register


class BuiltinConfig(BaseModel):
    name: str


@register
class BuiltinAdapter(Adapter):
    kind: ClassVar[str] = "builtin"
    config_model: ClassVar[type[BaseModel]] = BuiltinConfig

    async def describe(self) -> dict:
        from ..approvals import BUILTINS

        return BUILTINS[self.config.name]

    async def health(self) -> bool:
        return True

    async def invoke(self, inputs: dict, config: dict, context: dict) -> InvokeResult:
        raise AdapterError(f"the built-in '{self.config.name}' node runs inside a workflow only", code="not_supported")
