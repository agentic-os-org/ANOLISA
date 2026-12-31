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
"""Regression tests for ce_runner.worker_paths and ToolInjector path validation."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ce_runner import tool_injector, worker_paths  # noqa: E402


def _clear_home(mp: pytest.MonkeyPatch) -> None:
    for key in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
        mp.setenv(key, "   ")


def test_worker_paths_and_tool_injector_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, existing_dir = tmp_path / "home", tmp_path / "dir_target"
    home.mkdir()
    existing_dir.mkdir()
    blocker = tmp_path / "blocker.txt"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)

    assert worker_paths.validate_file_path("~/openclaw.json", label="cfg") == home / "openclaw.json"
    assert worker_paths.validate_file_path("./~/openclaw.json", label="cfg") == tmp_path / "~" / "openclaw.json"
    spaced = tmp_path / " spaced dir " / " openclaw.json "
    assert worker_paths.validate_file_path(str(spaced), label="cfg") == spaced
    if os.name == "posix":
        assert worker_paths.validate_file_path(str(tmp_path / "cfg\\"), label="cfg") == tmp_path / "cfg\\"

    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    for bad in ("", "   ", "bad\x00.json", "bad\n.json", "bad\x85.json", "~", existing_dir, f"{tmp_path / 'oc.json'}{os.sep}", blocker / "sub" / "oc.json"):
        with pytest.raises(ValueError):
            tool_injector.ToolInjector(bad)
        with pytest.raises(ValueError):
            tool_injector.resolve_openclaw_state_dir(bad)

    monkeypatch.setenv("OPENCLAW_CONFIG", str(tmp_path / " env spaced " / "openclaw.json"))
    assert tool_injector.resolve_openclaw_state_dir() == tmp_path / " env spaced "
    monkeypatch.setenv("OPENCLAW_CONFIG", " \x85 ")
    with pytest.raises(ValueError, match="control characters"):
        tool_injector.ToolInjector()
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)

    cfg, valid_task = tmp_path / "openclaw.json", tmp_path / "task.yaml"
    cfg.write_text("{}", encoding="utf-8")
    valid_task.write_text("task_id: T001\n", encoding="utf-8")
    init_calls: list[str] = []
    monkeypatch.setattr(tool_injector, "init_config_defaults", lambda *_a: init_calls.append("init"))
    with pytest.raises(ValueError, match="must not be empty"):
        tool_injector.ToolInjector(cfg).setup_parallel_workers([str(valid_task), ""], parallel=1)
    assert init_calls == []

    assert tool_injector._resolve_retained_path(None) is None and tool_injector._resolve_retained_path("") is None
    retained = tool_injector._resolve_retained_path("./~/session.jsonl")
    assert retained is not None and retained.resolved == (tmp_path / "~" / "session.jsonl").resolve()
    _clear_home(monkeypatch)
    for fn in (lambda: worker_paths.validate_file_path("~/oc.json", label="cfg"), tool_injector.resolve_openclaw_state_dir, lambda: tool_injector._resolve_retained_path("~/s.jsonl"), lambda: tool_injector._resolve_retained_path("bad\x85s.jsonl")):
        with pytest.raises(ValueError):
            fn()
    assert tool_injector.ToolInjector(tmp_path / "explicit.json").config_path == str(tmp_path / "explicit.json")


def test_missing_output_config_path_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing_cfg = tmp_path / "new_openclaw.json"
    nested_missing = tmp_path / "pending_state" / "openclaw.json"
    assert not os.path.lexists(missing_cfg)
    assert not os.path.lexists(nested_missing)

    assert worker_paths.validate_file_path(missing_cfg, label="config_path") == missing_cfg
    assert tool_injector.ToolInjector(missing_cfg).config_path == str(missing_cfg)
    assert tool_injector.resolve_openclaw_state_dir(missing_cfg) == tmp_path
    assert tool_injector._load_openclaw_config(str(missing_cfg)) == {}

    monkeypatch.setenv("OPENCLAW_CONFIG", str(nested_missing))
    assert tool_injector.ToolInjector().config_path == str(nested_missing)
    assert tool_injector.resolve_openclaw_state_dir() == nested_missing.parent


def test_broken_symlink_config_path_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    broken_cfg = tmp_path / "broken_openclaw.json"
    try:
        broken_cfg.symlink_to(tmp_path / "missing_target.json")
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    assert os.path.lexists(broken_cfg)
    assert not os.path.exists(broken_cfg)

    with pytest.raises(ValueError, match="broken symlink"):
        worker_paths.validate_file_path(broken_cfg, label="config_path")
    with pytest.raises(ValueError, match="broken symlink"):
        tool_injector.ToolInjector(broken_cfg)
    with pytest.raises(ValueError, match="broken symlink"):
        tool_injector.resolve_openclaw_state_dir(broken_cfg)
    with pytest.raises(ValueError, match="broken symlink"):
        tool_injector._load_openclaw_config(str(broken_cfg))

    monkeypatch.setenv("OPENCLAW_CONFIG", str(broken_cfg))
    with pytest.raises(ValueError, match="broken symlink"):
        tool_injector.ToolInjector()

    real_cfg = tmp_path / "real_openclaw.json"
    real_cfg.write_text("{}", encoding="utf-8")
    valid_link = tmp_path / "valid_openclaw.json"
    valid_link.symlink_to(real_cfg)
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    assert tool_injector.ToolInjector(valid_link).config_path == str(valid_link)
    assert tool_injector._load_openclaw_config(str(valid_link)) == {}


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
def test_worker_paths_reject_windows_device_names_and_trailing_dots(
    tmp_path: Path, bad: str
) -> None:
    with pytest.raises(ValueError, match="reserved device|trailing dot"):
        worker_paths.validate_file_path(bad, label="file", must_exist=False)
    with pytest.raises(ValueError, match="reserved device|trailing dot"):
        worker_paths.validate_dir_path(bad, label="dir", must_exist=False)
    with pytest.raises(ValueError, match="reserved device|trailing dot"):
        worker_paths.validate_file_path(str(tmp_path / bad), label="file", must_exist=False)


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
def test_worker_paths_keep_lookalikes_and_literal_spaces(
    tmp_path: Path, good: str
) -> None:
    assert worker_paths.validate_file_path(good, label="file", must_exist=False) == Path(good)
    assert worker_paths.validate_dir_path(good, label="dir", must_exist=False) == Path(good)


def test_worker_paths_reject_existing_reserved_targets(tmp_path: Path) -> None:
    reserved_file = tmp_path / "nul.json"
    reserved_file.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="reserved device"):
        worker_paths.validate_file_path(reserved_file, label="file")
    dotted_dir = tmp_path / "trace."
    dotted_dir.mkdir()
    with pytest.raises(ValueError, match="trailing dot"):
        worker_paths.validate_dir_path(dotted_dir, label="dir")


@pytest.mark.skipif(os.name == "nt", reason="POSIX literal backslash basenames")
def test_worker_paths_keep_posix_backslash_filenames(tmp_path: Path) -> None:
    for good in ("notes\\CON.log", "C:\\work\\nul.json"):
        assert worker_paths.validate_file_path(good, label="file", must_exist=False) == Path(good)
        assert worker_paths.validate_dir_path(good, label="dir", must_exist=False) == Path(good)


def test_direct_script_entrypoint_keeps_path_helpers_importable() -> None:
    script = Path(__file__).resolve().parent.parent / "src" / "ce_runner" / "session_trace_converter.py"
    result = subprocess.run(
        [sys.executable, str(script), "--help"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
