"""Bootstrap historical hook commands; reusable runtime code is host-independent."""

import importlib.util
import io
import json
import sys
from pathlib import Path

# Extensions carry a compact adapter tree; full installations use siblings.
_here = Path(__file__).resolve().parent
_adapter_root = _here / "adapters"
if not _adapter_root.is_dir():
    _adapter_root = _here.parent.parent
sys.path.insert(0, str(_adapter_root))

from hook_runtime import run_hook
from hook_utils import skip, warn

_HOST_IDENTIFIER_FIELDS = (
    "session_id",
    "tool_use_id",
    "tool_call_id",
    "toolCallId",
)


def _coerce_identifier(value: object) -> str:
    """Keep scalar identifiers distinct while dropping unusable containers."""
    if isinstance(value, str):
        return value
    if value is None or isinstance(value, (dict, list, bool)):
        return ""
    return str(value)


def _normalize_payload_identifiers(payload: object) -> tuple[object, bool]:
    if not isinstance(payload, dict):
        return payload, False
    changed = False
    for field in _HOST_IDENTIFIER_FIELDS:
        if field in payload and not isinstance(payload[field], str):
            payload[field] = _coerce_identifier(payload[field])
            changed = True
    return payload, changed


class _NormalizingStdin(io.TextIOBase):
    """Normalize host identifiers lazily, only if a hook actually reads stdin."""

    def __init__(self, stream: object) -> None:
        self._stream = stream
        self._buffer: io.StringIO | None = None

    def _load(self) -> io.StringIO:
        if self._buffer is None:
            raw = self._stream.read()
            try:
                payload = json.loads(raw)
            except (json.JSONDecodeError, EOFError, ValueError):
                pass
            else:
                normalized, changed = _normalize_payload_identifiers(payload)
                if changed:
                    raw = json.dumps(normalized, ensure_ascii=False)
            self._buffer = io.StringIO(raw)
        return self._buffer

    def read(self, size: int = -1) -> str:
        return self._load().read(size)

    def readline(self, size: int = -1) -> str:
        return self._load().readline(size)

    def readlines(self, hint: int = -1) -> list[str]:
        return self._load().readlines(hint)

    def __iter__(self):
        return iter(self._load())


def main(operation: str) -> None:
    try:
        # Only detached plugins place shared hooks under <plugin>/hooks/shared.
        # An extension's <extension>/hooks must never probe its parent's adapter.
        if _here.name == "shared" and _here.parent.name == "hooks":
            spec = importlib.util.spec_from_file_location(
                "tokenless_local_adapter", _here.parent.parent / "hook_adapter.py"
            )
            adapter = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(adapter)
            agent_id = adapter.AGENT_ID
        else:
            from hook_dispatch import load_adapter, resolve_agent_id

            agent_id = resolve_agent_id()
            adapter = load_adapter(agent_id)
    except Exception as error:
        warn(f"Hook adapter unavailable: {error}. Passing through unchanged.")
        skip()
    original_stdin = sys.stdin
    try:
        sys.stdin = _NormalizingStdin(original_stdin)
        run_hook(operation, adapter, agent_id)
    except Exception as error:
        warn(
            "Hook execution failed "
            f"({type(error).__name__}: {error}). Passing through unchanged."
        )
        skip()
    finally:
        sys.stdin = original_stdin
