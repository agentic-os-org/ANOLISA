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

"""Regression tests for deeply nested ClawEval config and task YAML."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
SRC = REPO / "src"
for _path in (str(SRC), str(SCRIPTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import report_evidence

from ce_runner import _common, infra

DEEP_DEPTH = 50000


def _deep_json(depth: int = DEEP_DEPTH) -> bytes:
    return ('{"nested":' + "[" * depth + "]" * depth + "}").encode("utf-8")


def _deep_yaml(depth: int = DEEP_DEPTH) -> bytes:
    return ("nested: " + "[" * depth + "]" * depth + "\n").encode("utf-8")


def _load_script(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_script(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


def _stub_host_probes(module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_fix_processes", list)
    monkeypatch.setattr(module, "_fix_docker_containers", list)
    monkeypatch.setattr(module, "_fix_filesystem", lambda *args, **kwargs: [])
    monkeypatch.setattr(module, "check_filesystem", lambda *args, **kwargs: [])
    monkeypatch.setattr(module, "check_processes", list)
    monkeypatch.setattr(module, "check_docker_containers", list)


def test_check_and_fix_report_deep_json_without_raising(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_script("check_openclaw_env_deep", "check_openclaw_env.py")
    config_path = tmp_path / "openclaw.json"
    original = _deep_json()
    config_path.write_bytes(original)
    monkeypatch.setattr(module, "OPENCLAW_CONFIG", config_path)
    _stub_host_probes(module, monkeypatch)

    assert module.check_config() == [
        f"config is nested too deeply to inspect ({config_path})"
    ]
    assert module.fix_env() is False
    output = capsys.readouterr().out
    assert "nested too deeply to inspect" in output
    assert "skipping config cleanup" in output
    assert config_path.read_bytes() == original


def test_check_cli_reports_deep_json_without_traceback(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    original = _deep_json()
    config_path.write_bytes(original)

    result = _run_script("check_openclaw_env.py", "--config", str(config_path))

    assert result.returncode == 1
    assert "Traceback" not in result.stdout
    assert "Traceback" not in result.stderr
    assert "nested too deeply to inspect" in result.stdout
    assert config_path.read_bytes() == original


def test_fix_env_reports_deep_serialization_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_script("check_openclaw_env_deep_write", "check_openclaw_env.py")
    config_path = tmp_path / "openclaw.json"
    original = json.dumps({"agents": {"list": [{"id": "claweval-T1"}]}}).encode("utf-8")
    config_path.write_bytes(original)
    monkeypatch.setattr(module, "OPENCLAW_CONFIG", config_path)
    _stub_host_probes(module, monkeypatch)

    def _raise_recursion(*args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(module.json, "dumps", _raise_recursion)

    assert module.fix_env() is False
    output = capsys.readouterr().out
    assert "Failed to write config" in output
    assert "nested too deeply to serialize" in output
    assert config_path.read_bytes() == original


def test_config_and_task_loaders_reject_deep_input(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_bytes(_deep_json())
    task_path = tmp_path / "task.yaml"
    task_path.write_bytes(_deep_yaml())

    with pytest.raises(ValueError, match="nested too deeply to rewrite"):
        _common.load_config_for_update(config_path)
    with pytest.raises(ValueError, match="nested too deeply to load"):
        _common.load_task_yaml(str(task_path))


def test_atomic_write_config_rejects_deep_mapping_without_writing(
    tmp_path: Path,
) -> None:
    nested: list = []
    for _ in range(DEEP_DEPTH):
        nested = [nested]
    target = tmp_path / "openclaw.json"

    with pytest.raises(ValueError, match="nested too deeply to serialize"):
        _common.atomic_write_config(target, {"nested": nested})

    assert list(tmp_path.iterdir()) == []


def test_load_config_for_update_accepts_bom_prefixed_config(tmp_path):
    config_path = tmp_path / "openclaw.json"
    payload = {"gateway": {"port": 18789}}
    config_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))
    assert _common.load_config_for_update(config_path) == payload


def test_restart_gateway_rejects_deep_config_before_openclaw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_bytes(_deep_json())
    calls: list[object] = []
    monkeypatch.setattr(
        infra.subprocess, "run", lambda *args, **kwargs: calls.append(args)
    )

    with pytest.raises(RuntimeError, match="nested too deeply to restart") as exc_info:
        infra.restart_gateway(str(config_path), 18789)

    assert not isinstance(exc_info.value, infra.UserBusError)
    assert calls == []


def test_restart_gateway_wraps_rewrite_errors_as_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(json.dumps({"gateway": {"port": 18789}}), encoding="utf-8")
    monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(infra, "_check_user_bus", lambda env: None)

    def _raise_value_error(*args, **kwargs):
        raise ValueError(
            "cannot write OpenClaw config: it is nested too deeply to serialize"
        )

    monkeypatch.setattr(infra, "atomic_write_config", _raise_value_error)
    calls: list[object] = []
    monkeypatch.setattr(
        infra.subprocess, "run", lambda *args, **kwargs: calls.append(args)
    )

    with pytest.raises(RuntimeError, match="cannot rewrite OpenClaw config to restart"):
        infra.restart_gateway(str(config_path), 18789)

    assert calls == []


def test_summarize_results_reports_deep_config_yaml(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_bytes(_deep_yaml())

    result = _run_script("summarize_results.py", "--config", str(config_path))

    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert "YAML is nested too deeply to load" in result.stderr


def test_report_evidence_rejects_deep_task_yaml(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001_deep"
    task_dir.mkdir()
    (task_dir / "task.yaml").write_bytes(_deep_yaml())

    with pytest.raises(ValueError, match="nested too deeply to load"):
        report_evidence.load_task_info("T001_deep", str(tmp_path))
    with pytest.raises(ValueError, match="nested too deeply to load"):
        report_evidence.index_report_tasks(str(tmp_path), {"T001_deep"})
    assert report_evidence.index_report_tasks(str(tmp_path), {"other"}) == {}


def _run_sandbox_restart_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    config_path: Path | None = None,
    restart_error: Exception | None = None,
) -> dict:
    from ce_runner import sandbox as sandbox_mod

    task_dir = tmp_path / "task"
    task_dir.mkdir()
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text("task_id: T_DEEP\n", encoding="utf-8")
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()
    task_def = SimpleNamespace(task_id="T_DEEP", sandbox_files=[], sandbox_grader_files=[])

    class FakeRunner:
        def __init__(self, _cfg):
            pass

        def start_container(self, run_id: str):
            return SimpleNamespace(sandbox_url="http://127.0.0.1:9997", run_id=run_id)

        def inject_files(self, _handle, _task_def, task_dir: str = ""):
            return 0

        def stop_container(self, _handle):
            return None

    for mod_name in (
        "claw_eval", "claw_eval.config", "claw_eval.models",
        "claw_eval.models.task", "claw_eval.runner", "claw_eval.runner.sandbox_runner",
    ):
        monkeypatch.setitem(sys.modules, mod_name, ModuleType(mod_name))
    sys.modules["claw_eval.config"].SandboxConfig = lambda image: SimpleNamespace(image=image)
    sys.modules["claw_eval.models.task"].TaskDefinition = SimpleNamespace(
        from_yaml=lambda _path: task_def
    )
    sys.modules["claw_eval.runner.sandbox_runner"].SandboxRunner = FakeRunner

    monkeypatch.setenv("OPENCLAW_CONFIG", str(config_path or tmp_path / "openclaw.json"))
    monkeypatch.setattr(infra, "configure_tools", lambda *_a, **_kw: ("agent", None, None))
    monkeypatch.setattr(infra, "cleanup_mock_services", lambda: None)
    monkeypatch.setattr(infra, "kill_mcp_bridges", lambda *_a: None)
    monkeypatch.setattr(infra, "reset_services", lambda *_a, **_kw: None)
    monkeypatch.setattr(infra, "start_mock_services", lambda *_a, **_kw: None)
    if restart_error is not None:
        def fail_restart(*_args, **_kwargs):
            raise restart_error

        monkeypatch.setattr(infra, "restart_gateway", fail_restart)
    return sandbox_mod.execute_task_sandbox(
        str(task_yaml), str(task_dir), str(trace_dir), {}, gateway_port=18789
    )


def test_sandbox_reports_deep_config_restart_error_without_user_bus_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_bytes(_deep_json())

    result = _run_sandbox_restart_failure(tmp_path, monkeypatch, config_path=config_path)

    assert result["task_id"] == "T_DEEP"
    assert result["error"].startswith(
        f"Gateway restart failed: OpenClaw config is nested too deeply to restart: {config_path}"
    )
    assert "user-bus" not in result["error"]


def test_sandbox_reports_rewrite_error_without_user_bus_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    message = (
        "cannot rewrite OpenClaw config to restart: cannot write OpenClaw config: "
        "it is nested too deeply to serialize"
    )

    result = _run_sandbox_restart_failure(
        tmp_path, monkeypatch, restart_error=RuntimeError(message)
    )

    assert result == {"task_id": "T_DEEP", "error": f"Gateway restart failed: {message}"}
    assert "user-bus" not in result["error"]


def test_sandbox_keeps_user_bus_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = infra.UserBusError(
        "User-bus pre-check failed — openclaw gateway commands will not work."
    )

    result = _run_sandbox_restart_failure(tmp_path, monkeypatch, restart_error=error)

    assert result == {"task_id": "T_DEEP", "error": f"Gateway user-bus check failed: {error}"}


def test_check_user_bus_raises_user_bus_error(tmp_path: Path) -> None:
    with pytest.raises(infra.UserBusError, match="does not exist"):
        infra._check_user_bus({"XDG_RUNTIME_DIR": str(tmp_path / "missing")})
