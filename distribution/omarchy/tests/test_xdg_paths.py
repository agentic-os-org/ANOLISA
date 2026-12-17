"""XDG base directories must ignore empty and relative values.

An empty value is equivalent to unset per the XDG Base Directory spec, and a
relative one must be ignored. ``Path("")`` otherwise resolves against the
caller's current directory, so an install could land in a temporary working
directory and still report success.
"""

import agent_installation
import i18n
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


def test_preference_path_ignores_empty_and_relative_xdg_config_home(
    monkeypatch, tmp_path
):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))

    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    assert i18n.preference_path() == home / ".config/anolisa-omarchy/ui.json"

    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/config")
    assert i18n.preference_path() == home / ".config/anolisa-omarchy/ui.json"

    absolute = tmp_path / "absolute-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(absolute))
    assert i18n.preference_path() == absolute / "anolisa-omarchy/ui.json"
