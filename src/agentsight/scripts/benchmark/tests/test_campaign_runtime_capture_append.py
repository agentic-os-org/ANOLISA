"""Runtime-log capture must drain lines appended while the snapshot is read."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "campaign"))

import campaign_runtime


def capture_with_concurrent_append(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    appended: bytes,
) -> tuple[bool | None, list[str], bytes]:
    source = tmp_path / "agentsight.log"
    destination = tmp_path / "captured.log"
    source.write_bytes(b"startup\n")
    cursor = campaign_runtime.log_position(source)
    with source.open("ab") as handle:
        handle.write(b"healthy measured interval\n")

    original_open = Path.open

    class AppendingReader:
        def __init__(self, handle: object) -> None:
            self._handle = handle
            self._appended = False

        def __getattr__(self, name: str) -> object:
            return getattr(self._handle, name)

        def __enter__(self) -> "AppendingReader":
            return self

        def __exit__(self, *_: object) -> None:
            self._handle.close()

        def read(self, size: int = -1) -> bytes:
            data = self._handle.read(size)
            if size == -1 and not self._appended:
                self._appended = True
                with original_open(source, "ab") as out:
                    out.write(appended)
            return data

    def intercepted(path: Path, mode: str = "r", *args: object, **kwargs: object):
        handle = original_open(path, mode, *args, **kwargs)
        if path == source and mode == "rb":
            return AppendingReader(handle)
        return handle

    monkeypatch.setattr(Path, "open", intercepted)
    try:
        clean, errors = campaign_runtime.capture_runtime_log(
            source, cursor, destination
        )
    finally:
        monkeypatch.undo()
    return clean, errors, destination.read_bytes()


def test_panic_appended_during_capture_is_classified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean, errors, captured = capture_with_concurrent_append(
        tmp_path, monkeypatch, b"worker panicked at storage write\n"
    )

    assert clean is False
    assert errors == ["panic"]
    assert b"worker panicked at storage write" in captured


def test_benign_append_during_capture_stays_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean, errors, captured = capture_with_concurrent_append(
        tmp_path, monkeypatch, b"healthy tail line\n"
    )

    assert clean is True
    assert errors == []
    assert captured.endswith(b"healthy tail line\n")


@pytest.mark.parametrize("offset_start", [0])
def test_integer_offset_capture_marks_appended_interval_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offset_start: int
) -> None:
    source = tmp_path / "agentsight.log"
    destination = tmp_path / "captured.log"
    source.write_bytes(b"startup\n")
    original_open = Path.open

    class AppendingReader:
        def __init__(self, handle: object) -> None:
            self._handle = handle
            self._appended = False

        def __getattr__(self, name: str) -> object:
            return getattr(self._handle, name)

        def __enter__(self) -> "AppendingReader":
            return self

        def __exit__(self, *_: object) -> None:
            self._handle.close()

        def read(self, size: int = -1) -> bytes:
            data = self._handle.read(size)
            if size == -1 and not self._appended:
                self._appended = True
                with original_open(source, "ab") as out:
                    out.write(b"worker panicked at storage write\n")
            return data

    def intercepted(path: Path, mode: str = "r", *args: object, **kwargs: object):
        handle = original_open(path, mode, *args, **kwargs)
        if path == source and mode == "rb":
            return AppendingReader(handle)
        return handle

    monkeypatch.setattr(Path, "open", intercepted)
    try:
        clean, errors = campaign_runtime.capture_runtime_log(
            source, offset_start, destination
        )
    finally:
        monkeypatch.undo()

    # Without a tail anchor the growth cannot be attributed to this interval:
    # it is left incomplete instead of certifying the old bytes as clean.
    assert clean is None
    assert errors == []


def test_continuously_growing_log_is_incomplete_without_prefix_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "agentsight.log"
    destination = tmp_path / "captured.log"
    source.write_bytes(b"startup\n")
    cursor = campaign_runtime.log_position(source)
    with source.open("ab") as handle:
        handle.write(b"healthy measured interval\n")

    original_open = Path.open

    class GrowingReader:
        def __init__(self, handle: object) -> None:
            self._handle = handle
            self._appends = 0

        def __getattr__(self, name: str) -> object:
            return getattr(self._handle, name)

        def __enter__(self) -> "GrowingReader":
            return self

        def __exit__(self, *_: object) -> None:
            self._handle.close()

        def read(self, size: int = -1) -> bytes:
            data = self._handle.read(size)
            if size == -1 and self._appends < 5:
                self._appends += 1
                with original_open(source, "ab") as out:
                    out.write(f"grow {self._appends}\n".encode())
            return data

    def intercepted(path: Path, mode: str = "r", *args: object, **kwargs: object):
        handle = original_open(path, mode, *args, **kwargs)
        if path == source and mode == "rb":
            return GrowingReader(handle)
        return handle

    monkeypatch.setattr(Path, "open", intercepted)
    try:
        clean, errors = campaign_runtime.capture_runtime_log(
            source, cursor, destination
        )
    finally:
        monkeypatch.undo()

    assert clean is None
    assert errors == []
    assert b"startup" not in destination.read_bytes()
