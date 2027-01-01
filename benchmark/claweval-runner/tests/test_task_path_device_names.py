"""Windows-safe final component validation for task script path helpers."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import task_paths  # noqa: E402

BAD_NAMES = (
    "CON",
    "nul.json",
    "Aux.txt",
    "COM1",
    "com9.log",
    "LPT9",
    "lpt1.txt",
    "trace.",
)


@pytest.mark.parametrize("name", BAD_NAMES)
def test_expand_rejects_windows_devices_and_trailing_dot(name: str) -> None:
    path = os.path.join("/work", name)
    with pytest.raises(ValueError, match="Windows device or end with a dot"):
        task_paths.expand_script_path(path, label="--task")


@pytest.mark.parametrize("name", BAD_NAMES)
def test_validate_file_target_rejects_windows_devices_and_trailing_dot(name: str) -> None:
    path = Path(os.path.join("/work", name))
    with pytest.raises(ValueError, match="Windows device or end with a dot"):
        task_paths.validate_file_target(path, label="--task", raw=str(path))


@pytest.mark.parametrize("name", BAD_NAMES)
def test_validate_dir_target_rejects_windows_devices_and_trailing_dot(name: str) -> None:
    path = Path(os.path.join("/work", name))
    with pytest.raises(ValueError, match="Windows device or end with a dot"):
        task_paths.validate_dir_target(path, label="--task-dir")


@pytest.mark.parametrize(
    "name",
    ("nul1.json", "console.log", "com10.txt", "aux-1.log", "name with spaces.json"),
)
def test_safe_lookalike_names_and_spaces_are_preserved(name: str) -> None:
    path = os.path.join("/work", name)
    assert task_paths.expand_script_path(path, label="--task") == Path(path)
    assert task_paths.validate_file_target(Path(path), label="--task") == Path(path)
    assert task_paths.validate_dir_target(Path(path), label="--task-dir") == Path(path)


def test_expanded_home_with_unsafe_basename_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "trace."
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.setenv(key, str(home))
    with pytest.raises(ValueError, match="Windows device or end with a dot"):
        task_paths.expand_script_path("~", label="--task")


@pytest.mark.skipif(os.name != "nt", reason="Windows HOME-only fallback")
def test_windows_home_only_fallback_rejects_unsafe_basename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "trace."
    home.mkdir()
    for key in ("USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    with pytest.raises(ValueError, match="Windows device or end with a dot"):
        task_paths.expand_script_path("~", label="--task")
