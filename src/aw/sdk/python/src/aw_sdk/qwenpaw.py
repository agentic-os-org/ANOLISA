"""Optional compatibility shim delegating to the anolisa-aw-sdk-qwenpaw package."""

from types import ModuleType
from typing import Any

from aw_sdk.configuration import load_adapter

__all__ = ["AfterOnlyPlugin", "QwenPawApprovalPlugin", "QwenPawPlugin", "prepare_runtime"]


def _load_optional() -> ModuleType:
    return load_adapter("qwenpaw", "QwenPaw")


def prepare_runtime() -> bool:
    """Delegate optional native path acceleration to anolisa-aw-sdk-qwenpaw."""
    return _load_optional().prepare_runtime()


def __getattr__(name: str) -> Any:
    if name in ("AfterOnlyPlugin", "QwenPawApprovalPlugin", "QwenPawPlugin"):
        return getattr(_load_optional(), name)
    raise AttributeError(name)
