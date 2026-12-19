"""Unit tests for skill-ledger XDG base directory resolution."""

from pathlib import Path

import pytest
from agent_sec_cli.skill_ledger import paths


def _fake_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


@pytest.mark.parametrize("value", [None, "", "relative-data"])
def test_data_dir_ignores_unusable_xdg_data_home(tmp_path, monkeypatch, value):
    home = _fake_home(monkeypatch, tmp_path)
    if value is None:
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_DATA_HOME", value)

    assert (
        paths.get_data_dir() == home / ".local" / "share" / "agent-sec" / "skill-ledger"
    )


@pytest.mark.parametrize("suffix", ["/./y", "/../y"])
def test_data_dir_ignores_dot_segments(tmp_path, monkeypatch, suffix):
    home = _fake_home(monkeypatch, tmp_path)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data") + suffix)

    assert (
        paths.get_data_dir() == home / ".local" / "share" / "agent-sec" / "skill-ledger"
    )


def test_data_dir_uses_absolute_xdg_data_home(tmp_path, monkeypatch):
    _fake_home(monkeypatch, tmp_path)
    custom = tmp_path / "XDG Data"
    monkeypatch.setenv("XDG_DATA_HOME", str(custom))

    assert paths.get_data_dir() == custom / "agent-sec" / "skill-ledger"


@pytest.mark.parametrize("value", [None, "", "relative-data"])
def test_config_dir_ignores_unusable_xdg_config_home(tmp_path, monkeypatch, value):
    home = _fake_home(monkeypatch, tmp_path)
    if value is None:
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", value)

    assert paths.get_config_dir() == home / ".config" / "agent-sec" / "skill-ledger"


@pytest.mark.parametrize("suffix", ["/./y", "/../y"])
def test_config_dir_ignores_dot_segments(tmp_path, monkeypatch, suffix):
    home = _fake_home(monkeypatch, tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config") + suffix)

    assert paths.get_config_dir() == home / ".config" / "agent-sec" / "skill-ledger"


def test_config_dir_uses_absolute_xdg_config_home(tmp_path, monkeypatch):
    _fake_home(monkeypatch, tmp_path)
    custom = tmp_path / "XDG Config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(custom))

    assert paths.get_config_dir() == custom / "agent-sec" / "skill-ledger"
