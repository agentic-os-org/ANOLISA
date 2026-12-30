"""Regression tests for home validation in the remaining ClawEval path helpers."""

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

import run_task_compare
import setup_env

from ce_runner import batch_resume, grader_paths

HELPERS = [
    (batch_resume, batch_resume._has_available_home, batch_resume.normalize_resume_path, "~/resume"),
    (
        grader_paths,
        grader_paths._has_available_home,
        lambda raw: grader_paths.normalize_grader_file_path(raw, label="--session"),
        "~/trace.jsonl",
    ),
    (setup_env, setup_env._has_available_home, lambda raw: setup_env._expand_path(raw, label="--config"), "~/cfg"),
    (
        run_task_compare,
        run_task_compare._has_available_home,
        lambda raw: run_task_compare._expand_path(raw, label="path"),
        "~/cfg",
    ),
]


@pytest.fixture(
    params=HELPERS,
    ids=["batch_resume", "grader_paths", "setup_env", "run_task_compare"],
)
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

    monkeypatch.setattr(
        module,
        "os",
        SimpleNamespace(
            name="nt" if windows else "posix",
            path=path,
            environ=os.environ,
            getuid=lambda: 1,
            sep=path.sep,
            altsep=path.altsep,
            fspath=os.fspath,
            fsdecode=os.fsdecode,
            PathLike=os.PathLike,
        ),
    )
    monkeypatch.setattr(module, "Path", HomePath)


@pytest.mark.parametrize("value", [".", "relative/home", "~/home", "", "   "])
def test_valid_home_rejects_relative_posix_paths(helper, monkeypatch, value):
    module = helper[0]
    use_platform(monkeypatch, module, windows=False)
    assert not module._valid_home(value)


@pytest.mark.parametrize("value", [".", "relative", "C:relative", r"\rooted", r"\\server", "//server//"])
def test_valid_home_rejects_relative_or_incomplete_windows_paths(helper, monkeypatch, value):
    module = helper[0]
    use_platform(monkeypatch, module, windows=True)
    assert not module._valid_home(value)


@pytest.mark.parametrize("value", [r"C:\Users\me", r"\\server\share", "//server/share/"])
def test_valid_home_accepts_absolute_windows_paths(helper, monkeypatch, value):
    module = helper[0]
    use_platform(monkeypatch, module, windows=True)
    assert module._valid_home(value)


@pytest.mark.parametrize("home", [".", "relative/", "", "   "])
def test_posix_relative_or_blank_home_is_rejected(helper, monkeypatch, home):
    module, available, expand, raw = helper
    use_platform(monkeypatch, module, windows=False)
    monkeypatch.setenv("HOME", home)
    assert not available(raw)
    with pytest.raises(ValueError, match="home directory"):
        expand(raw)


@pytest.mark.parametrize(
    "env",
    [
        {"USERPROFILE": "relative"},
        {"HOMEDRIVE": "C:", "HOMEPATH": "relative"},
        {"HOMEPATH": r"\rooted"},
        {"USERPROFILE": r"\\server"},
        {"USERPROFILE": "//server//"},
    ],
)
def test_windows_relative_or_incomplete_home_is_rejected(helper, monkeypatch, env):
    module, available, expand, raw = helper
    use_platform(monkeypatch, module, windows=True)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert not available("~")
    with pytest.raises(ValueError, match="home directory"):
        expand(raw)


@pytest.mark.parametrize(
    "env",
    [
        {"USERPROFILE": r"C:\Users\me"},
        {"USERPROFILE": r"\\server\share"},
        {"HOMEDRIVE": "C:", "HOMEPATH": r"\Users\me"},
    ],
)
def test_windows_absolute_home_is_usable(helper, monkeypatch, env):
    module, available, _expand, _raw = helper
    use_platform(monkeypatch, module, windows=True)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert available("~")
