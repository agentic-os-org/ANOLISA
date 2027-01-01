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

"""Unit tests for uv --version timeout handling in scripts/setup_env.py."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "setup_env.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("setup_env_uv_timeout_mod", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_ensure_uv_passes_timeout_to_initial_check() -> None:
    mod = _load_mod()
    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        return subprocess.CompletedProcess(cmd, 0, stdout="uv 0.6.0\n", stderr="")

    with patch.object(mod.subprocess, "run", side_effect=fake_run):
        mod.ensure_uv()

    assert captured["timeout"] == mod._UV_CHECK_TIMEOUT


def test_ensure_uv_exits_on_post_install_version_timeout() -> None:
    mod = _load_mod()
    calls = {"n": 0}

    def fake_subproc(cmd, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise FileNotFoundError()
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    with (
        patch.object(mod.subprocess, "run", side_effect=fake_subproc),
        patch.object(mod, "run", return_value=subprocess.CompletedProcess([], 0, "", "")),
        patch.object(mod.shutil, "which", return_value="/usr/local/bin/uv"),
        pytest.raises(SystemExit) as exc_info,
    ):
        mod.ensure_uv(check_timeout=3)

    assert exc_info.value.code == 1
