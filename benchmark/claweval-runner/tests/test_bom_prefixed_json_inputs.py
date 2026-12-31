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

"""Regression tests for UTF-8 BOM-prefixed ClawEval JSON inputs.

Covers the readers that opened JSON files with ``encoding="utf-8"`` and
therefore rejected or silently ignored a BOM written by Windows PowerShell
or an editor that preserves the BOM:

- ``src/ce_runner/session_files.py`` (``sessions.json`` session index)
- ``scripts/configure_openclaw.py`` (OpenClaw config rewrite)
- ``scripts/prompt_task.py`` (OpenClaw config for the HTTP prompt helper)
- ``scripts/run_integration_test.py`` (batch results and summary checks)
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner.session_files import SessionSnapshot


def _write_bom_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8-sig")


def _load_script(monkeypatch: pytest.MonkeyPatch, script_name: str, module_name: str) -> ModuleType:
    script_path = SCRIPTS_DIR / script_name
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module


def test_session_snapshot_rejects_conflict_with_bom_prefixed_index(tmp_path: Path) -> None:
    index = tmp_path / "sessions.json"
    index.write_text(
        json.dumps({"agent:main:openai:turn": {"sessionId": "old", "updatedAt": 42}}),
        encoding="utf-8",
    )
    snapshot = SessionSnapshot(tmp_path)
    custom = tmp_path / "custom.jsonl"
    custom.write_text(json.dumps({"type": "session", "id": "other"}) + "\n", encoding="utf-8")
    os.utime(custom, (1, 1))
    _write_bom_json(
        index, {"agent:main:openai:turn": {"sessionId": "current", "updatedAt": 43}}
    )

    assert snapshot.latest() == ""


def test_configure_openclaw_rewrites_bom_prefixed_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "openclaw.json"
    _write_bom_json(
        config,
        {
            "models": {
                "providers": {
                    "dashscope": {"models": [{"id": "qwen-plus", "contextWindow": 64000}]}
                }
            }
        },
    )
    module = _load_script(monkeypatch, "configure_openclaw.py", "bom_configure_openclaw_test")

    module.main(["--config", str(config)])

    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["models"]["providers"]["dashscope"]["models"][0]["contextWindow"] == 256000
    assert saved["gateway"]["port"] == 18789


@pytest.fixture
def prompt_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    common = ModuleType("ce_runner._common")
    config = tmp_path / "config.json"
    _write_bom_json(config, {"gateway": {"port": 1234, "auth": {"token": "offline"}}})
    common.OPENCLAW_CONFIG = str(config)
    common._REPO_DIR = tmp_path
    common.load_task_yaml = lambda *args: {}
    common.log = lambda *args: None
    sessions = tmp_path / "agent/sessions"
    sessions.mkdir(parents=True)
    common._agent_sessions_dir = lambda agent_id: str(sessions)
    infra = ModuleType("ce_runner.infra")
    for name in (
        "configure_tools",
        "cleanup_mock_services",
        "kill_mcp_bridges",
        "reset_services",
        "start_mock_services",
        "restart_gateway",
        "cleanup_config",
        "check_gateway",
    ):
        setattr(infra, name, lambda *args: pytest.fail("prompt helper must not set up infrastructure"))
    package = ModuleType("ce_runner")
    package.__path__ = [str(REPO_ROOT / "src/ce_runner")]
    monkeypatch.setitem(sys.modules, "ce_runner", package)
    monkeypatch.setitem(sys.modules, "ce_runner._common", common)
    monkeypatch.setitem(sys.modules, "ce_runner.infra", infra)
    monkeypatch.setattr(sys, "path", list(sys.path))
    path = SCRIPTS_DIR / "prompt_task.py"
    spec = importlib.util.spec_from_file_location("bom_prompt_task_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []

    def posted(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(httpx, "post", posted)
    return module, calls


def test_prompt_task_reads_bom_prefixed_config(prompt_session) -> None:
    module, calls = prompt_session

    assert module._send_prompt("hello", "agent", 10) == ""
    assert calls[0][0][0] == "http://127.0.0.1:1234/v1/chat/completions"
    assert calls[0][1]["headers"]["Authorization"] == "Bearer offline"


def test_run_integration_accepts_bom_prefixed_batch_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS_DIR))
    import run_integration_test as integration

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _write_bom_json(
        run_dir / "batch_results.json",
        [{"task_id": "T001", "trials": [{"trial": 1, "passed": True}]}],
    )
    _write_bom_json(run_dir / "batch_summary.json", {"pass_hat_1": 1, "pass_at_1": 1})

    assert integration._check_batch_artifacts(run_dir, ["T001"], 1) is True
