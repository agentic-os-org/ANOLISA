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

"""Regression tests for token audit input hardening and atomic CSV output."""

from __future__ import annotations

import csv
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "compare_session_trace_tokens.py"
)


def _load_comparer() -> ModuleType:
    spec = importlib.util.spec_from_file_location("token_comparison_hardening", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def comparer() -> ModuleType:
    return _load_comparer()


def _write_pair(root: Path, run_name: str, stem: str = "trial") -> tuple[Path, Path]:
    run = root / run_name
    sessions = run / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    session = sessions / f"{stem}.session.jsonl"
    trace = run / f"{stem}.jsonl"
    session.write_text(
        json.dumps(
            {
                "message": {
                    "role": "assistant",
                    "usage": {"input": 5, "output": 2},
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    trace.write_text(
        json.dumps(
            {
                "type": "message",
                "message": {"role": "assistant"},
                "usage": {"input_tokens": 5, "output_tokens": 2},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return session, trace


def test_jsonl_skips_nested_and_oversized_integer_records(
    comparer: ModuleType, tmp_path: Path
) -> None:
    path = tmp_path / "session.jsonl"
    nested = "[" * 5000 + "]" * 5000
    huge_integer = "9" * 5000
    valid = json.dumps(
        {"message": {"role": "assistant", "usage": {"input": 4, "output": 1}}}
    )
    path.write_text(f"{nested}\n{huge_integer}\n{valid}\n", encoding="utf-8")

    totals = comparer.session_totals(path)

    assert totals["assistants"] == 1
    assert totals["input"] == 4
    assert totals["output"] == 1
    assert totals["has_usage_evidence"] is True


@pytest.mark.parametrize(
    "bad_value",
    [
        "８０",
        "٥٠",
        "²",
        "1_000",
        "+5",
        "-5",
        "",
        "   ",
        "9" * 5000,
        True,
        False,
        -1,
        1.5,
    ],
)
def test_token_count_rejects_non_ascii_underscore_signed_and_oversized(
    comparer: ModuleType, bad_value: object
) -> None:
    assert comparer._token_count(bad_value) is None


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [("0", 0), ("7", 7), (" 42 ", 42), (0, 0), (5.0, 5)],
)
def test_token_count_accepts_ascii_digits_and_integers(
    comparer: ModuleType, raw_value: object, expected: int
) -> None:
    assert comparer._token_count(raw_value) == expected


def test_find_pairs_skips_directory_named_like_session_jsonl(
    comparer: ModuleType, tmp_path: Path
) -> None:
    run = tmp_path / "daily"
    (run / "sessions" / "bogus.session.jsonl").mkdir(parents=True)
    _write_pair(tmp_path, "daily", stem="good")

    pairs = comparer.find_pairs(run)

    assert [stem for stem, _, _ in pairs] == ["good"]


@pytest.mark.parametrize(
    "bad_run", ["", ".", "..", "a/b", "a\\b", "bad\x00run", "C:drive"]
)
def test_main_rejects_unsafe_run_names(
    comparer: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_run: str,
) -> None:
    _write_pair(tmp_path, "daily")
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--root", str(tmp_path), "--run", bad_run]
    )

    with pytest.raises(SystemExit) as exc:
        comparer.main()

    assert exc.value.code == 2
    assert "--run must name a direct child directory" in capsys.readouterr().err


def test_main_rejects_symlinked_run_escaping_root(
    comparer: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "traces"
    _write_pair(root, "daily")
    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--root", str(root), "--run", "escape"]
    )
    with pytest.raises(SystemExit) as exc:
        comparer.main()

    assert exc.value.code == 2
    assert "--run must name a direct child directory" in capsys.readouterr().err


def test_main_rejects_missing_run_and_symlink_loop(
    comparer: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "traces"
    _write_pair(root, "daily")
    (root / "not-a-dir").write_text("file", encoding="utf-8")
    for bad_name in ("missing", "not-a-dir"):
        monkeypatch.setattr(
            sys, "argv", [str(SCRIPT), "--root", str(root), "--run", bad_name]
        )
        with pytest.raises(SystemExit) as exc:
            comparer.main()
        assert exc.value.code == 2
        assert f"no such run directory: {bad_name}" in capsys.readouterr().err

    loop_a = root / "loop_a"
    loop_b = root / "loop_b"
    try:
        loop_a.symlink_to(loop_b, target_is_directory=True)
        loop_b.symlink_to(loop_a, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--root", str(root), "--run", "loop_a"]
    )
    with pytest.raises(SystemExit) as exc_loop:
        comparer.main()
    assert exc_loop.value.code == 2
    assert "no such run directory: loop_a" in capsys.readouterr().err


@pytest.mark.parametrize("bad_root", ["", "   ", "bad\x00root"])
def test_main_rejects_empty_whitespace_and_nul_root(
    comparer: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_root: str,
) -> None:
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--root", bad_root])
    with pytest.raises(SystemExit) as exc:
        comparer.main()
    assert exc.value.code == 1
    assert "no such dir" in capsys.readouterr().err


def test_main_reports_root_scan_oserror_without_traceback(
    comparer: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "traces"
    root.mkdir()
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--root", str(root)])
    monkeypatch.setattr(
        comparer.Path, "iterdir", lambda _self: (_ for _ in ()).throw(PermissionError("denied"))
    )
    with pytest.raises(SystemExit) as exc:
        comparer.main()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "no such dir" in err and "denied" in err


def test_csv_creates_missing_parent_dirs_and_validates_paths(
    comparer: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "traces"
    _write_pair(root, "daily")
    nested_csv = tmp_path / "out" / "nested" / "audit.csv"
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--root", str(root), "--csv", str(nested_csv)]
    )
    comparer.main()
    with nested_csv.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 1
    assert rows[0]["status"] == "ok"

    directory = tmp_path / "existing-dir"
    directory.mkdir()
    for bad_csv in ("", "   ", "bad\x00.csv", str(directory)):
        monkeypatch.setattr(
            sys, "argv", [str(SCRIPT), "--root", str(root), "--csv", bad_csv]
        )
        with pytest.raises(SystemExit) as exc:
            comparer.main()
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "valid file path" in err or "is a directory" in err


def test_csv_rejects_trailing_slash_and_parent_file_without_stray_files(
    comparer: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "traces"
    _write_pair(root, "daily")
    for suffix in ("/", "\\"):
        target = f"{tmp_path / 'newdir'}{suffix}"
        monkeypatch.setattr(
            sys, "argv", [str(SCRIPT), "--root", str(root), "--csv", target]
        )
        with pytest.raises(SystemExit) as exc:
            comparer.main()
        assert exc.value.code == 2
        assert "valid file path" in capsys.readouterr().err
        assert not (tmp_path / "newdir").exists()

    blocker = tmp_path / "regular-file"
    blocker.write_text("existing", encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--root", str(root), "--csv", str(blocker / "out.csv")],
    )
    with pytest.raises(SystemExit) as exc_parent:
        comparer.main()
    assert exc_parent.value.code == 2
    err = capsys.readouterr().err
    assert "valid file path" in err or "parent directory" in err
    assert blocker.read_text(encoding="utf-8") == "existing"


def test_csv_handles_symlinks_to_file_directory_and_loop(
    comparer: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "traces"
    _write_pair(root, "daily")
    real_csv = tmp_path / "real.csv"
    real_csv.write_text("old\n", encoding="utf-8")
    file_link = tmp_path / "link.csv"
    directory = tmp_path / "adir"
    directory.mkdir()
    directory_link = tmp_path / "dir_link"
    loop_a = tmp_path / "csv_loop_a"
    loop_b = tmp_path / "csv_loop_b"
    try:
        file_link.symlink_to(real_csv)
        directory_link.symlink_to(directory, target_is_directory=True)
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--root", str(root), "--csv", str(file_link)]
    )
    comparer.main()
    assert file_link.is_symlink()
    assert "daily,trial,ok," in real_csv.read_text(encoding="utf-8")

    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--root", str(root), "--csv", str(directory_link)]
    )
    with pytest.raises(SystemExit) as exc_dir:
        comparer.main()
    assert exc_dir.value.code == 2
    assert "is a directory" in capsys.readouterr().err

    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--root", str(root), "--csv", str(loop_a)]
    )
    with pytest.raises(SystemExit) as exc_loop:
        comparer.main()
    assert exc_loop.value.code == 2
    assert "valid file path" in capsys.readouterr().err


def test_csv_atomic_replace_failure_preserves_old_file_and_cleans_temp(
    comparer: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "traces"
    _write_pair(root, "daily")
    out_dir = tmp_path / "reports"
    out_dir.mkdir()
    csv_path = out_dir / "audit.csv"
    csv_path.write_text("existing-good-csv\n", encoding="utf-8")
    original = csv_path.read_bytes()
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--root", str(root), "--csv", str(csv_path)]
    )
    with (
        patch.object(comparer.os, "replace", side_effect=OSError("replace failed")),
        pytest.raises(SystemExit) as exc,
    ):
        comparer.main()
    assert exc.value.code == 2
    assert "cannot write --csv" in capsys.readouterr().err
    assert csv_path.read_bytes() == original
    assert [entry.name for entry in out_dir.iterdir()] == ["audit.csv"]


def test_csv_interrupt_and_mode_preservation(
    comparer: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "traces"
    _write_pair(root, "daily")
    out_dir = tmp_path / "reports"
    out_dir.mkdir()
    csv_path = out_dir / "audit.csv"
    csv_path.write_text("existing-good-csv\n", encoding="utf-8")
    original = csv_path.read_bytes()
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--root", str(root), "--csv", str(csv_path)]
    )
    with (
        patch.object(comparer.os, "fsync", side_effect=KeyboardInterrupt("interrupted")),
        pytest.raises(KeyboardInterrupt, match="interrupted"),
    ):
        comparer.main()
    assert csv_path.read_bytes() == original
    assert [entry.name for entry in out_dir.iterdir()] == ["audit.csv"]

    chmod_calls: list[tuple[str, int]] = []
    real_chmod = comparer.os.chmod

    def record_chmod(path: str, mode: int) -> None:
        chmod_calls.append((path, mode))
        real_chmod(path, mode)

    with patch.object(comparer.os, "chmod", side_effect=record_chmod):
        comparer.main()
    assert len(chmod_calls) == 1
    assert chmod_calls[0][1] == comparer.stat.S_IMODE(csv_path.stat().st_mode)


def test_csv_fdopen_failure_closes_fd_and_cleans_temp(
    comparer: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "traces"
    _write_pair(root, "daily")
    out_dir = tmp_path / "reports"
    out_dir.mkdir()
    csv_path = out_dir / "audit.csv"
    closed_fds: list[int] = []
    real_close = comparer.os.close

    def record_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--root", str(root), "--csv", str(csv_path)]
    )
    with (
        patch.object(comparer.os, "fdopen", side_effect=OSError("fdopen failed")),
        patch.object(comparer.os, "close", side_effect=record_close),
        pytest.raises(SystemExit) as exc,
    ):
        comparer.main()
    assert exc.value.code == 2
    assert "cannot write --csv" in capsys.readouterr().err
    assert len(closed_fds) == 1
    assert list(out_dir.iterdir()) == []


def test_csv_rejects_input_overwrite_and_accepts_devnull(
    comparer: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "traces"
    session, _ = _write_pair(root, "daily")
    original = session.read_bytes()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(SCRIPT),
            "--root",
            str(root),
            "--run",
            "daily",
            "--csv",
            str(session),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        comparer.main()
    assert exc.value.code == 2
    assert "--csv would overwrite input file" in capsys.readouterr().err
    assert session.read_bytes() == original

    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(SCRIPT),
            "--root",
            str(root),
            "--run",
            "daily",
            "--csv",
            comparer.os.devnull,
        ],
    )
    comparer.main()
    assert "CSV written:" in capsys.readouterr().out
