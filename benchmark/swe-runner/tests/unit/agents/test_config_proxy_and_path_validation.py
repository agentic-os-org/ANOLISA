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

"""Regression tests for shared path validation, OpenClaw config, and Headroom proxy URLs."""

from __future__ import annotations

import errno
import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from swe_runner.agents.openclaw import config as oc_config
from swe_runner.agents.openclaw.headroom_proxy import _validate_http_proxy_url, resolve_proxy_url
from swe_runner.common.dataset_registry import _has_available_home, expand_home_path, resolve_dataset_source
from swe_runner.common.path_validation import (
    NonDirectoryPathError,
    resolve_directory_path,
    resolve_file_path,
    resolve_filesystem_path,
    resolve_io_path,
)


def _set_home_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for key in ("USERPROFILE", "HOMEPATH", "HOME"):
        monkeypatch.setenv(key, value)


def _fake_symlink_lstat(target: Path) -> Callable[..., object]:
    real_lstat = os.lstat

    def _lstat(path: object, *args: object, **kwargs: object) -> object:
        if Path(os.fsdecode(path)) == target:  # type: ignore[arg-type]
            return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)
        return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

    return _lstat


def test_path_validation_rejects_broken_symlinks_dir_syntax_and_cc_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    _set_home_env(monkeypatch, str(home))
    for cc_only in ("\t", "\n", "\u0085", "\u009b"):
        for fn in (lambda v: resolve_io_path(v, label="target"), expand_home_path, resolve_dataset_source):
            with pytest.raises(ValueError, match="control characters"):
                fn(cc_only)
    for dir_syntax in (".", "..", "~", f"missing{os.sep}.", f"missing{os.sep}..", f"file.json{os.sep}"):
        with pytest.raises(ValueError, match="file path"):
            resolve_file_path(dir_syntax, label="cfg")
    broken = tmp_path / "broken-link"
    with patch("os.lstat", side_effect=_fake_symlink_lstat(broken)):
        with pytest.raises(ValueError, match="broken symlink"):
            resolve_file_path(broken, label="cfg")
        with pytest.raises(NonDirectoryPathError, match="broken symlink"):
            resolve_directory_path(broken, label="state")
        with pytest.raises(ValueError, match="broken symlink"):
            resolve_filesystem_path(broken, label="dataset")
    assert resolve_file_path("./~/cfg.json", label="cfg") == tmp_path / "~" / "cfg.json"
    assert str(resolve_file_path(" spaced.json ", label="cfg")) == " spaced.json "


def test_dataset_registry_anchors_windows_tilde_user_and_rejects_cc_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    platform = SimpleNamespace(name="nt", sep="\\", altsep="/", environ=os.environ, fspath=os.fspath)
    monkeypatch.setattr("swe_runner.common.dataset_registry.os", platform)
    monkeypatch.setenv("USERPROFILE", r"C:\Users\alice")
    monkeypatch.delenv("HOMEPATH", raising=False)
    assert _has_available_home("~/data.jsonl") is True and _has_available_home("~other/data.jsonl") is False
    assert expand_home_path("~other/data.jsonl") == tmp_path / "~other" / "data.jsonl"
    monkeypatch.setenv("USERPROFILE", "C:\\Users\\bad\u0085home")
    assert _has_available_home("~") is False
    monkeypatch.delenv("USERPROFILE")
    monkeypatch.setenv("HOMEPATH", r"\Users\alice")
    monkeypatch.setenv("HOMEDRIVE", "C:\x1b")
    assert _has_available_home("~") is False
    platform.name = "posix"
    platform.sep = "/"
    platform.altsep = None
    monkeypatch.setenv("HOME", "/home/bad\u009buser")
    assert _has_available_home("~/data.jsonl") is False


def test_openclaw_config_validates_state_dirs_config_targets_and_c1_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("OPENCLAW_CONFIG_PATH", "OPENCLAW_STATE_DIR", "OPENCLAW_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    home, blocker = tmp_path / "home", tmp_path / "blocker"
    home.mkdir()
    blocker.write_text("file", encoding="utf-8")
    _set_home_env(monkeypatch, str(home))
    for bad_env in ("\u0085", "\u009b", "\x0b", "\x1b"):
        monkeypatch.setenv("OPENCLAW_STATE_DIR", bad_env)
        with pytest.raises(RuntimeError, match="control characters"):
            oc_config.resolve_openclaw_state_dir()
        monkeypatch.delenv("OPENCLAW_STATE_DIR")
        monkeypatch.setenv("OPENCLAW_CONFIG_PATH", bad_env)
        with pytest.raises(RuntimeError, match="control characters"):
            oc_config.resolve_openclaw_config_path()
        monkeypatch.delenv("OPENCLAW_CONFIG_PATH")
    for bad_state in (blocker, blocker / "nested"):
        monkeypatch.setenv("OPENCLAW_STATE_DIR", str(bad_state))
        with pytest.raises(RuntimeError, match="Invalid OPENCLAW_STATE_DIR"):
            oc_config.resolve_openclaw_state_dir()
    monkeypatch.delenv("OPENCLAW_STATE_DIR")
    for bad_cfg in (blocker / "openclaw.json", f"openclaw.json{os.sep}", f"missing{os.sep}.", "~"):
        with pytest.raises(RuntimeError, match="Invalid OpenClaw config path"):
            oc_config.load_openclaw_config(bad_cfg)  # type: ignore[arg-type]
    broken = tmp_path / "broken-openclaw.json"
    with patch("os.lstat", side_effect=_fake_symlink_lstat(broken)), pytest.raises(RuntimeError, match="broken symlink"):
        oc_config.load_openclaw_config(broken)
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "  \t\n  ")
    assert oc_config.resolve_openclaw_config_path_from_env() is None
    assert oc_config.resolve_openclaw_config_path() == home / ".openclaw" / "openclaw.json"
    assert oc_config.resolve_openclaw_config_path("./~/openclaw.json") == tmp_path / "~" / "openclaw.json"
    assert str(oc_config.resolve_openclaw_config_path(" spaced.json ")) == " spaced.json "


def test_headroom_proxy_rejects_leading_c0_c1_controls_and_broken_symlink_keeps_eloop(tmp_path: Path) -> None:
    bad_urls = (
        "\nhttp://127.0.0.1:8803", "\thttp://127.0.0.1:8803", "http://127.0.0.1:8803\r\n",
        "\u0085http://127.0.0.1:8803", "http://127.0.0.1:8803\u009b", "http://127.0.0.1:8803/\u0085api",
    )
    for bad_url in bad_urls:
        assert _validate_http_proxy_url(bad_url) == (None, "proxy_url contains whitespace or control characters")
    assert _validate_http_proxy_url("  http://127.0.0.1:8803/  ") == ("http://127.0.0.1:8803", None)
    broken = tmp_path / "broken-cfg.json"
    with patch("os.lstat", side_effect=_fake_symlink_lstat(broken)), pytest.raises(ValueError, match="broken symlink"):
        resolve_proxy_url(broken)
    loop, real_stat = tmp_path / "loop-cfg.json", os.stat

    def _eloop_stat(path: object, *args: object, **kwargs: object) -> object:
        if Path(os.fsdecode(path)) == loop:  # type: ignore[arg-type]
            raise OSError(errno.ELOOP, "Too many levels of symbolic links")
        return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

    with patch("os.lstat", side_effect=_fake_symlink_lstat(loop)), patch("os.stat", side_effect=_eloop_stat):
        assert resolve_proxy_url(loop) is None
    valid_cfg = tmp_path / "openclaw.json"
    valid_cfg.write_text(
        json.dumps({"plugins": {"entries": {"headroom": {"config": {"proxyUrl": " http://127.0.0.1:8803 "}}}}}),
        encoding="utf-8",
    )
    assert resolve_proxy_url(valid_cfg) == "http://127.0.0.1:8803"
