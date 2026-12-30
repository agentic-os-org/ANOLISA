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

"""Offline validation tests for credentials, configure_openclaw, _service_exec, and sandbox_helpers."""

from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from ce_runner import _service_exec, sandbox_helpers

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"


def _load_script(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_clean_credential_rejects_edge_control_and_format_chars_before_strip() -> None:
    cred_mod = _load_script("ce_cred_edge_cc", "credential_validation.py")
    assert cred_mod.clean_credential("api_key", None) == ""
    assert cred_mod.clean_credential("api_key", "  sk-ok  ") == "sk-ok"
    assert cred_mod.clean_credential("api_key", "   ") == ""
    assert cred_mod.clean_credential("api_key", "\t\n") == ""
    for bad in ("\x85", "\x1f", "\x0b", "\nsk-ok", "sk-ok\r\n", "\tsk-ok", "\x85sk-ok", "\ufeffsk-ok", "sk-ok\u200b", "sk-ok\ud800"):
        with pytest.raises(cred_mod.CredentialError, match="must not contain"):
            cred_mod.clean_credential("api_key", bad)


def test_configure_openclaw_reserve_tokens_rejects_controls_and_non_ascii_digits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script("ce_cfg_openclaw_reserve", "configure_openclaw.py")
    assert mod._parse_reserve_tokens(None) == 40000
    assert mod._parse_reserve_tokens("   ") == 40000
    assert mod._parse_reserve_tokens(" 50000 ") == 50000

    for bad_cc in ("\n", "\t", "\x85", "40000\n", "\x8540000", "400\x0000"):
        with pytest.raises(ValueError, match="control characters"):
            mod._parse_reserve_tokens(bad_cc)
    for bad_int in ("0", "-10", "40_000", "\u0664\u0660\u0660\u0660\u0660", "1.5"):
        with pytest.raises(ValueError, match="positive integer"):
            mod._parse_reserve_tokens(bad_int)

    cfg = tmp_path / "openclaw.json"
    original = json.dumps({"gateway": {"port": 18789}}, indent=2) + "\n"
    cfg.write_text(original, encoding="utf-8")
    monkeypatch.setenv("CE_RESERVE_TOKENS", "40000\x85")
    with pytest.raises(SystemExit) as exc:
        mod.main(["--config", str(cfg)])
    assert exc.value.code == 1
    assert "control characters" in capsys.readouterr().err
    assert cfg.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    "argv",
    [
        ["_service_exec.py", "echo\n"],
        ["_service_exec.py", "echo\x85"],
        ["_service_exec.py", "\t"],
        ["_service_exec.py", "echo", "arg\x00bad"],
    ],
)
def test_service_exec_rejects_control_command_and_nul_args_before_rlimit_or_exec(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    calls: list[str] = []

    def _getrlimit(_res: int) -> tuple[int, int]:
        calls.append("rlimit")
        return (-1, -1)

    fake_resource = SimpleNamespace(
        RLIMIT_AS=9,
        RLIM_INFINITY=-1,
        getrlimit=_getrlimit,
        setrlimit=lambda _res, _val: calls.append("setrlimit"),
    )
    monkeypatch.setattr(_service_exec, "resource", fake_resource)
    monkeypatch.setattr(_service_exec.sys, "argv", argv)
    monkeypatch.setattr(_service_exec.os, "execvp", lambda f, a: calls.append(f"exec:{f}"))
    with pytest.raises(SystemExit) as exc:
        _service_exec.main()
    assert exc.value.code == 2
    assert calls == []
    assert capsys.readouterr().err.strip()


def test_service_exec_maps_execvp_value_error_to_exit_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_service_exec, "resource", None)
    monkeypatch.setattr(_service_exec.sys, "argv", ["_service_exec.py", "echo", "ok"])
    monkeypatch.setattr(
        _service_exec.os,
        "execvp",
        lambda _f, _a: (_ for _ in ()).throw(ValueError("embedded null byte")),
    )
    with pytest.raises(SystemExit) as exc:
        _service_exec.main()
    assert exc.value.code == 2
    assert "invalid command arguments" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("kwargs", "pattern"),
    [
        ({"run_id": ""}, "run_id"), ({"run_id": "   "}, "run_id"),
        ({"run_id": "run\n1"}, "control characters"), ({"run_id": "run\x851"}, "control characters"),
        ({"run_id": "run/1"}, "run_id"), ({"host_port": 0}, "host_port"),
        ({"host_port": 70000}, "host_port"), ({"host_port": True}, "host_port"),
        ({"sandbox_port": -1}, "sandbox_port"), ({"sandbox_port": False}, "sandbox_port"),
        ({"mem_limit": ""}, "mem_limit"), ({"mem_limit": "2g\n"}, "control characters"),
        ({"mem_limit": "2 g"}, "whitespace"), ({"mem_limit": 0}, "mem_limit"),
        ({"mem_limit": True}, "mem_limit"), ({"cpu_limit": 0}, "cpu_limit"),
        ({"cpu_limit": -1.5}, "cpu_limit"), ({"cpu_limit": math.nan}, "cpu_limit"),
        ({"cpu_limit": math.inf}, "cpu_limit"), ({"cpu_limit": True}, "cpu_limit"),
        ({"cpu_limit": 1e-12}, "cpu_limit"),
    ],
)
def test_start_sandbox_container_validates_runtime_params_before_docker(
    monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, object], pattern: str
) -> None:
    docker_calls: list[str] = []
    monkeypatch.setitem(sys.modules, "docker", SimpleNamespace(from_env=lambda: docker_calls.append("docker")))
    params: dict[str, object] = {
        "image": "claw-eval-agent:latest", "run_id": "run-1",
        "host_port": 19001, "sandbox_port": 8080, "mem_limit": "2g", "cpu_limit": 2.0,
    }
    params.update(kwargs)
    with pytest.raises(ValueError, match=pattern):
        sandbox_helpers.start_sandbox_container(**params)  # type: ignore[arg-type]
    assert docker_calls == []
