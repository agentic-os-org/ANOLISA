"""Minimal AgentScope stand-ins for packaged QwenPaw tests."""

from contextlib import AbstractContextManager
from copy import deepcopy
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


class Response:
    def __init__(self, **values: object) -> None:
        self.values = values
        self.__dict__.update(values)

    def model_dump(self, **_: object) -> dict:
        return deepcopy(self.values)

    @classmethod
    def model_validate(cls, values: dict) -> "Response":
        return cls(**values)


def native_modules() -> AbstractContextManager:
    modules = {}
    for name, values in {
        "agentscope": {},
        "agentscope.middleware": {"MiddlewareBase": object},
        "agentscope.tool": {"ToolResponse": Response, "ToolChunk": type("Chunk", (), {})},
        "agentscope.message": {
            "TextBlock": dict,
            "ToolResultState": SimpleNamespace(DENIED="denied"),
        },
    }.items():
        modules[name] = ModuleType(name)
        modules[name].__dict__.update(values)
    return patch.dict(sys.modules, modules)
