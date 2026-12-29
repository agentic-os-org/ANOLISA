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

"""Unit tests for init_config_defaults() subprocess timeout handling."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from ce_runner import _common


def test_init_config_defaults_passes_default_timeout(tmp_path: Path) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text("{}", encoding="utf-8")
    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch.object(_common.subprocess, "run", side_effect=fake_run):
        _common.init_config_defaults(cfg)

    assert captured["timeout"] == _common._CONFIG_INIT_TIMEOUT


def test_init_config_defaults_logs_warning_on_timeout(tmp_path: Path, capsys) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text("{}", encoding="utf-8")

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    with patch.object(_common.subprocess, "run", side_effect=fake_run):
        _common.init_config_defaults(cfg, timeout=5)

    assert "timed out after 5s" in capsys.readouterr().out
