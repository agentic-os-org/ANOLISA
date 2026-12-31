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

"""Offline tests for runtime file path validation and trace converter preflight."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from ce_runner import runtime_paths as rp
from ce_runner import session_trace_converter as stc


@pytest.mark.parametrize(
    ("bad", "match"),
    [("", "non-empty"), ("   ", "non-empty"), ("\x85", "control"), ("a\x00b", "control"),
     ("a\nb", "control"), (".", "directory"), ("..", "directory"), (f"d{os.sep}", "directory")],
)
def test_normalize_rejects_invalid_paths(bad: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        rp.normalize_runtime_file_path(bad, label="--session")


def test_normalize_spaces_backslash_tilde_and_bad_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert rp.normalize_runtime_file_path(" trace.jsonl ", label="--output") == " trace.jsonl "
    assert rp.normalize_runtime_file_path("./~/t.jsonl", label="--output") == str(tmp_path / "~" / "t.jsonl")
    for key in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
        monkeypatch.delenv(key, raising=False)
    for bad_home in ("", "   ", "/tmp/bad\x85home"):
        monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", bad_home)
        with pytest.raises(ValueError, match="home directory"):
            rp.normalize_runtime_file_path("~/trace.jsonl", label="--session")
    monkeypatch.setattr(rp.os, "sep", "/")
    monkeypatch.setattr(rp.os, "altsep", None)
    assert rp.normalize_runtime_file_path("literal\\", label="--output") == "literal\\"


def test_validate_and_converter_cli_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session, task, bad_audit = tmp_path / "s.jsonl", tmp_path / "task.yaml", tmp_path / "audit.json"
    session.write_text('{"type":"session","id":"s1"}\n', encoding="utf-8")
    task.write_text("task_id: T001\n", encoding="utf-8")
    bad_audit.write_text('["not-an-object"]', encoding="utf-8")
    with pytest.raises(ValueError, match="directory"):
        rp.validate_runtime_file_path(tmp_path, label="--session")
    with pytest.raises(ValueError, match="parent path is not a directory"):
        rp.validate_runtime_file_path(session / "out.jsonl", label="--output", must_exist=False)
    monkeypatch.setattr(stc, "convert_session_to_trace", lambda *a, **k: pytest.fail("must not convert"))
    for argv, expected in (
        (["--session", str(session), "--task-yaml", str(task), "--output", str(tmp_path / "o.jsonl"), "--audit-data", ""], "--audit-data"),
        (["--session", "bad\x85.jsonl", "--task-yaml", str(task), "--output", str(tmp_path / "o.jsonl")], "control"),
        (["--session", str(session), "--task-yaml", str(task), "--output", str(session / "nested.jsonl")], "parent path"),
        (["--session", str(session), "--task-yaml", str(task), "--output", str(tmp_path / "o.jsonl"), "--audit-data", str(bad_audit)], "object"),
    ):
        monkeypatch.setattr(stc.sys, "argv", ["session_trace_converter.py", *argv])
        with pytest.raises(SystemExit) as exc:
            stc.main()
        assert exc.value.code == 2 and expected in capsys.readouterr().err
    monkeypatch.setattr(rp.os, "lstat", lambda _p: SimpleNamespace(st_mode=stat.S_IFLNK))
    monkeypatch.setattr(rp.os, "stat", lambda _p: (_ for _ in ()).throw(FileNotFoundError("dangling")))
    with pytest.raises(ValueError, match="broken symlink"):
        rp.validate_runtime_file_path(session, label="--output", must_exist=False)
    monkeypatch.setattr(rp.os, "lstat", lambda _p: SimpleNamespace(st_mode=stat.S_IFIFO))
    with pytest.raises(ValueError, match="regular file"):
        rp.validate_runtime_file_path(session, label="--session")


def _set_runtime_home(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for key in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", value)


def test_runtime_helpers_reject_relative_home_before_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    session = tmp_path / "session.jsonl"
    session.write_text("{}\n", encoding="utf-8")
    for home in (".", "relative", "C:relative"):
        _set_runtime_home(monkeypatch, home)
        for raw in ("~/session.jsonl", "~/nested/out.jsonl"):
            with pytest.raises(ValueError, match="home directory"):
                rp.normalize_runtime_file_path(raw, label="--output")
            with pytest.raises(ValueError, match="home directory"):
                rp.validate_runtime_file_path(raw, label="--output", must_exist=False)
            with pytest.raises(ValueError, match="home directory"):
                rp.validate_output_file_path(raw, session, label="--output")


def test_converter_cli_reports_relative_home_before_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = tmp_path / "session.jsonl"
    session.write_text('{"type":"session","id":"s1"}\n', encoding="utf-8")
    task = tmp_path / "task.yaml"
    task.write_text("task_id: T001\n", encoding="utf-8")
    output = tmp_path / "trace.jsonl"
    monkeypatch.chdir(tmp_path)
    _set_runtime_home(monkeypatch, ".")
    monkeypatch.setattr(stc, "convert_session_to_trace", lambda *a, **k: pytest.fail("must not convert"))
    cases = (
        (["--session", "~/session.jsonl", "--task-yaml", str(task), "--output", str(output)], "--session"),
        (["--session", str(session), "--task-yaml", str(task), "--output", "~/trace.jsonl"], "--output"),
        (
            ["--session", str(session), "--task-yaml", str(task), "--output", str(output), "--audit-data", "~/audit.json"],
            "--audit-data",
        ),
    )
    for argv, expected in cases:
        monkeypatch.setattr(stc.sys, "argv", ["session_trace_converter.py", *argv])
        with pytest.raises(SystemExit) as exc:
            stc.main()
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "home directory" in err and expected in err


def test_relative_home_output_cannot_overwrite_cwd_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source.jsonl"
    source.write_text("[]\n", encoding="utf-8")
    for home in (".", "relative", "C:relative"):
        _set_runtime_home(monkeypatch, home)
        with pytest.raises(ValueError, match="home directory"):
            rp.validate_output_file_path("~/source.jsonl", source, label="--output")


def test_absolute_home_paths_keep_working_across_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _set_runtime_home(monkeypatch, str(home))
    existing = home / "session.jsonl"
    existing.write_text("{}\n", encoding="utf-8")
    for raw, expected in (
        ("~/session.jsonl", existing),
        ("~/new.jsonl", home / "new.jsonl"),
        ("~/nested/out.json", home / "nested" / "out.json"),
    ):
        assert rp.normalize_runtime_file_path(raw, label="--output") == str(expected)
        assert rp.validate_runtime_file_path(raw, label="--output", must_exist=False) == expected
        assert rp.validate_output_file_path(raw, tmp_path / "input.jsonl", label="--output") == expected


def test_literal_relative_and_literal_tilde_paths_stay_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    _set_runtime_home(monkeypatch, str(home))
    assert rp.normalize_runtime_file_path("./~/trace.jsonl", label="--output") == str(tmp_path / "~" / "trace.jsonl")
    for raw in ("trace.jsonl", "nested/out.json", " spaced.jsonl "):
        assert rp.normalize_runtime_file_path(raw, label="--output") == raw


def test_home_env_values_must_be_absolute_and_nonblank(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for bad in ("", "   ", ".", "relative", "C:relative", "/tmp/bad\x85home"):
        _set_runtime_home(monkeypatch, bad)
        assert not rp._has_available_home()
        with pytest.raises(ValueError, match="home directory"):
            rp.normalize_runtime_file_path("~/trace.jsonl", label="--session")


@pytest.mark.parametrize(
    "bad",
    [
        "C:/work/nul.json",
        "C:/work/NUL",
        "C:/work/con.txt",
        "C:/work/COM1.log",
        "C:/work/com9",
        "C:/work/LPT9.txt",
        "C:/work/aux",
        "C:/work/prn.tar.gz",
        "nul.json",
        "dir/trace.",
        "dir/trace..",
        "C:\\work\\trace.",
        "nul.",
    ],
)
def test_runtime_paths_reject_windows_device_names_and_trailing_dots(
    tmp_path: Path, bad: str
) -> None:
    source = tmp_path / "input.jsonl"
    source.write_text("{}\n", encoding="utf-8")
    for raw in (bad, str(tmp_path / bad)):
        with pytest.raises(ValueError, match="reserved device|trailing dot"):
            rp.normalize_runtime_file_path(raw, label="--output")
        with pytest.raises(ValueError, match="reserved device|trailing dot"):
            rp.validate_runtime_file_path(raw, label="--output", must_exist=False)
        with pytest.raises(ValueError, match="reserved device|trailing dot"):
            rp.validate_output_file_path(raw, source, label="--output")


@pytest.mark.parametrize(
    "good",
    [
        "C:/work/nul1.json",
        "C:/work/console.log",
        "C:/work/com10.txt",
        "C:/work/aux-1.log",
        "C:/work/COM0.txt",
        "C:/work/ spaced dir /trace.jsonl",
        "C:/work/trace. ",
        " C:/work/nul1.json ",
    ],
)
def test_runtime_paths_keep_lookalikes_and_literal_spaces(
    tmp_path: Path, good: str
) -> None:
    assert rp.normalize_runtime_file_path(good, label="--output") == good
    assert rp.validate_runtime_file_path(good, label="--output", must_exist=False) == Path(good)
    local = tmp_path / "nul1.json"
    assert rp.normalize_runtime_file_path(local, label="--output") == str(local)
    assert rp.validate_output_file_path(local, tmp_path / "input.jsonl", label="--output") == local.resolve()


@pytest.mark.skipif(os.name == "nt", reason="POSIX literal backslash basenames")
def test_runtime_paths_keep_posix_backslash_filenames() -> None:
    for good in ("notes\\CON.log", "C:\\work\\nul.json"):
        assert rp.normalize_runtime_file_path(good, label="--output") == good
        assert rp.validate_runtime_file_path(good, label="--output", must_exist=False) == Path(good)
