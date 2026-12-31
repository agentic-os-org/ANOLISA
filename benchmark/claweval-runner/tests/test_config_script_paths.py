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

"""Regression tests for shared config script path validation."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import config_paths  # noqa: E402


def _load_script(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _set_home(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("HOME", value)
    monkeypatch.setenv("USERPROFILE", value)


@pytest.mark.parametrize("ctrl", ["\n", "\x1b", "\x7f", "\x85"])
def test_control_chars_rejected_in_paths_and_home_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ctrl: str
) -> None:
    bad_path = f"{tmp_path / 'cfg'}{ctrl}.json"
    with pytest.raises(ValueError, match="control characters"):
        config_paths.expand_config_path(bad_path, label="--config")

    _set_home(monkeypatch, f"{tmp_path}{ctrl}home")
    assert config_paths.has_available_home("~") is False
    with pytest.raises(ValueError, match="home directory is unavailable or blank"):
        config_paths.expand_config_path("~/openclaw.json", label="--config")

    if os.name == "nt":
        monkeypatch.delenv("USERPROFILE", raising=False)
        monkeypatch.setenv("HOMEPATH", "\\Users\\test")
        monkeypatch.setenv("HOMEDRIVE", f"C:{ctrl}")
        assert config_paths.has_available_home("~") is False


def test_trailing_platform_separator_rejected_and_posix_backslash_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    regular = tmp_path / "openclaw.json"
    regular.write_text('{"gateway": {"port": 18789}}\n', encoding="utf-8")

    with pytest.raises(IsADirectoryError, match="is a directory"):
        config_paths.validate_file_target(regular, raw=f"{regular}{os.sep}", label="--config")

    # Simulate POSIX where only "/" is a separator: literal trailing "\" is a valid filename.
    monkeypatch.setattr(config_paths.os, "sep", "/")
    monkeypatch.setattr(config_paths.os, "altsep", None)
    literal_bs = tmp_path / "literal_bs\\"
    config_paths.validate_file_target(literal_bs, raw=f"{tmp_path}/literal_bs\\", label="--config")


def test_dot_tilde_anchored_and_literal_spaces_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    _set_home(monkeypatch, str(fake_home))
    monkeypatch.chdir(tmp_path)

    anchored = config_paths.expand_config_path("./~/openclaw.json", label="--config")
    assert anchored == tmp_path / "~" / "openclaw.json"

    spaced = f"  {tmp_path / 'spaced.json'}  "
    assert str(config_paths.expand_config_path(spaced, label="--config")) == spaced


def test_configure_openclaw_rejects_control_trailing_sep_dir_and_file_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script("configure_openclaw_paths_test", "configure_openclaw.py")
    monkeypatch.setattr(mod, "OPENCLAW_CONFIG", mod._DEFAULT_OPENCLAW_CONFIG)

    regular = tmp_path / "openclaw.json"
    original = '{"gateway": {"port": 18789}}\n'
    regular.write_text(original, encoding="utf-8")
    cfg_dir = tmp_path / "cfg_dir"
    cfg_dir.mkdir()

    for bad_arg in (
        f"{tmp_path / 'bad'}\x85.json",
        f"{regular}{os.sep}",
        str(cfg_dir),
        str(regular / "nested.json"),
    ):
        with pytest.raises(SystemExit) as exc:
            mod.main(["--config", bad_arg])
        assert exc.value.code == 1
        assert "Error:" in capsys.readouterr().err

    with pytest.raises(IsADirectoryError):
        mod.write_config_atomically({"ok": True}, f"{regular}{os.sep}")
    with pytest.raises(ValueError, match="non-directory ancestor"):
        mod.write_config_atomically({"ok": True}, regular / "nested.json")
    assert regular.read_text(encoding="utf-8") == original

    # Control-only OPENCLAW_CONFIG (e.g. U+0085 NEL) must not silently fall back to ~/.openclaw.
    monkeypatch.setenv("OPENCLAW_CONFIG", "\x85")
    with pytest.raises(ValueError):
        mod.resolve_config_path()


def test_configure_model_rejects_control_file_ancestor_and_trailing_sep_before_prompts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script("configure_model_paths_test", "configure_model.py")

    regular = tmp_path / "blocker.yaml"
    original = "model:\n  api_key: keep\n"
    regular.write_text(original, encoding="utf-8")

    # Non-directory ancestor and control chars must fail BEFORE interactive input().
    monkeypatch.setattr("builtins.input", lambda *_a: (_ for _ in ()).throw(AssertionError("prompted")))
    for bad_dir in (regular / "sub", f"{tmp_path / 'bad'}\x85dir"):
        with pytest.raises(SystemExit) as exc:
            mod.run_interactive(bad_dir)
        assert exc.value.code == 1
        assert "Error:" in capsys.readouterr().err

    with pytest.raises(mod.ConfigFileError, match="is a directory"):
        mod.load_yaml(f"{regular}{os.sep}")
    with pytest.raises(mod.ConfigFileError, match="is a directory"):
        mod.save_yaml(f"{regular}{os.sep}", {"model": {"api_key": "clobbered"}})
    with pytest.raises(mod.ConfigFileError, match="non-directory ancestor"):
        mod.load_yaml(regular / "config.yaml")
    with pytest.raises(mod.ConfigFileError, match="non-directory ancestor"):
        mod.save_yaml(regular / "config.yaml", {"model": {"api_key": "clobbered"}})
    assert regular.read_text(encoding="utf-8") == original


def test_check_openclaw_env_rejects_invalid_targets_before_probing_or_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script("check_openclaw_env_paths_test", "check_openclaw_env.py")
    monkeypatch.setattr(mod, "OPENCLAW_CONFIG", mod._INITIAL_OPENCLAW_CONFIG)

    regular = tmp_path / "openclaw.json"
    regular.write_text('{"agents": {"list": []}}\n', encoding="utf-8")
    cfg_dir = tmp_path / "cfg_dir"
    cfg_dir.mkdir()

    side_effects = [
        patch.object(mod, "check_config", side_effect=AssertionError("check_config ran")),
        patch.object(mod, "check_filesystem", side_effect=AssertionError("check_fs ran")),
        patch.object(mod, "check_processes", side_effect=AssertionError("check_proc ran")),
        patch.object(mod, "check_docker_containers", side_effect=AssertionError("check_docker ran")),
        patch.object(mod, "fix_env", side_effect=AssertionError("fix_env ran")),
    ]
    for bad_arg in (
        f"{tmp_path / 'bad'}\x85.json",
        f"{regular}{os.sep}",
        str(cfg_dir),
        str(regular / "nested.json"),
    ):
        with side_effects[0], side_effects[1], side_effects[2], side_effects[3], side_effects[4]:
            with pytest.raises(SystemExit) as exc:
                mod.main(["--config", bad_arg, "--fix"])
        assert exc.value.code == 2
        capsys.readouterr()

    with pytest.raises(IsADirectoryError):
        mod.atomic_write_config(f"{regular}{os.sep}", {"ok": True})
    with pytest.raises(ValueError, match="non-directory ancestor"):
        mod.atomic_write_config(regular / "nested.json", {"ok": True})

    # Control-only OPENCLAW_CONFIG must not silently fall back to ~/.openclaw.
    monkeypatch.setenv("OPENCLAW_CONFIG", "\x85")
    with side_effects[0], side_effects[4], pytest.raises(SystemExit) as exc:
        mod.main(["--fix"])
    assert exc.value.code == 2


def test_symlink_to_directory_rejected_for_file_targets(tmp_path: Path) -> None:
    target_dir = tmp_path / "real_dir"
    target_dir.mkdir()
    link = tmp_path / "dir_link.json"
    try:
        link.symlink_to(target_dir, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    with pytest.raises(IsADirectoryError, match="is a directory"):
        config_paths.validate_file_target(link, raw=str(link), label="--config")

