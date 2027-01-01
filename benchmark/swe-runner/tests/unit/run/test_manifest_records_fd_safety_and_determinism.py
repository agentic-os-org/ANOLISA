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

"""Offline regression tests for FD safety, TOCTOU inode checks, and determinism."""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

import pytest

from swe_runner.run.io import manifest_records as records


def _unblock_fifo_reader(fifo: Path) -> None:
    """Open and close the write end of a FIFO so any blocked reader exits cleanly."""
    try:
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        return
    os.close(fd)


def _run_with_fifo_timeout(fn, fifo: Path, *, timeout: float = 1.5) -> tuple[bool, object, BaseException | None]:
    result: dict[str, object] = {}
    error: list[BaseException] = []

    def target() -> None:
        try:
            result["value"] = fn()
        except BaseException as exc:  # pragma: no cover - captured for assertion
            error.append(exc)

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(timeout=timeout)
    timed_out = worker.is_alive()
    if timed_out:
        _unblock_fifo_reader(fifo)
        worker.join(timeout=1.0)
    return timed_out, result.get("value"), (error[0] if error else None)


def test_file_digest_rejects_fifo_toctou_without_blocking(tmp_path: Path) -> None:
    regular = tmp_path / "regular.bin"
    regular.write_bytes(b"seed")
    regular_stat = regular.lstat()
    fifo = tmp_path / "race.fifo"
    os.mkfifo(fifo)

    with patch.object(records, "_regular_file_stat", return_value=regular_stat):
        timed_out, _value, exc = _run_with_fifo_timeout(
            lambda: records._file_digest_and_size(fifo),
            fifo,
        )

    assert not timed_out, "_file_digest_and_size blocked indefinitely on a FIFO after TOCTOU swap"
    assert isinstance(exc, OSError)
    assert "not a regular file" in str(exc)


def test_redacted_json_file_rejects_fifo_toctou_without_blocking(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    regular = tmp_path / "regular.json"
    regular.write_text('{"model": "safe"}', encoding="utf-8")
    regular_stat = regular.lstat()
    fifo = tmp_path / "race.json"
    os.mkfifo(fifo)

    with patch.object(records, "_regular_file_stat", return_value=regular_stat):
        timed_out, value, exc = _run_with_fifo_timeout(
            lambda: records.redacted_json_file(fifo),
            fifo,
        )

    assert not timed_out, "redacted_json_file blocked indefinitely on a FIFO after TOCTOU swap"
    assert exc is None
    assert value is None
    assert "INPUT_MANIFEST_JSON_REDACTION_FAILED" in caplog.text


def test_file_digest_and_redacted_json_reject_symlink_swap_via_o_nofollow(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    regular = tmp_path / "regular.json"
    regular.write_text('{"model": "local"}', encoding="utf-8")
    regular_stat = regular.lstat()

    outside = tmp_path / "outside-secret.json"
    outside.write_text('{"model": "outside-secret-leak"}', encoding="utf-8")
    link = tmp_path / "swapped.json"
    link.symlink_to(outside)

    with (
        patch.object(records, "_regular_file_stat", return_value=regular_stat),
        pytest.raises(OSError, match="not a regular file"),
    ):
        records._file_digest_and_size(link)

    with patch.object(records, "_regular_file_stat", return_value=regular_stat):
        result = records.redacted_json_file(link)

    assert result is None
    assert "INPUT_MANIFEST_JSON_REDACTION_FAILED" in caplog.text
    assert "outside-secret-leak" not in caplog.text


def test_file_digest_and_redacted_json_detect_aba_inode_swap_on_opened_fd(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Simulate an A -> B -> A TOCTOU race: lstat saw inode A, open landed on
    # inode B, and by the time _same_regular_file runs the path points back to A.
    file_a = tmp_path / "a.json"
    file_a.write_text('{"model": "from-a"}', encoding="utf-8")
    file_b = tmp_path / "b.json"
    file_b.write_text('{"model": "from-b"}', encoding="utf-8")
    stat_a = file_a.lstat()
    assert stat_a.st_ino != file_b.lstat().st_ino

    with (
        patch.object(records, "_regular_file_stat", return_value=stat_a),
        patch.object(records, "_same_regular_file", return_value=True),
        pytest.raises(OSError, match="not a regular file"),
    ):
        records._file_digest_and_size(file_b)

    with (
        patch.object(records, "_regular_file_stat", return_value=stat_a),
        patch.object(records, "_same_regular_file", return_value=True),
    ):
        redacted = records.redacted_json_file(file_b)

    assert redacted is None
    assert "INPUT_MANIFEST_JSON_REDACTION_FAILED" in caplog.text
    assert "from-b" not in caplog.text


def test_redacted_json_file_enforces_bounded_size_cap_without_secret_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert hasattr(records, "_MAX_REDACTED_JSON_BYTES")
    assert records._MAX_REDACTED_JSON_BYTES >= 1024 * 1024

    cap = 64
    monkeypatch.setattr(records, "_MAX_REDACTED_JSON_BYTES", cap)

    exact = tmp_path / "exact.json"
    exact_payload = '{"model":"ok","token":"secret-exact"}'
    assert len(exact_payload.encode("utf-8")) <= cap
    exact.write_text(exact_payload, encoding="utf-8")
    assert records.redacted_json_file(exact) == {"model": "ok", "token": "<redacted>"}

    oversized = tmp_path / "oversized.json"
    oversized.write_text('{"token":"super-secret-oversized","pad":"' + ("x" * 128) + '"}', encoding="utf-8")
    assert records.redacted_json_file(oversized) is None
    assert "INPUT_MANIFEST_JSON_REDACTION_FAILED" in caplog.text
    assert "super-secret-oversized" not in caplog.text

    # Also enforce the byte cap during streaming even when initial lstat reports a small size.
    small = tmp_path / "small.json"
    small.write_text('{"ok":1}', encoding="utf-8")
    small_stat = small.lstat()
    real_oversized_stat = oversized.lstat()
    fake_small_stat = os.stat_result(
        (
            real_oversized_stat.st_mode,
            real_oversized_stat.st_ino,
            real_oversized_stat.st_dev,
            real_oversized_stat.st_nlink,
            real_oversized_stat.st_uid,
            real_oversized_stat.st_gid,
            small_stat.st_size,
            real_oversized_stat.st_atime,
            real_oversized_stat.st_mtime,
            real_oversized_stat.st_ctime,
        )
    )
    with patch.object(records, "_regular_file_stat", return_value=fake_small_stat):
        with pytest.raises(ValueError, match="exceeds"):
            records._read_bounded_regular_bytes(oversized, fake_small_stat, max_bytes=cap)
        assert records.redacted_json_file(oversized) is None


def test_unpatched_open_uses_nofollow_nonblock_and_patched_path_open_remains_compatible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "payload.json"
    target.write_text('{"model": "gpt-4", "apiKey": "sk-123"}', encoding="utf-8")

    observed_flags: list[int] = []
    real_os_open = os.open

    def spy_open(path, flags, *args, **kwargs):
        if Path(path) == target:
            observed_flags.append(flags)
        return real_os_open(path, flags, *args, **kwargs)

    with patch("swe_runner.run.io.manifest_records.os.open", side_effect=spy_open):
        digest, size = records._file_digest_and_size(target)
        redacted = records.redacted_json_file(target)

    assert size == target.stat().st_size
    assert digest == hashlib.sha256(target.read_bytes()).hexdigest()
    assert redacted == {"model": "gpt-4", "apiKey": "<redacted>"}
    assert len(observed_flags) == 2
    expected_mask = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    for flags in observed_flags:
        assert (flags & expected_mask) == expected_mask

    # Compatibility guardrail: monkeypatched Path.open still runs cleanly and closes handles.
    closed: list[bool] = []
    real_path_open = Path.open

    class _PatchedReader:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._pos = 0

        def __enter__(self) -> _PatchedReader:
            return self

        def __exit__(self, *args: object) -> None:
            closed.append(True)

        def read(self, n: int = -1) -> bytes:
            if self._pos >= len(self._data):
                return b""
            chunk = self._data[self._pos :] if n < 0 else self._data[self._pos : self._pos + n]
            self._pos += len(chunk)
            return chunk

    monkeypatch.setattr(
        Path,
        "open",
        lambda self, *a, **kw: _PatchedReader(b"patched-bytes") if self == target else real_path_open(self, *a, **kw),
    )
    assert records._file_digest_and_size(target) == (
        hashlib.sha256(b"patched-bytes").hexdigest(),
        len(b"patched-bytes"),
    )
    assert closed == [True]


@pytest.mark.parametrize(
    "bad_value",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        {"nested": [1, float("nan")]},
        {"metric": float("inf")},
    ],
)
def test_canonical_json_bytes_rejects_non_finite_floats(bad_value: object) -> None:
    with pytest.raises(ValueError, match="Out of range float"):
        records.canonical_json_bytes(bad_value)

    valid = {"b": 1, "a": "模型"}
    assert records.canonical_json_bytes(valid) == b'{"a":"\xe6\xa8\xa1\xe5\x9e\x8b","b":1}'


def test_text_record_and_sha256_text_handle_lone_surrogates_deterministically() -> None:
    valid_text = "valid ascii + 模型 + \U0001f680\nline2"
    valid_bytes = valid_text.encode("utf-8")
    valid_rec = records.text_record(valid_text)
    assert valid_rec == {
        "sha256": hashlib.sha256(valid_bytes).hexdigest(),
        "bytes": len(valid_bytes),
        "chars": len(valid_text),
        "lines": 2,
    }
    assert records.sha256_text(valid_text) == valid_rec["sha256"]

    raw_escaped = b"diff header \x80\xff\nline2".decode("utf-8", "surrogateescape")
    lone_high = "prefix\ud800suffix"
    lone_low_a = "a\udc80"
    lone_low_b = "a\udcff"

    rec_escaped = records.text_record(raw_escaped)
    rec_high = records.text_record(lone_high)
    rec_a = records.text_record(lone_low_a)
    rec_b = records.text_record(lone_low_b)

    assert rec_escaped["chars"] == len(raw_escaped)
    assert rec_escaped["lines"] == 2
    assert rec_escaped["sha256"] == records.sha256_text(raw_escaped)
    assert rec_escaped == records.text_record(raw_escaped)

    assert rec_high["sha256"] == records.sha256_text(lone_high)
    assert rec_high["bytes"] == len(lone_high.encode("utf-8", errors="surrogatepass"))
    assert rec_a["sha256"] != rec_b["sha256"]
    assert records.canonical_json_bytes({"text": lone_low_a}) != records.canonical_json_bytes({"text": lone_low_b})


def test_directory_tree_record_sorts_by_canonical_posix_relative_path(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    (root / "a-b").mkdir(parents=True)
    (root / "a").mkdir(parents=True)

    # Path tuple order puts ('a', 'b.txt') before ('a.txt',) and ('a', 'file.txt')
    # before ('a-b', 'file.txt'). Canonical POSIX string order puts '-' (45) < '.' (46) < '/' (47).
    files = {
        "B.txt": b"upper-B",
        "a-b/file.txt": b"dash",
        "a.txt": b"dot",
        "a/b.txt": b"slash-b",
        "a/file.txt": b"slash-file",
        "b.txt": b"lower-b",
    }
    for rel, content in files.items():
        (root / rel).write_bytes(content)

    expected_order = ["B.txt", "a-b/file.txt", "a.txt", "a/b.txt", "a/file.txt", "b.txt"]
    assert expected_order == sorted(expected_order)
    assert [p.relative_to(root).as_posix() for p in records._tree_files(root)] == expected_order

    tree_record = records.directory_tree_record(root)
    assert [entry["path"] for entry in tree_record["files"]] == expected_order

    expected_entries = [
        {
            "path": rel,
            "sha256": hashlib.sha256(files[rel]).hexdigest(),
            "bytes": len(files[rel]),
        }
        for rel in expected_order
    ]
    assert tree_record["sha256"] == records.sha256_bytes(records.canonical_json_bytes(expected_entries))

    # Demonstrate cross-platform POSIX string order stays case-sensitive even when
    # PureWindowsPath ordering would fold case ("a.txt" < "B.txt" on Windows).
    assert PureWindowsPath("a.txt") < PureWindowsPath("B.txt")
    assert sorted(
        [PureWindowsPath("a.txt"), PureWindowsPath("B.txt")],
        key=lambda p: p.as_posix(),
    ) == [PureWindowsPath("B.txt"), PureWindowsPath("a.txt")]


def test_directory_tree_record_rejects_windows_junctions_at_root_and_subdirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "profile"
    real_dir = root / "real"
    junction_dir = root / "junction-sub"
    real_dir.mkdir(parents=True)
    junction_dir.mkdir(parents=True)

    keep_file = real_dir / "keep.txt"
    keep_file.write_bytes(b"keep")
    external_file = junction_dir / "secret.txt"
    external_file.write_bytes(b"external-via-junction")

    junction_root = tmp_path / "junction-root"
    junction_root.mkdir()
    (junction_root / "hidden.txt").write_bytes(b"hidden")

    simulated_junctions = {junction_dir, junction_root}
    monkeypatch.setattr(Path, "is_junction", lambda self: self in simulated_junctions)

    with patch.object(records, "_file_digest_and_size", wraps=records._file_digest_and_size) as digest_spy:
        root_record = records.directory_tree_record(junction_root)
    assert root_record == {"path": str(junction_root), "exists": False}
    digest_spy.assert_not_called()
    assert records._tree_files(junction_root) == []

    with patch.object(records, "_file_digest_and_size", wraps=records._file_digest_and_size) as digest_spy:
        tree_record = records.directory_tree_record(root)
    assert tree_record["exists"] is True
    assert tree_record["file_count"] == 1
    assert [entry["path"] for entry in tree_record["files"]] == ["real/keep.txt"]
    digest_spy.assert_called_once_with(keep_file)
