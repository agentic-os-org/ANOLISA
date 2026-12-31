"""Windows-safe final component validation for report script path helpers."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import report_paths  # noqa: E402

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
        report_paths.expand_report_path(path, flag="--out")


@pytest.mark.parametrize("name", BAD_NAMES)
def test_validate_file_target_rejects_windows_devices_and_trailing_dot(name: str) -> None:
    path = Path(os.path.join("/work", name))
    with pytest.raises(ValueError, match="Windows device or end with a dot"):
        report_paths.validate_file_target(path, flag="--out", raw=str(path))


@pytest.mark.parametrize(
    "name",
    ("nul1.json", "console.log", "com10.txt", "aux-1.log", "name with spaces.json"),
)
def test_safe_lookalike_names_and_spaces_are_preserved(name: str) -> None:
    path = os.path.join("/work", name)
    assert report_paths.expand_report_path(path, flag="--out") == Path(path)
    assert report_paths.expand_report_path(f" {path} ", flag="--out") == Path(f" {path} ")


def test_expanded_tilde_rejects_windows_devices_and_trailing_dot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.setenv(key, str(tmp_path))
    for name in ("nul.json", "trace."):
        with pytest.raises(ValueError, match="Windows device or end with a dot"):
            report_paths.expand_report_path(f"~/{name}", flag="--out")
    assert report_paths.expand_report_path("~/safe.json", flag="--out") == tmp_path / "safe.json"


def test_expanded_home_with_unsafe_basename_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "trace."
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.setenv(key, str(home))
    with pytest.raises(ValueError, match="Windows device or end with a dot"):
        report_paths.expand_report_path("~", flag="--out")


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
        report_paths.expand_report_path("~", flag="--out")
