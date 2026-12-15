"""Adapters make any kind of service look like the Flowforge contract to the platform."""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, ClassVar

from pydantic import BaseModel


class AdapterError(Exception):
    def __init__(self, message: str, code: str = "adapter_error", retryable: bool = False, status: int | None = None,
                 usage: list | None = None):
        super().__init__(message)
        self.message, self.code, self.retryable, self.status = message, code, retryable, status
        self.usage = usage  # model calls made before the failure, if the service said

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "retryable": self.retryable}


@dataclass
class InvokeResult:
    status: str  # succeeded | queued | failed
    outputs: dict | None = None
    job_id: str | None = None
    error: dict | None = None
    usage: list | None = None  # model calls (see app.usage)


@dataclass
class JobState:
    job_id: str
    status: str
    progress: float | None = None
    message: str | None = None
    outputs: dict | None = None
    error: dict | None = None
    usage: list | None = None  # all the job's model calls so far


@dataclass
class StreamEvent:
    id: int | None
    event: str
    data: dict = field(default_factory=dict)


@dataclass
class ServiceTarget:
    """Everything an adapter needs to reach one registered service."""

    adapter_config: dict
    manifest: dict | None = None
    auth_token: str | None = None


class Adapter(ABC):
    kind: ClassVar[str]
    #: Pydantic model validating `adapter_config` for this adapter.
    config_model: ClassVar[type[BaseModel]]

    def __init__(self, target: ServiceTarget):
        self.target = target
        self.config = self.config_model.model_validate(target.adapter_config)

    @abstractmethod
    async def describe(self) -> dict: ...

    @abstractmethod
    async def health(self) -> bool: ...

    @abstractmethod
    async def invoke(self, inputs: dict, config: dict, context: dict) -> InvokeResult: ...

    async def get_job(self, job_id: str) -> JobState:
        raise AdapterError("this service has no jobs", code="not_supported")

    async def cancel(self, job_id: str) -> JobState:
        raise AdapterError("this service cannot be cancelled", code="not_supported")

    def stream(self, job_id: str, last_event_id: int | None = None) -> AsyncIterator[StreamEvent]:
        raise AdapterError("this service does not stream", code="not_supported")


_REGISTRY: dict[str, type[Adapter]] = {}


def register(cls: type[Adapter]) -> type[Adapter]:
    _REGISTRY[cls.kind] = cls
    return cls


def adapter_kinds() -> list[str]:
    return sorted(_REGISTRY)


def get_adapter_class(kind: str) -> type[Adapter]:
    try:
        return _REGISTRY[kind]
    except KeyError:
        raise AdapterError(f"unknown adapter {kind!r}; available: {adapter_kinds()}", code="unknown_adapter")


def build_adapter(kind: str, target: ServiceTarget) -> Adapter:
    return get_adapter_class(kind)(target)


def adapter_config_schema(kind: str) -> dict[str, Any]:
    return get_adapter_class(kind).config_model.model_json_schema()
