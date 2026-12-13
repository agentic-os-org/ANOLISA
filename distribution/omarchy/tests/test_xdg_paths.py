"""XDG base directories must ignore empty and relative values.

An empty value is equivalent to unset per the XDG Base Directory spec, and a
relative one must be ignored. ``Path("")`` otherwise resolves against the
caller's current directory, so an install could land in a temporary working
directory and still report success.
"""

from pathlib import Path

import agent_installation
from setup import xdg_directory


def test_xdg_directory_ignores_empty_and_relative_values(monkeypatch, tmp_path):
    fallback = tmp_path / "fallback"

    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert xdg_directory("XDG_DATA_HOME", fallback) == fallback

    monkeypatch.setenv("XDG_DATA_HOME", "")
    assert xdg_directory("XDG_DATA_HOME", fallback) == fallback

    monkeypatch.setenv("XDG_DATA_HOME", "relative/data")
    assert xdg_directory("XDG_DATA_HOME", fallback) == fallback

    absolute = tmp_path / "absolute-data"
    monkeypatch.setenv("XDG_DATA_HOME", str(absolute))
    assert xdg_directory("XDG_DATA_HOME", fallback) == absolute


def test_data_directory_ignores_empty_xdg_data_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", "")

    assert agent_installation.data_directory() == (
        tmp_path / ".local/share/anolisa-omarchy/qoder"
    )


def test_data_directory_ignores_relative_xdg_data_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", "relative/data")

    assert agent_installation.data_directory() == (
        tmp_path / ".local/share/anolisa-omarchy/qoder"
    )
