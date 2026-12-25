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

"""Regression tests for deeply nested OpenClaw JSON configurations."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "configure_openclaw.py"
DEEP_DEPTH = max(10000, sys.getrecursionlimit() * 2 + 100)


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("configure_openclaw_deep", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _deep_json(depth: int = DEEP_DEPTH) -> bytes:
    return ('{"nested":' + "[" * depth + "]" * depth + "}").encode("utf-8")


def _run(config_path: Path, *, use_env: bool = False) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "CE_RESERVE_TOKENS"}
    args = [sys.executable, str(SCRIPT)]
    if use_env:
        env["OPENCLAW_CONFIG"] = str(config_path)
    else:
        args += ["--config", str(config_path)]
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize("use_env", [False, True], ids=["cli", "env"])
def test_deep_json_config_is_reported_without_a_traceback(
    tmp_path: Path, use_env: bool
) -> None:
    config_path = tmp_path / "openclaw.json"
    original = _deep_json()
    config_path.write_bytes(original)

    result = _run(config_path, use_env=use_env)

    assert "Traceback" not in result.stderr
    if result.returncode == 1:
        assert "Updated" not in result.stdout
        assert (
            "failed to load" in result.stderr
            or "failed to write" in result.stderr
            or "expected JSON object" in result.stderr
        )
        assert config_path.read_bytes() == original
        assert [path.name for path in tmp_path.iterdir()] == ["openclaw.json"]
    else:
        assert result.returncode == 0
        assert "Updated" in result.stdout
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        assert saved["agents"]["defaults"]["params"]["temperature"] == 0


def test_recursion_error_while_loading_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_module()
    config_path = tmp_path / "openclaw.json"
    original = b'{"gateway": {"port": 19000}}\n'
    config_path.write_bytes(original)

    def fail_load(*args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(module.json, "load", fail_load)
    with pytest.raises(SystemExit) as stopped:
        module.main(["--config", str(config_path)])

    assert stopped.value.code == 1
    captured = capsys.readouterr()
    assert "failed to load" in captured.err
    assert "nested too deeply to rewrite" in captured.err
    assert "Traceback" not in captured.err
    assert config_path.read_bytes() == original


def test_ordinary_config_still_updates(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(
        json.dumps({"gateway": {"port": 19000}}), encoding="utf-8"
    )

    result = _run(config_path)

    assert result.returncode == 0, result.stderr
    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["gateway"]["port"] == 19000
    assert saved["agents"]["defaults"]["params"]["temperature"] == 0
    assert "Updated" in result.stdout
