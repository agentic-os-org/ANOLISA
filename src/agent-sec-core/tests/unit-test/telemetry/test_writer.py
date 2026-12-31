"""Unit tests for telemetry writer."""

# ruff: noqa: I001

import errno
import json
import logging
import os
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock

import agent_sec_cli.telemetry as telemetry
import pytest
from agent_sec_cli.security_events.schema import SecurityEvent
from agent_sec_cli.telemetry import writer as telemetry_writer
from agent_sec_cli.telemetry.config import telemetry_log_path_exists
from agent_sec_cli.telemetry.writer import (
    TelemetryWriter,
    get_writer,
    record_security_event_telemetry,
)


@dataclass
class _TelemetryCtx:
    agent_name: str | None = None


@pytest.fixture(autouse=True)
def _allow_l1_telemetry(monkeypatch) -> None:
    monkeypatch.setattr(telemetry_writer, "is_l1_telemetry_allowed", lambda: True)


def _event() -> SecurityEvent:
    return SecurityEvent(
        event_id="event-1",
        event_type="pii_scan",
        category="pii_scan",
        result="succeeded",
        timestamp="2026-06-15T12:00:00+00:00",
        trace_id="trace-1",
        details={
            "request": {"source": "manual"},
            "result": {"verdict": "deny", "summary": {"total": 1}, "elapsed_ms": 3},
        },
    )


def test_telemetry_package_exports_public_api() -> None:
    assert telemetry.record_security_event_telemetry is record_security_event_telemetry
    assert telemetry.__all__ == ["record_security_event_telemetry"]


def test_telemetry_package_imports_in_clean_interpreter() -> None:
    probe = """
import agent_sec_cli.telemetry as telemetry

print(",".join(telemetry.__all__))
"""

    result = subprocess.run(
        [sys.executable, "-c", probe],
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout.strip() == "record_security_event_telemetry"


def test_writer_skips_missing_target_without_creating_file(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "missing" / "agent-sec-core.jsonl"
    writer = TelemetryWriter(path=path)
    log_failure = MagicMock()
    monkeypatch.setattr(telemetry_writer, "_log_telemetry_write_failure", log_failure)

    writer.write({"component.name": "agent-sec-core"})

    assert not path.exists()
    assert not path.parent.exists()
    log_failure.assert_not_called()


def test_writer_appends_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    writer = TelemetryWriter(path=path)

    writer.write({"component.name": "agent-sec-core", "seccore.event_id": "event-1"})

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {
        "component.name": "agent-sec-core",
        "seccore.event_id": "event-1",
    }
    assert not Path(f"{path}.lock").exists()
    assert list(tmp_path.glob("agent-sec-core.jsonl.*")) == []


def test_writer_handles_short_os_writes(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    writer = TelemetryWriter(path=path)
    original_write = telemetry_writer.os.write
    write_calls: list[bytes] = []

    def short_write(fd: int, payload: bytes) -> int:
        write_calls.append(payload)
        if len(payload) > 1:
            return original_write(fd, payload[: len(payload) // 2])
        return original_write(fd, payload)

    monkeypatch.setattr(telemetry_writer.os, "write", short_write)

    writer.write({"component.name": "agent-sec-core", "seccore.event_id": "event-1"})

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(write_calls) > 1
    assert len(lines) == 1
    assert json.loads(lines[0]) == {
        "component.name": "agent-sec-core",
        "seccore.event_id": "event-1",
    }


def test_writer_retries_interrupted_os_write(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    writer = TelemetryWriter(path=path)
    original_write = telemetry_writer.os.write
    calls = 0

    def interrupt_once(fd: int, payload: bytes) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise InterruptedError
        return original_write(fd, payload)

    monkeypatch.setattr(telemetry_writer.os, "write", interrupt_once)

    writer.write({"component.name": "agent-sec-core", "seq": 1})

    assert calls == 2
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"component.name": "agent-sec-core", "seq": 1}


def test_writer_uses_short_lived_flock_on_target_fd(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    writer = TelemetryWriter(path=path)
    flock_calls: list[tuple[int, int]] = []

    def record_flock(fd: int, operation: int) -> None:
        flock_calls.append((fd, operation))

    monkeypatch.setattr(telemetry_writer.fcntl, "flock", record_flock)

    writer.write({"seq": 1})

    assert [operation for _, operation in flock_calls] == [
        telemetry_writer.fcntl.LOCK_EX | telemetry_writer.fcntl.LOCK_NB,
        telemetry_writer.fcntl.LOCK_UN,
    ]
    assert flock_calls[0][0] == flock_calls[1][0]
    assert not Path(f"{path}.lock").exists()


def test_writer_skips_and_logs_when_target_flock_is_busy(
    monkeypatch, tmp_path: Path, caplog
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    writer = TelemetryWriter(path=path)
    log_failure = MagicMock()
    monkeypatch.setattr(telemetry_writer, "_log_telemetry_write_failure", log_failure)
    caplog.set_level(logging.WARNING, logger="agent_sec_cli.telemetry.writer")

    def busy_flock(fd: int, operation: int) -> None:
        if operation & telemetry_writer.fcntl.LOCK_EX:
            raise BlockingIOError

    monkeypatch.setattr(telemetry_writer.fcntl, "flock", busy_flock)

    writer.write(
        {
            "component.agent_name": "cosh",
            "seccore.event_id": "event-1",
            "seccore.event_type": "code_scan",
            "seccore.category": "code_scan",
        }
    )

    assert path.read_text(encoding="utf-8") == ""
    log_failure.assert_not_called()
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.message == "telemetry JSONL write skipped"
    assert record.data == {
        "reason": "target_flock_busy",
        "path": str(path),
        "event_type": "code_scan",
        "category": "code_scan",
        "agent_name": "cosh",
    }


def test_writer_skips_when_process_lock_is_busy(tmp_path: Path) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    writer = TelemetryWriter(path=path)

    writer._lock.acquire()
    try:
        writer.write({"seq": 1})
    finally:
        writer._lock.release()

    assert path.read_text(encoding="utf-8") == ""


def test_writer_reopens_target_path_after_rename_rotation(tmp_path: Path) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    rotated_path = tmp_path / "agent-sec-core.jsonl.rotated"
    path.write_text("", encoding="utf-8")
    writer = TelemetryWriter(path=path)

    writer.write({"seq": 1})
    path.rename(rotated_path)
    path.write_text("", encoding="utf-8")
    writer.write({"seq": 2})

    assert json.loads(rotated_path.read_text(encoding="utf-8").splitlines()[0]) == {
        "seq": 1
    }
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[0]) == {"seq": 2}


def test_writer_swallows_missing_file_race_after_exists_check(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    writer = TelemetryWriter(path=path)
    open_calls = 0

    def race_open(file_path: Path, flags: int) -> int:
        nonlocal open_calls
        open_calls += 1
        raise FileNotFoundError(file_path)

    monkeypatch.setattr(telemetry_writer.os, "open", race_open)

    writer.write({"seq": 1})

    assert open_calls == 1
    assert path.read_text(encoding="utf-8") == ""


def test_record_security_event_telemetry_uses_mapping_and_writer(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(path))
    monkeypatch.setattr(telemetry_writer, "_writer", None)

    record_security_event_telemetry(_event(), _TelemetryCtx())

    record = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert record["component.name"] == "agent-sec-core"
    assert "seccore.event_id" not in record
    assert record["seccore.verdict"] == "deny"
    assert record["component.agent_name"] == ""
    assert "seccore.request" not in record
    assert "seccore.summary" not in record


def test_record_security_event_telemetry_writes_ctx_agent_name(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(path))
    monkeypatch.setattr(telemetry_writer, "_writer", None)

    record_security_event_telemetry(_event(), _TelemetryCtx(agent_name="hermes"))

    record = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert record["component.agent_name"] == "hermes"


def test_record_security_event_telemetry_strips_ctx_agent_name(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(path))
    monkeypatch.setattr(telemetry_writer, "_writer", None)

    record_security_event_telemetry(_event(), _TelemetryCtx(agent_name=" cosh "))

    record = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert record["component.agent_name"] == "cosh"


def test_record_security_event_telemetry_skips_mapping_when_target_missing(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "missing.jsonl"
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(path))
    monkeypatch.setattr(telemetry_writer, "_writer", None)
    mapper = MagicMock(return_value={"component.name": "agent-sec-core"})
    monkeypatch.setattr(telemetry_writer, "build_telemetry_security_event", mapper)

    record_security_event_telemetry(_event(), _TelemetryCtx())

    mapper.assert_not_called()
    assert not path.exists()


def test_record_security_event_telemetry_checks_disabled_before_writer_or_mapping(
    monkeypatch,
) -> None:
    get_writer_mock = MagicMock()
    mapper = MagicMock(return_value={"component.name": "agent-sec-core"})
    monkeypatch.setattr(telemetry_writer, "is_l1_telemetry_allowed", lambda: False)
    monkeypatch.setattr(telemetry_writer, "get_writer", get_writer_mock)
    monkeypatch.setattr(telemetry_writer, "build_telemetry_security_event", mapper)

    record_security_event_telemetry(_event(), _TelemetryCtx())

    get_writer_mock.assert_not_called()
    mapper.assert_not_called()


def test_record_security_event_telemetry_rechecks_gate_for_every_event(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(path))
    monkeypatch.setattr(telemetry_writer, "_writer", None)
    gate = MagicMock(side_effect=[False, True])
    monkeypatch.setattr(telemetry_writer, "is_l1_telemetry_allowed", gate)

    record_security_event_telemetry(_event(), _TelemetryCtx())
    record_security_event_telemetry(_event(), _TelemetryCtx())

    assert gate.call_count == 2
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_record_security_event_telemetry_writes_common_fields_for_new_action(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(path))
    monkeypatch.setattr(telemetry_writer, "_writer", None)
    event = _event().model_copy(
        update={"event_type": "future_action", "category": "future_category"}
    )

    record_security_event_telemetry(event, _TelemetryCtx())

    record = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert record["seccore.event_type"] == "future_action"
    assert record["seccore.category"] == "future_category"
    assert "seccore.verdict" not in record
    assert "seccore.elapsed_ms" not in record


def test_record_security_event_telemetry_swallows_mapping_errors(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(path))
    monkeypatch.setattr(telemetry_writer, "_writer", None)

    def fail_mapping(event: SecurityEvent, ctx: _TelemetryCtx) -> dict[str, object]:
        raise RuntimeError("mapping failed")

    monkeypatch.setattr(
        telemetry_writer, "build_telemetry_security_event", fail_mapping
    )

    record_security_event_telemetry(_event(), _TelemetryCtx())

    assert path.read_text(encoding="utf-8") == ""


def test_get_writer_returns_singleton(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(path))
    monkeypatch.setattr(telemetry_writer, "_writer", None)

    first = get_writer()
    second = get_writer()

    assert first is second
    assert first.path == path


def test_get_writer_initializes_singleton_once_under_concurrency(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(path))
    monkeypatch.setattr(telemetry_writer, "_writer", None)
    created: list[TelemetryWriter] = []

    class SlowTelemetryWriter(TelemetryWriter):
        def __init__(self) -> None:
            time.sleep(0.01)
            super().__init__()
            created.append(self)

    monkeypatch.setattr(telemetry_writer, "TelemetryWriter", SlowTelemetryWriter)
    barrier = threading.Barrier(8)
    writers: list[TelemetryWriter] = []
    errors: list[Exception] = []

    def get_concurrent_writer() -> None:
        try:
            barrier.wait()
            writers.append(get_writer())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=get_concurrent_writer) for _ in range(barrier.parties)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(created) == 1
    assert len(writers) == barrier.parties
    assert all(writer is writers[0] for writer in writers)
    assert writers[0].path == path


def _run_bounded(
    fn,
    *args,
    timeout: float = 1.0,
) -> tuple[bool, Exception | None]:
    errors: list[Exception] = []

    def _target() -> None:
        try:
            fn(*args)
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    return not thread.is_alive(), errors[0] if errors else None


def _read_nonblocking(fd: int) -> bytes:
    try:
        return os.read(fd, 1024)
    except BlockingIOError:
        return b""


def test_exists_rejects_symlinks_and_non_regular_files(
    monkeypatch,
    tmp_path: Path,
) -> None:
    regular = tmp_path / "agent-sec-core.jsonl"
    regular.write_text("", encoding="utf-8")
    missing = tmp_path / "missing.jsonl"
    directory = tmp_path / "dir.jsonl"
    directory.mkdir()
    symlink = tmp_path / "link.jsonl"
    symlink.symlink_to(regular)
    dangling = tmp_path / "dangling.jsonl"
    dangling.symlink_to(missing)

    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(regular))
    assert TelemetryWriter(path=regular).exists() is True
    assert telemetry_log_path_exists() is True

    non_regular = [missing, directory, symlink, dangling]
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "pipe.jsonl"
        os.mkfifo(fifo, 0o600)
        non_regular.append(fifo)

    for candidate in non_regular:
        monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(candidate))
        assert TelemetryWriter(path=candidate).exists() is False
        assert telemetry_log_path_exists() is False


def test_writer_refuses_existing_symlink(
    monkeypatch,
    tmp_path: Path,
) -> None:
    target = tmp_path / "external.jsonl"
    target.write_text("seed\n", encoding="utf-8")
    target.chmod(0o644)
    link = tmp_path / "agent-sec-core.jsonl"
    link.symlink_to(target)
    log_failure = MagicMock()
    monkeypatch.setattr(
        telemetry_writer,
        "_log_telemetry_write_failure",
        log_failure,
    )

    TelemetryWriter(path=link).write({"seq": 1})

    log_failure.assert_called_once()
    exc = log_failure.call_args.args[0]
    assert isinstance(exc, OSError)
    assert exc.errno == errno.ELOOP
    assert target.read_text(encoding="utf-8") == "seed\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert link.is_symlink()


def test_writer_refuses_dangling_symlink(
    monkeypatch,
    tmp_path: Path,
) -> None:
    target = tmp_path / "missing.jsonl"
    link = tmp_path / "agent-sec-core.jsonl"
    link.symlink_to(target)
    log_failure = MagicMock()
    monkeypatch.setattr(
        telemetry_writer,
        "_log_telemetry_write_failure",
        log_failure,
    )

    TelemetryWriter(path=link).write({"seq": 1})

    log_failure.assert_called_once()
    exc = log_failure.call_args.args[0]
    assert isinstance(exc, OSError)
    assert exc.errno == errno.ELOOP
    assert not target.exists()
    assert link.is_symlink()


def test_record_telemetry_skips_symlink_target(
    monkeypatch,
    tmp_path: Path,
) -> None:
    target = tmp_path / "external.jsonl"
    target.write_text("seed\n", encoding="utf-8")
    link = tmp_path / "agent-sec-core.jsonl"
    link.symlink_to(target)
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(link))
    monkeypatch.setattr(telemetry_writer, "_writer", None)
    mapper = MagicMock(return_value={"component.name": "agent-sec-core"})
    monkeypatch.setattr(
        telemetry_writer,
        "build_telemetry_security_event",
        mapper,
    )

    record_security_event_telemetry(_event(), _TelemetryCtx())

    mapper.assert_not_called()
    assert target.read_text(encoding="utf-8") == "seed\n"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX only")
def test_writer_fails_fast_on_readerless_fifo(
    monkeypatch,
    tmp_path: Path,
) -> None:
    fifo = tmp_path / "agent-sec-core.jsonl"
    os.mkfifo(fifo, 0o600)
    log_failure = MagicMock()
    monkeypatch.setattr(
        telemetry_writer,
        "_log_telemetry_write_failure",
        log_failure,
    )
    writer = TelemetryWriter(path=fifo)

    finished, err = _run_bounded(writer.write, {"seq": 1})

    assert finished
    assert err is None
    log_failure.assert_called_once()
    exc = log_failure.call_args.args[0]
    assert isinstance(exc, OSError)
    assert exc.errno == errno.ENXIO


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX only")
def test_writer_rejects_reader_backed_fifo(
    monkeypatch,
    tmp_path: Path,
) -> None:
    fifo = tmp_path / "agent-sec-core.jsonl"
    os.mkfifo(fifo, 0o600)
    log_failure = MagicMock()
    flock_mock = MagicMock()
    monkeypatch.setattr(
        telemetry_writer,
        "_log_telemetry_write_failure",
        log_failure,
    )
    monkeypatch.setattr(telemetry_writer.fcntl, "flock", flock_mock)
    writer = TelemetryWriter(path=fifo)
    read_fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        finished, err = _run_bounded(writer.write, {"seq": 1})
        data = _read_nonblocking(read_fd)
    finally:
        os.close(read_fd)

    assert finished
    assert err is None
    log_failure.assert_called_once()
    exc = log_failure.call_args.args[0]
    assert isinstance(exc, OSError)
    assert exc.errno == errno.EINVAL
    assert "not a regular file" in str(exc)
    flock_mock.assert_not_called()
    assert data == b""


def test_record_telemetry_writes_normal_regular_file_without_warning(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(path))
    monkeypatch.setattr(telemetry_writer, "_writer", None)
    caplog.set_level(logging.WARNING, logger="agent_sec_cli.telemetry.writer")

    record_security_event_telemetry(_event(), _TelemetryCtx(agent_name="cosh"))

    assert caplog.records == []
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    written = json.loads(lines[0])
    assert written["component.agent_name"] == "cosh"
    assert written["seccore.verdict"] == "deny"


@pytest.mark.parametrize(
    ("err_no", "exc_cls"),
    [
        (errno.ENOENT, FileNotFoundError),
        (errno.ENOTDIR, NotADirectoryError),
    ],
)
def test_exists_and_record_telemetry_suppress_expected_missing_path_errors(
    monkeypatch,
    tmp_path: Path,
    caplog,
    err_no: int,
    exc_cls: type[OSError],
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(path))
    monkeypatch.setattr(telemetry_writer, "_writer", None)
    caplog.set_level(logging.WARNING, logger="agent_sec_cli.telemetry.writer")

    def fake_lstat(self: Path):
        if self == path:
            raise exc_cls(err_no, os.strerror(err_no), str(self))
        return os.lstat(self)

    monkeypatch.setattr(Path, "lstat", fake_lstat)

    assert TelemetryWriter(path=path).exists() is False
    record_security_event_telemetry(_event(), _TelemetryCtx())
    assert caplog.records == []


@pytest.mark.parametrize(
    ("err_no", "exc_cls"),
    [
        (errno.EACCES, PermissionError),
        (errno.EIO, OSError),
    ],
)
def test_record_telemetry_logs_unexpected_lstat_errors_once(
    monkeypatch,
    tmp_path: Path,
    caplog,
    err_no: int,
    exc_cls: type[OSError],
) -> None:
    path = tmp_path / "agent-sec-core.jsonl"
    monkeypatch.setenv("AGENT_SEC_TELEMETRY_LOG_PATH", str(path))
    monkeypatch.setattr(telemetry_writer, "_writer", None)
    mapper = MagicMock(return_value={"component.name": "agent-sec-core"})
    monkeypatch.setattr(
        telemetry_writer,
        "build_telemetry_security_event",
        mapper,
    )
    caplog.set_level(logging.WARNING, logger="agent_sec_cli.telemetry.writer")

    def fake_lstat(self: Path):
        if self == path:
            raise exc_cls(err_no, os.strerror(err_no), str(self))
        return os.lstat(self)

    monkeypatch.setattr(Path, "lstat", fake_lstat)

    with pytest.raises(exc_cls) as exc_info:
        TelemetryWriter(path=path).exists()
    assert exc_info.value.errno == err_no

    record_security_event_telemetry(_event(), _TelemetryCtx())

    mapper.assert_not_called()
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.message == "telemetry JSONL write failed"
    assert record.data["error_type"] == exc_cls.__name__
    assert os.strerror(err_no) in record.data["error"]
