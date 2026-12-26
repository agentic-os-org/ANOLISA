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

"""Regression tests for disabling the heartbeat without dropping its settings."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "configure_openclaw.py"
SETTINGS = {
    "target": "last",
    "prompt": "检查 inbox",
    "activeHours": {"start": "08:00", "end": "18:00", "days": [1, 2], "extra": {"ratio": 0.1}},
    "includeReasoning": False,
    "model": None,
}


def _run(config: Path) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(config.parent),
        "USERPROFILE": str(config.parent),
        "PATH": os.defpath,
        "PYTHONUTF8": "1",
    }
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--config", str(config)],
        env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )


def _configure(config: Path, defaults: dict) -> tuple[dict, str]:
    config.write_text(
        json.dumps({"agents": {"defaults": defaults}}, ensure_ascii=False), encoding="utf-8"
    )
    result = _run(config)
    assert result.returncode == 0, result.stderr
    saved = json.loads(config.read_text(encoding="utf-8"))
    return saved["agents"]["defaults"], result.stdout


@pytest.mark.parametrize(
    ("every", "old"),
    [({"every": "30m"}, "30m"), ({"every": "0m"}, "0m"), ({"every": None}, "None"), ({}, "not set")],
    ids=["enabled", "already-disabled", "null-every", "no-every"],
)
def test_heartbeat_settings_are_kept(tmp_path: Path, every: dict, old: str) -> None:
    config = tmp_path / "openclaw.json"

    defaults, output = _configure(config, {"heartbeat": {**every, **SETTINGS}})

    assert defaults["heartbeat"] == {**SETTINGS, "every": "0m"}
    assert f"agents.defaults.heartbeat.every: {old} -> '0m'" in output

    first = config.read_bytes()
    assert _run(config).returncode == 0
    assert config.read_bytes() == first


@pytest.mark.parametrize(
    ("section", "old"),
    [
        ({}, "not set"),
        ({"heartbeat": {}}, "not set"),
        ({"heartbeat": None}, "None"),
        ({"heartbeat": False}, "False"),
        ({"heartbeat": "30m"}, "30m"),
        ({"heartbeat": ["30m"]}, "['30m']"),
    ],
    ids=["missing", "empty", "null", "false", "string", "list"],
)
def test_missing_or_malformed_heartbeat_is_replaced(
    tmp_path: Path, section: dict, old: str
) -> None:
    defaults, output = _configure(tmp_path / "openclaw.json", section)

    assert defaults["heartbeat"] == {"every": "0m"}
    assert f"agents.defaults.heartbeat.every: {old} -> '0m'" in output


def test_unsafe_number_in_heartbeat_is_still_refused(tmp_path: Path) -> None:
    config = tmp_path / "openclaw.json"
    content = b'{"agents": {"defaults": {"heartbeat": {"every": "30m", "ratio": 1e-400}}}}\n'
    config.write_bytes(content)

    result = _run(config)

    assert result.returncode == 1
    assert "cannot be rewritten without changing its value" in result.stderr
    assert config.read_bytes() == content
