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

"""Regression tests for OPENCLAW_CONFIG tilde/whitespace/runtime resolution."""

from __future__ import annotations

import builtins
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import _common, agent, batch_runner  # noqa: E402


def _set_fake_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


def test_common_openclaw_config_expands_tilde_preserves_spaces_and_falls_back_on_blank(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_fake_home(monkeypatch, tmp_path)
    expected = os.path.expanduser("~/iso/openclaw.json")
    default_cfg = str(Path.home() / ".openclaw" / "openclaw.json")

    monkeypatch.setenv("OPENCLAW_CONFIG", "~/iso/openclaw.json")
    assert _common._default_openclaw_config() == expected
    assert _common._resolve_openclaw_config_path() == expected

    monkeypatch.setenv("OPENCLAW_CONFIG", "  literal/openclaw.json  ")
    assert _common._default_openclaw_config() == "  literal/openclaw.json  "

    monkeypatch.setenv("OPENCLAW_CONFIG", "   \t  ")
    with pytest.raises(ValueError, match="control characters"):
        _common._default_openclaw_config()

    monkeypatch.setenv("OPENCLAW_CONFIG", "   ")
    assert _common._default_openclaw_config() == default_cfg
    assert _common._resolve_openclaw_config_path() == default_cfg

    monkeypatch.setattr(_common, "OPENCLAW_CONFIG", "~/override/openclaw.json")
    assert _common._resolve_openclaw_config_path() == os.path.expanduser(
        "~/override/openclaw.json"
    )

    monkeypatch.setattr(_common, "OPENCLAW_CONFIG", "   ")
    assert _common._resolve_openclaw_config_path() == default_cfg


def test_init_config_defaults_expands_tilde_config_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_fake_home(monkeypatch, tmp_path)
    recorded_cmds: list[list[str]] = []
    monkeypatch.setattr(
        _common.subprocess,
        "run",
        lambda cmd, **_kw: (recorded_cmds.append(list(cmd)), SimpleNamespace(returncode=0, stdout="", stderr=""))[1],
    )
    _common.init_config_defaults("~/trimmed/openclaw.json")
    assert recorded_cmds == [[
        _common._PYTHON,
        os.path.join(_common._SCRIPTS_DIR, "configure_openclaw.py"),
        f"--config={os.path.expanduser('~/trimmed/openclaw.json')}",
    ]]


def test_batch_runner_uses_dynamically_resolved_tilde_openclaw_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_fake_home(monkeypatch, tmp_path)
    expected_cfg = os.path.expanduser("~/batch-iso/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG", "~/batch-iso/openclaw.json")

    tasks_dir = tmp_path / "tasks"
    task_dir = tasks_dir / "T001_demo"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text("task_id: T001_demo\nprompt:\n  text: hi\n", encoding="utf-8")
    trace_dir = tmp_path / "trace_out"
    trace_dir.mkdir()
    seen: list[tuple[str, str]] = []

    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _p: str(trace_dir))
    monkeypatch.setattr(batch_runner, "ensure_user_session_persistent", lambda: None)
    monkeypatch.setattr(batch_runner, "find_missing_fixtures", lambda _d: {})
    monkeypatch.setattr(batch_runner, "stop_gateway", lambda *_a, **_kw: None)
    monkeypatch.setattr(batch_runner, "cleanup_mock_services", lambda: 0)
    monkeypatch.setattr(batch_runner, "kill_mcp_bridges", lambda *_a, **_kw: 0)
    monkeypatch.setattr(batch_runner, "reap_orphan_agent_processes", lambda **_kw: None)
    monkeypatch.setattr(batch_runner, "start_mock_services_with_offset", lambda *_a, **_kw: None)
    monkeypatch.setattr(batch_runner, "reset_services_with_offset", lambda *_a, **_kw: None)
    monkeypatch.setattr(batch_runner.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        batch_runner, "check_gateway", lambda cp: (seen.append(("check_gateway", cp)), 18789)[1]
    )
    monkeypatch.setattr(
        batch_runner,
        "setup_parallel_workers",
        lambda task_yamls, _p, cp, sandbox_image=None: (
            seen.append(("setup_parallel_workers", cp)),
            {"task_slots": {task_yamls[0]: {"task_id": "T001_demo", "port_offset": 0, "agent_id": "claweval-t001_demo"}}},
        )[1],
    )
    monkeypatch.setattr(
        batch_runner, "restart_gateway", lambda cp, _port: (seen.append(("restart_gateway", cp)), False)[1]
    )
    monkeypatch.setattr(
        batch_runner,
        "cleanup_parallel_workers",
        lambda cp, _si, skip_dirs=False: seen.append(("cleanup_parallel_workers", cp)),
    )

    args = SimpleNamespace(
        tasks_dir=str(tasks_dir), tag=None, range=None, filter=None, prefix=None,
        parallel=1, grade_parallel=1, chunk_size=1, config=None, timeout=30, trials=1,
        sandbox_image=None, tasks_file=None, tasks_string=None, dry_run=False,
        resume_from=None, retry_failed=False, trace_prefix="openclaw", skip_preflight=True,
    )
    creds = {"api_key": "k", "base_url": "http://127.0.0.1:9999/v1", "model": "m", "model_id": "m"}
    monkeypatch.setenv("JUDGE_API_KEY", "k")
    monkeypatch.setenv("MODEL_API_KEY", "k")

    with pytest.raises(SystemExit) as exc:
        batch_runner.run_batch(
            args,
            get_judge_config=lambda _c: creds,
            get_model_config=lambda _c: creds,
            get_user_agent_config=lambda _c: creds,
            discover_tasks=lambda *_a, **_kw: [str(task_dir)],
        )

    assert exc.value.code == 1
    assert seen == [
        ("check_gateway", expected_cfg),
        ("setup_parallel_workers", expected_cfg),
        ("restart_gateway", expected_cfg),
        ("cleanup_parallel_workers", expected_cfg),
        ("restart_gateway", expected_cfg),
    ]

    monkeypatch.setattr(batch_runner, "OPENCLAW_CONFIG", "  ~/patched-batch/openclaw.json  ")
    assert batch_runner._resolve_batch_openclaw_config() == os.path.expanduser("~/patched-batch/openclaw.json")
    monkeypatch.setattr(batch_runner, "OPENCLAW_CONFIG", "   ")
    monkeypatch.setenv("OPENCLAW_CONFIG", "   ")
    assert batch_runner._resolve_batch_openclaw_config() == str(Path.home() / ".openclaw" / "openclaw.json")


def test_agent_multimodal_api_resolves_runtime_tilde_config_and_reads_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_fake_home(monkeypatch, tmp_path)
    cfg_path = tmp_path / "agent-iso" / "openclaw.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(
        json.dumps(
            {"meta": {"note": "中文配置"}, "gateway": {"port": 18799, "auth": {"token": "utf8-token"}}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENCLAW_CONFIG", "~/agent-iso/openclaw.json")

    seen_request: dict[str, object] = {}
    response = MagicMock(headers={"content-type": "text/event-stream"})
    response.read.return_value = b"data: [DONE]\n\n"
    stream_cm = MagicMock()
    stream_cm.__enter__.return_value = response
    client = MagicMock()
    client.__enter__.return_value = client
    client.stream.side_effect = lambda m, u, **kw: (seen_request.update(method=m, url=u, headers=kw.get("headers")), stream_cm)[1]

    real_open = builtins.open

    def _require_utf8_open(file, *args, **kwargs):
        if Path(file) == cfg_path and kwargs.get("encoding") != "utf-8":
            raise AssertionError(f"Expected encoding='utf-8' when opening {file}")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _require_utf8_open)
    monkeypatch.setattr(agent.httpx, "Client", lambda **_kw: client)
    monkeypatch.setattr(agent, "_max_updated_at_for_prefix", lambda *_a: 0)
    monkeypatch.setattr(agent, "_find_new_session_by_timestamp", lambda *_a: "/tmp/s.jsonl")

    session_file = agent._run_first_turn_via_api(
        "describe image", [], [], timeout=30, agent_id="claweval-m001", task_dir=str(tmp_path)
    )
    assert session_file == "/tmp/s.jsonl"
    assert seen_request["url"] == "http://127.0.0.1:18799/v1/chat/completions"
    assert seen_request["headers"] == {"Authorization": "Bearer utf8-token", "Content-Type": "application/json"}

    monkeypatch.setattr(agent, "OPENCLAW_CONFIG", "  ~/patched-agent/openclaw.json  ")
    assert agent._resolve_agent_openclaw_config() == os.path.expanduser("~/patched-agent/openclaw.json")
