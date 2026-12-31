# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Offline regression tests for _common log file locking, lifecycle, and path guards."""

from __future__ import annotations

import builtins
import errno
import io
import os
import re
import sys
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import _common  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_log_sink():
    _common.detach_log_file()
    try:
        yield
    finally:
        _common.detach_log_file()


def _assert_fd_closed(fd: int) -> None:
    with pytest.raises(OSError) as exc_info:
        os.fstat(fd)
    assert exc_info.value.errno == errno.EBADF


class _GuardedSink:
    """File sink wrapper detecting post-close writes, overlap, or banner failures."""

    def __init__(self, inner: io.TextIOBase, *, fail_write: BaseException | None = None) -> None:
        self._inner, self.fd, self._fail_write = inner, inner.fileno(), fail_write
        self.closed, self.write_after_close, self.concurrent_calls = False, 0, 0
        self._active, self._guard = 0, threading.Lock()
        self.write_entered, self.release_write = threading.Event(), threading.Event()
        self.pause_next_write = False

    def write(self, data: str) -> int:
        with self._guard:
            self._active += 1
            self.concurrent_calls += int(self._active > 1)
            if self.closed:
                self.write_after_close += 1
                self._active -= 1
                raise ValueError("I/O operation on closed file")
            should_pause = self.pause_next_write
            self.pause_next_write = False
        try:
            if should_pause:
                self.write_entered.set()
                self.release_write.wait(timeout=5.0)
            if self._fail_write is not None:
                raise self._fail_write
            return self._inner.write(data)
        finally:
            with self._guard:
                self._active -= 1

    def flush(self) -> None:
        if not self.closed:
            self._inner.flush()

    def close(self) -> None:
        with self._guard:
            self._active += 1
            self.concurrent_calls += int(self._active > 1)
        try:
            self.closed = True
            self._inner.close()
        finally:
            with self._guard:
                self._active -= 1


def test_attach_and_detach_serialize_with_log_lock(tmp_path: Path) -> None:
    log1, log2 = tmp_path / "run1.log", tmp_path / "run2.log"
    _common.attach_log_file(str(log1))

    detach_done = threading.Event()
    with _common._log_lock:
        t_detach = threading.Thread(target=lambda: (_common.detach_log_file(), detach_done.set()))
        t_detach.start()
        assert not detach_done.wait(timeout=0.15)
        assert _common._log_file is not None
    t_detach.join(timeout=5.0)
    assert detach_done.is_set() and _common._log_file is None

    _common.attach_log_file(str(log1))
    attach_done = threading.Event()
    with _common._log_lock:
        t_attach = threading.Thread(
            target=lambda: (_common.attach_log_file(str(log2)), attach_done.set())
        )
        t_attach.start()
        assert not attach_done.wait(timeout=0.15)
    t_attach.join(timeout=5.0)
    assert attach_done.is_set() and _common._log_file is not None


def test_log_never_races_closed_sink_during_concurrent_detach(tmp_path: Path) -> None:
    log_path = tmp_path / "race.log"
    guarded = _GuardedSink(open(log_path, "a", buffering=1, encoding="utf-8"))
    guarded.pause_next_write = True
    _common._log_file = guarded
    errors: list[BaseException] = []

    def run_log() -> None:
        try:
            _common.log("in-flight-line")
        except BaseException as exc:
            errors.append(exc)

    t_log = threading.Thread(target=run_log)
    t_log.start()
    assert guarded.write_entered.wait(timeout=5.0)

    detach_done = threading.Event()
    t_detach = threading.Thread(target=lambda: (_common.detach_log_file(), detach_done.set()))
    t_detach.start()
    assert not detach_done.wait(timeout=0.15) and not guarded.closed

    guarded.release_write.set()
    t_log.join(timeout=5.0)
    t_detach.join(timeout=5.0)

    assert errors == [] and detach_done.is_set() and guarded.closed
    assert guarded.write_after_close == 0 and guarded.concurrent_calls == 0
    _assert_fd_closed(guarded.fd)
    content = log_path.read_text(encoding="utf-8")
    assert content.index("in-flight-line") < content.index("=== batch.log closed at ")


def test_concurrent_log_and_rotation_stress_drops_zero_lines(tmp_path: Path) -> None:
    n_workers, per_worker = 4, 80
    log_files = [tmp_path / f"rot_{i}.log" for i in range(8)]
    _common.attach_log_file(str(log_files[0]))
    start, stop_rotating = threading.Barrier(n_workers + 1), threading.Event()
    errors: list[BaseException] = []

    def writer(wid: int) -> None:
        try:
            start.wait(timeout=5.0)
            for seq in range(per_worker):
                _common.log(f"W{wid:02d}-SEQ{seq:03d}")
        except BaseException as exc:
            errors.append(exc)

    def rotator() -> None:
        try:
            start.wait(timeout=5.0)
            idx = 1
            while not stop_rotating.is_set():
                _common.attach_log_file(str(log_files[idx % len(log_files)]))
                idx += 1
        except BaseException as exc:
            errors.append(exc)

    workers = [threading.Thread(target=writer, args=(i,)) for i in range(n_workers)]
    t_rot = threading.Thread(target=rotator)
    for w in workers:
        w.start()
    t_rot.start()
    for w in workers:
        w.join(timeout=15.0)
    stop_rotating.set()
    t_rot.join(timeout=5.0)
    _common.detach_log_file()

    assert errors == []
    pattern = re.compile(r"W(\d{2})-SEQ(\d{3})")
    seen = [
        (int(m.group(1)), int(m.group(2)))
        for p in log_files if p.exists()
        for line in p.read_text(encoding="utf-8").splitlines()
        if (m := pattern.search(line))
    ]
    expected = {(w, s) for w in range(n_workers) for s in range(per_worker)}
    assert len(seen) == len(expected) and set(seen) == expected


@pytest.mark.parametrize(
    "exc_factory, should_propagate",
    [(lambda: OSError("disk full"), False), (lambda: KeyboardInterrupt("banner interrupted"), True)],
    ids=["oserror", "keyboard-interrupt"],
)
def test_attach_banner_write_failure_closes_opened_fd_without_leaking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc_factory,
    should_propagate: bool,
) -> None:
    log_path = tmp_path / "banner_fail.log"
    created: list[_GuardedSink] = []
    real_open, real_fdopen = builtins.open, os.fdopen

    def wrap_open(file, *args, **kwargs):
        f = real_open(file, *args, **kwargs)
        if Path(str(file)) == log_path:
            wrapped = _GuardedSink(f, fail_write=exc_factory())
            created.append(wrapped)
            return wrapped
        return f

    def wrap_fdopen(fd, *args, **kwargs):
        wrapped = _GuardedSink(real_fdopen(fd, *args, **kwargs), fail_write=exc_factory())
        created.append(wrapped)
        return wrapped

    monkeypatch.setattr(builtins, "open", wrap_open)
    monkeypatch.setattr(_common.os, "fdopen", wrap_fdopen)
    try:
        if should_propagate:
            with pytest.raises(KeyboardInterrupt, match="banner interrupted"):
                _common.attach_log_file(str(log_path))
        else:
            _common.attach_log_file(str(log_path))
            assert "disk full" in capsys.readouterr().out
        assert len(created) == 1 and created[0].closed is True
        _assert_fd_closed(created[0].fd)
        assert _common._log_file is None
    finally:
        for sink in created:
            if not sink.closed:
                sink.close()


def test_detach_closes_fd_even_when_close_banner_write_fails(tmp_path: Path) -> None:
    guarded = _GuardedSink(
        open(tmp_path / "close_fail.log", "a", buffering=1, encoding="utf-8"),
        fail_write=OSError("broken pipe"),
    )
    _common._log_file = guarded
    try:
        _common.detach_log_file()
        assert guarded.closed is True and _common._log_file is None
        _assert_fd_closed(guarded.fd)
    finally:
        if not guarded.closed:
            guarded.close()


def test_attach_log_file_rejects_control_chars_directories_and_symlinks(tmp_path: Path) -> None:
    active_log = tmp_path / "active.log"
    _common.attach_log_file(str(active_log))
    active_sink = _common._log_file

    victim = tmp_path / "victim.txt"
    victim.write_text("do not touch\n", encoding="utf-8")
    existing_dir = tmp_path / "existing_dir"
    existing_dir.mkdir()
    blocker = tmp_path / "blocker_file"
    blocker.write_text("regular file\n", encoding="utf-8")

    bad_paths: list[object] = [
        "", "   ", None,
        str(tmp_path / "bad\n.log"), str(tmp_path / "bad\r.log"),
        str(tmp_path / "bad\t.log"), str(tmp_path / "bad\x00.log"),
        str(tmp_path / "bad\x85.log"),
        existing_dir, f"{tmp_path / 'never_created_dir'}{os.sep}", ".", "..",
        blocker / "sub" / "batch.log",
    ]
    dangling_target = tmp_path / "ghost_dir" / "target.log"
    try:
        for name, dst in (
            ("link_victim.log", victim),
            ("dangling.log", dangling_target),
            ("link_dir.log", existing_dir),
        ):
            link = tmp_path / name
            link.symlink_to(dst)
            bad_paths.append(link)
    except (OSError, NotImplementedError):
        pass
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "pipe.log"
        os.mkfifo(fifo)
        bad_paths.append(fifo)

    for bad in bad_paths:
        with pytest.raises(ValueError):
            _common.attach_log_file(bad)  # type: ignore[arg-type]

    assert _common._log_file is active_sink
    _common.log("still-attached-after-rejections")
    _common.detach_log_file()
    assert "still-attached-after-rejections" in active_log.read_text(encoding="utf-8")
    assert victim.read_text(encoding="utf-8") == "do not touch\n"
    assert not (tmp_path / "never_created_dir").exists()
    assert not dangling_target.parent.exists()
    for name in ("bad\n.log", "bad\r.log", "bad\t.log", "bad\x85.log"):
        assert not (tmp_path / name).exists()


def test_attach_log_file_expands_tilde_and_rejects_unavailable_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    _common.attach_log_file("~/logs/batch.log")
    _common.log("expanded-home-line")
    _common.detach_log_file()
    assert "expanded-home-line" in (home / "logs" / "batch.log").read_text(encoding="utf-8")
    assert not (work / "~").exists()

    _common.attach_log_file("./~/anchored.log")
    _common.log("anchored-tilde-line")
    _common.detach_log_file()
    assert "anchored-tilde-line" in (work / "~" / "anchored.log").read_text(encoding="utf-8")

    monkeypatch.setenv("HOME", "   ")
    monkeypatch.setenv("USERPROFILE", "   ")
    with pytest.raises(ValueError, match="home directory is unavailable"):
        _common.attach_log_file("~/logs/blocked.log")
