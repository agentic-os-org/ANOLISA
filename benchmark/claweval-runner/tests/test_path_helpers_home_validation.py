"""Regression tests for home validation in the ClawEval path helpers."""

from __future__ import annotations

import ntpath
import os
import posixpath
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import comparison_paths  # noqa: E402
import config_paths  # noqa: E402
import probe_paths  # noqa: E402
import report_paths  # noqa: E402
import task_paths  # noqa: E402

HELPERS = [
    (config_paths, config_paths.has_available_home, config_paths.expand_config_path),
    (task_paths, task_paths.has_available_home, lambda raw: task_paths.expand_script_path(raw, label="task")),
    (comparison_paths, comparison_paths._has_available_home, lambda raw: comparison_paths.expand_validated_path(raw, label="cmp")),
    (probe_paths, probe_paths.has_available_home, probe_paths.expand_config_path),
    (report_paths, report_paths.has_available_home, lambda raw: report_paths.expand_report_path(raw, flag="--out")),
]


@pytest.fixture(params=HELPERS, ids=["config", "task", "comparison", "probe", "report"])
def helper(request, monkeypatch):
    for key in ("USERPROFILE", "HOMEPATH", "HOMEDRIVE", "HOME"):
        monkeypatch.delenv(key, raising=False)
    return request.param


def use_platform(monkeypatch, module, windows):
    path = ntpath if windows else posixpath

    class HomePath(PureWindowsPath if windows else PurePosixPath):
        @classmethod
        def home(cls):
            expanded = path.expanduser("~")
            if expanded == "~":
                raise RuntimeError("no home")
            return cls(expanded)

        @classmethod
        def cwd(cls):
            return cls(os.getcwd())

    monkeypatch.setattr(module, "os", SimpleNamespace(
        name="nt" if windows else "posix", path=path, environ=os.environ, getuid=lambda: 1,
        sep=path.sep, altsep=path.altsep, fspath=os.fspath, fsdecode=os.fsdecode, PathLike=os.PathLike,
    ))
    monkeypatch.setattr(module, "Path", HomePath)
    if module is report_paths:
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32" if windows else "linux"))


@pytest.mark.parametrize("home", ["relative/", "", "   "])
def test_posix_relative_or_blank_home_is_rejected(helper, monkeypatch, home):
    module, available, expand = helper
    use_platform(monkeypatch, module, windows=False)
    monkeypatch.setenv("HOME", home)
    assert not available("~/file")
    with pytest.raises(ValueError, match="home directory"):
        expand("~/file")


@pytest.mark.parametrize("env", [
    {"USERPROFILE": "relative"},
    {"HOMEDRIVE": "C:", "HOMEPATH": "relative"},
    {"HOMEPATH": r"\rooted"},
    {"USERPROFILE": r"\\server"},
    {"USERPROFILE": "//server//"},
])
def test_windows_requires_absolute_complete_home(helper, monkeypatch, env):
    module, available, expand = helper
    use_platform(monkeypatch, module, windows=True)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert not available("~")
    with pytest.raises(ValueError, match="home directory"):
        expand(r"~\out")


@pytest.mark.parametrize(("env", "expected"), [
    ({"HOME": "C:\\home\\"}, "C:/home/file"),
    ({"HOMEDRIVE": "C:", "HOMEPATH": "\\home\\"}, "C:/home/file"),
    ({"USERPROFILE": r"C:\home"}, "C:/home/file"),
    ({"USERPROFILE": "//server/share/"}, "//server/share/file"),
])
def test_windows_absolute_home_sources_expand(helper, monkeypatch, env, expected):
    module, available, expand = helper
    use_platform(monkeypatch, module, windows=True)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert available("~/file")
    assert expand("~/file") == PureWindowsPath(expected)


@pytest.mark.parametrize("key", ["HOME", "USERPROFILE"])
@pytest.mark.parametrize("raw", ["~/D:/output", r"~\D:\output"])
def test_windows_home_suffix_cannot_switch_drives(helper, monkeypatch, key, raw):
    module, _, expand = helper
    use_platform(monkeypatch, module, windows=True)
    monkeypatch.setenv(key, r"C:\home")
    with pytest.raises(ValueError, match="drive after"):
        expand(raw)


def test_relative_account_home_is_rejected(helper, monkeypatch):
    module, available, expand = helper
    use_platform(monkeypatch, module, windows=False)
    account = SimpleNamespace(pw_dir="relative")
    monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace(getpwnam=lambda name: account, getpwuid=lambda uid: account))
    assert not available("~other/file")
    with pytest.raises(ValueError, match="home directory"):
        expand("~other/file")


def test_home_check_requires_a_tilde_reference(helper, monkeypatch):
    module, available, _ = helper
    use_platform(monkeypatch, module, windows=False)
    monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace(getpwnam=lambda name: SimpleNamespace(pw_dir="/home/valid")))
    assert not available("other")
    assert not available("~other\n")


def test_account_lookup_failure_is_a_home_error(helper, monkeypatch):
    module, available, expand = helper
    use_platform(monkeypatch, module, windows=False)

    def unavailable(name):
        raise OSError("lookup failed")

    monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace(getpwnam=unavailable))
    assert not available("~other")
    with pytest.raises(ValueError, match="home directory"):
        expand("~other/file")


def test_expanduser_failure_is_a_home_error(helper, monkeypatch):
    module, _, expand = helper
    use_platform(monkeypatch, module, windows=False)
    monkeypatch.setenv("HOME", "/home")

    def unavailable(raw):
        raise OSError("lookup failed")

    monkeypatch.setattr(posixpath, "expanduser", unavailable)
    with pytest.raises(ValueError, match="home directory"):
        expand("~/file")
