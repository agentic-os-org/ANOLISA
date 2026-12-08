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

"""Offline regression tests for script config-path isolation and UTF-8 I/O."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest
import yaml

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
CONFIGURE_OPENCLAW, CONFIGURE_MODEL, SETUP_ENV, PROMPT_TASK = (
    SCRIPTS_DIR / name
    for name in ("configure_openclaw.py", "configure_model.py", "setup_env.py", "prompt_task.py")
)
_CLEAR_ENV = (
    "OPENCLAW_CONFIG", "OPENCLAW_SESSIONS_DIR", "CE_RESERVE_TOKENS", "MODEL_API_KEY",
    "MODEL_BASE_URL", "MODEL_MODEL_ID", "JUDGE_API_KEY", "JUDGE_BASE_URL", "JUDGE_MODEL_ID",
)
_VALID_CONFIG_YAML = (
    "comment: 中文模型配置\nmodel:\n  api_key: sk-m\n  base_url: https://example.invalid/v1\n"
    "  model_id: qwen-中文\njudge:\n  api_key: sk-j\n  base_url: https://example.invalid/v1\n  model_id: judge-中文\n"
)


def _load_script(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_json(path: Path, data: object) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    path.write_bytes(raw)
    return raw


def _run_c_locale(
    argv: list[str], home: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in _CLEAR_ENV} | {
        "HOME": str(home), "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0", "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1",
    } | (extra_env or {})
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8=0", *argv],
        env=env, capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
    )


def _run_driver(
    code: str, home: Path, extra_env: dict[str, str] | None = None, args: list[str] | None = None
) -> tuple[dict[str, object], str]:
    driver = _write_text(home / "_c_locale_driver.py", code)
    res = _run_c_locale([str(driver), *(args or [])], home, extra_env)
    assert res.returncode == 0, res.stderr
    marker = [ln for ln in res.stdout.splitlines() if ln.startswith("RESULT_JSON=")][-1]
    return json.loads(marker.split("=", 1)[1]), res.stdout


def _assert_resolve_precedence(
    mod: ModuleType, home: Path, monkeypatch: pytest.MonkeyPatch, tag: str, as_path: bool
) -> None:
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    assert mod.resolve_openclaw_config_path() == home / ".openclaw" / "openclaw.json"
    monkeypatch.setenv("OPENCLAW_CONFIG", f"~/env-{tag}/openclaw.json")
    assert mod.resolve_openclaw_config_path() == home / f"env-{tag}" / "openclaw.json"
    patched = Path(f"~/patched-{tag}/openclaw.json") if as_path else f"~/patched-{tag}/openclaw.json"
    monkeypatch.setattr(mod, "OPENCLAW_CONFIG", patched)
    assert mod.resolve_openclaw_config_path() == home / f"patched-{tag}" / "openclaw.json"
    assert mod.resolve_openclaw_config_path(f"~/arg-{tag}/openclaw.json") == home / f"arg-{tag}" / "openclaw.json"


def test_configure_openclaw_cli_env_isolation_and_utf8(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home_cfg, iso_cfg = home / ".openclaw" / "openclaw.json", home / "iso" / "openclaw.json"
    home_bytes = _write_json(home_cfg, {"sentinel": "keep-home", "gateway": {"port": 11111}})
    _write_json(iso_cfg, {
        "meta": {"note": "中文隔离配置 café"}, "gateway": {"port": 19123},
        "models": {"providers": {"demo": {"models": [{"id": "qwen-中文", "contextWindow": 64000}]}}},
    })
    res = _run_c_locale([str(CONFIGURE_OPENCLAW)], home, {"OPENCLAW_CONFIG": "~/iso/openclaw.json"})
    assert res.returncode == 0, res.stderr
    assert home_cfg.read_bytes() == home_bytes
    saved = json.loads(iso_cfg.read_text(encoding="utf-8"))
    model = saved["models"]["providers"]["demo"]["models"][0]
    assert saved["meta"]["note"] == "中文隔离配置 café" and saved["gateway"]["port"] == 19123
    assert model["contextWindow"] == 256000 and model["input"] == ["text", "image"]
    assert saved["gateway"]["http"]["endpoints"]["chatCompletions"]["enabled"] is True
    assert f"Updated {iso_cfg}:" in res.stdout and list(iso_cfg.parent.glob("*.tmp")) == []


def test_configure_openclaw_cli_flag_overrides_env_and_preserves_utf8(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home_cfg, env_cfg, cli_cfg = (
        home / ".openclaw" / "openclaw.json", home / "env-dir" / "openclaw.json", home / "cli-dir" / "openclaw.json"
    )
    home_bytes = _write_json(home_cfg, {"sentinel": "home-untouched"})
    env_bytes = _write_json(env_cfg, {"sentinel": "env-untouched"})
    _write_json(cli_cfg, {"note": "命令行覆盖 配置"})
    res = _run_c_locale([str(CONFIGURE_OPENCLAW), "--config", "~/cli-dir/openclaw.json"], home, {"OPENCLAW_CONFIG": str(env_cfg)})
    assert res.returncode == 0, res.stderr
    assert home_cfg.read_bytes() == home_bytes and env_cfg.read_bytes() == env_bytes
    saved = json.loads(cli_cfg.read_text(encoding="utf-8"))
    assert saved["note"] == "命令行覆盖 配置" and saved["gateway"]["port"] == 18789
    assert saved["agents"]["defaults"]["skipBootstrap"] is True and f"Updated {cli_cfg}:" in res.stdout


def test_configure_openclaw_resolve_precedence_and_tilde_atomic_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    mod = _load_script("configure_openclaw_prec", CONFIGURE_OPENCLAW)
    _assert_resolve_precedence(mod, home, monkeypatch, "oc", as_path=True)
    target = home / "tilde-write" / "openclaw.json"
    _write_json(target, {"old": 1})
    mod.write_config_atomically({"note": "中文"}, "~/tilde-write/openclaw.json")
    assert json.loads(target.read_text(encoding="utf-8")) == {"note": "中文"} and list(target.parent.glob("*.tmp")) == []


def test_configure_model_utf8_round_trip_under_c_locale(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg_dir = home / "claw-eval"
    cfg_path, sib_path = cfg_dir / "config.yaml", cfg_dir / "config_general.yaml"
    _write_text(cfg_path, "description: 中文模型配置 café\nmodel:\n  api_key: old-key\n  note: 保留字段\njudge:\n  note: 评审备注\n")
    _write_text(sib_path, "model:\n  api_key: old-general\n  note: 通用配置\n")
    res = _run_c_locale([str(CONFIGURE_MODEL), "--config-dir", "~/claw-eval", "--api-key", "sk-test-key", "--model-id", "qwen-v2"], home)
    assert res.returncode == 0, res.stderr
    saved, sib = yaml.safe_load(cfg_path.read_text(encoding="utf-8")), yaml.safe_load(sib_path.read_text(encoding="utf-8"))
    assert saved["description"] == "中文模型配置 café"
    assert (saved["model"]["api_key"], saved["model"]["model_id"], saved["model"]["note"]) == ("sk-test-key", "qwen-v2", "保留字段")
    assert (saved["judge"]["api_key"], saved["judge"]["note"]) == ("sk-test-key", "评审备注")
    assert (sib["model"]["api_key"], sib["model"]["model_id"], sib["model"]["note"]) == ("sk-test-key", "qwen-v2", "通用配置")
    assert list(cfg_dir.glob("*.tmp")) == []


def _assert_save_yaml_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, owner: str, attr: str, fn: object, match: str
) -> None:
    mod = _load_script(name, CONFIGURE_MODEL)
    cfg_path = tmp_path / "config.yaml"
    original = "model:\n  api_key: keep-original-中文\n".encode("utf-8")
    cfg_path.write_bytes(original)
    monkeypatch.setattr(getattr(mod, owner), attr, fn)
    with pytest.raises(OSError, match=match):
        mod.save_yaml(cfg_path, {"model": {"api_key": "new-key"}})
    assert cfg_path.read_bytes() == original and list(tmp_path.glob("*.tmp")) == []


def test_configure_model_save_yaml_dump_failure_preserves_original(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_dump(data, stream, **kwargs):
        stream.write("model:\n  api_key: partial")
        raise OSError("simulated yaml dump failure")

    _assert_save_yaml_failure(tmp_path, monkeypatch, "cm_dump_fail", "yaml", "dump", fail_dump, "simulated yaml dump failure")


def test_configure_model_save_yaml_replace_failure_preserves_original(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_replace(src, dst):
        raise OSError("simulated replace failure")

    _assert_save_yaml_failure(tmp_path, monkeypatch, "cm_rep_fail", "os", "replace", fail_replace, "simulated replace failure")


def test_configure_model_save_yaml_preserves_symlink_mode_and_new_file_0600(tmp_path: Path) -> None:
    mod = _load_script("configure_model_symlink_mode", CONFIGURE_MODEL)
    new_cfg = tmp_path / "nested" / "new_config.yaml"
    mod.save_yaml(new_cfg, {"model": {"api_key": "secret-中文"}})
    assert yaml.safe_load(new_cfg.read_text(encoding="utf-8")) == {"model": {"api_key": "secret-中文"}}
    assert (os.name == "nt" or stat.S_IMODE(new_cfg.stat().st_mode) == 0o600) and list(new_cfg.parent.glob("*.tmp")) == []
    if not hasattr(os, "symlink"):
        pytest.skip("symlinks are unavailable")
    target = _write_text(tmp_path / "actual-model.yaml", "model:\n  api_key: old\n")
    target.chmod(0o640)
    link = tmp_path / "config.yaml"
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")
    mod.save_yaml(link, {"model": {"api_key": "updated-中文"}})
    assert link.is_symlink() and stat.S_IMODE(target.stat().st_mode) == 0o640 and list(tmp_path.glob("*.tmp")) == []
    assert yaml.safe_load(target.read_text(encoding="utf-8")) == {"model": {"api_key": "updated-中文"}}


def test_setup_env_scan_missing_fixtures_utf8_under_c_locale(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "claw-eval" / "tasks"
    t1 = tasks_dir / "T001_zh"
    _write_text(t1 / "fixtures" / "present.txt", "ok")
    _write_text(t1 / "task.yaml", "task_id: T001_zh\nprompt: 检查中文任务配置 café\nsandbox_files:\n  - fixtures/present.txt\n  - fixtures/missing_video.mp4\n")
    _write_text(tasks_dir / "T002_null" / "task.yaml", "# empty yaml\n")
    _write_text(tasks_dir / "T003_list" / "task.yaml", "- not-a-mapping\n")
    driver = (
        "import importlib.util, json, sys\nfrom pathlib import Path\n"
        "spec = importlib.util.spec_from_file_location('setup_env_scan', Path(sys.argv[1]))\n"
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
        "mod.CLAW_EVAL_TASKS_DIR, mod.REPO_ROOT, mod._venv_python = Path(sys.argv[2]), Path(sys.argv[3]), lambda: Path(sys.executable)\n"
        "print('RESULT_JSON=' + json.dumps({'missing': mod._scan_missing_fixtures()}, ensure_ascii=True))\n"
    )
    payload, _ = _run_driver(driver, tmp_path, args=[str(SETUP_ENV), str(tasks_dir), str(tmp_path)])
    assert payload["missing"] == {str(t1 / "task.yaml"): ["fixtures/missing_video.mp4"]}


def test_setup_env_forwards_resolved_config_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    iso_cfg = home / "iso" / "openclaw.json"
    _write_json(iso_cfg, {})
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OPENCLAW_CONFIG", "~/iso/openclaw.json")
    mod = _load_script("setup_env_forward", SETUP_ENV)
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], check: bool = True, timeout: int = 300):
        commands.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="running", stderr="")

    for attr, fn in (("run", fake_run), ("_start_gateway", lambda: True), ("_gateway_is_running", lambda: True)):
        monkeypatch.setattr(mod, attr, fn)
    for step, script_name in ((mod.setup_openclaw_config, "configure_openclaw.py"), (mod.verify_installation, "check_openclaw_env.py")):
        commands.clear()
        step()
        assert [sys.executable, str(mod.REPO_ROOT / "scripts" / script_name), "--config", str(iso_cfg)] in commands


_SETUP_CHECK_DRIVER = (
    "import importlib, importlib.util, json, socket, subprocess, sys, types\n"
    "from pathlib import Path\n"
    "spec = importlib.util.spec_from_file_location('setup_env_check', Path(sys.argv[1]))\n"
    "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
    "ce = Path(sys.argv[2]); mod.CLAW_EVAL_DIR, mod.CLAW_EVAL_TASKS_DIR = ce, ce / 'tasks'\n"
    "mod.check_prerequisites, mod._scan_missing_fixtures = (lambda: ([], [])), (lambda: {})\n"
    "mod.shutil.which = lambda n: f'/usr/bin/{n}'\n"
    "mod.subprocess.run = lambda c, **kw: subprocess.CompletedProcess(c, 0, '[]', '')\n"
    "real_imp, stubs = importlib.import_module, {'yaml', 'httpx', 'fastapi', 'uvicorn', 'docker', 'openai', 'mcp', 'pydantic'}\n"
    "importlib.import_module = lambda n, p=None: types.ModuleType(n) if n in stubs else real_imp(n, p)\n"
    "ce_pkg, pf, hx, probed = types.ModuleType('ce_runner'), types.ModuleType('ce_runner.preflight'), types.ModuleType('httpx'), []\n"
    "ce_pkg.__path__, pf.check_openclaw_plugins, pf.check_docker = [], (lambda: []), (lambda: [])\n"
    "hx.get = lambda u, timeout=5: (probed.append(u), types.SimpleNamespace(status_code=200))[1]\n"
    "sys.modules.update({'ce_runner': ce_pkg, 'ce_runner.preflight': pf, 'httpx': hx})\n"
    "noop = lambda s, *a, **k: None\n"
    "socket.socket = type('_Sock', (), {'__init__': noop, '__enter__': lambda s: s, '__exit__': lambda s, *a: False, 'setsockopt': noop, 'bind': noop})\n"
    "rc = None\n"
    "try:\n    mod.run_check_mode()\nexcept SystemExit as exc:\n    rc = exc.code\n"
    "print('RESULT_JSON=' + json.dumps({'exit_code': rc, 'probed_urls': probed}))\n"
)


def _run_setup_check(tmp_path: Path, home: Path, cfg_env: str, cfg_yaml: str) -> tuple[dict[str, object], str]:
    ce_dir = tmp_path / "claw-eval"
    _write_text(ce_dir / "pyproject.toml", "[project]\nname='x'\n")
    _write_text(ce_dir / "tasks" / "T001" / "task.yaml", "task_id: T001\n")
    _write_text(ce_dir / "config.yaml", cfg_yaml)
    return _run_driver(_SETUP_CHECK_DRIVER, home, {"OPENCLAW_CONFIG": cfg_env}, [str(SETUP_ENV), str(ce_dir)])


def test_setup_env_run_check_mode_clean_isolated_utf8_ignores_dirty_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".openclaw" / "workspace-claweval-dirty-home").mkdir(parents=True)
    _write_json(home / ".openclaw" / "openclaw.json", {"gateway": {"port": 11111}, "agents": {"list": [{"id": "claweval-dirty-home"}]}})
    _write_json(home / "iso-clean" / "openclaw.json", {
        "meta": {"note": "中文隔离配置 café"}, "agents": {"list": [{"id": "main"}]}, "mcp": {"servers": {}},
        "gateway": {"port": 19876, "auth": {"token": "tok-中文"}, "http": {"endpoints": {"chatCompletions": {"enabled": True}}}},
    })
    payload, out = _run_setup_check(tmp_path, home, "~/iso-clean/openclaw.json", _VALID_CONFIG_YAML)
    assert payload["exit_code"] == 0, out
    assert payload["probed_urls"] == ["http://127.0.0.1:19876/health"]
    assert "openclaw config well-formed" in out and "All checks passed" in out


def test_setup_env_run_check_mode_dirty_isolated_mixed_case_and_null_guards(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "iso-dirty" / "workspace-ClawEval-Mixed").mkdir(parents=True)
    _write_json(home / "iso-dirty" / "openclaw.json", {
        "meta": {"note": "脏数据测试"}, "mcp": {"servers": {}},
        "gateway": {"http": {"endpoints": {"chatCompletions": {"enabled": True}}}},
        "agents": {"list": [{"id": None}, "not-a-dict", {"id": "ClawEval-Mix"}, {"id": "main"}]},
    })
    payload, out = _run_setup_check(
        tmp_path, home, "~/iso-dirty/openclaw.json",
        "model: null\njudge:\n  api_key: sk-j\n  base_url: https://example.invalid/v1\n  model_id: judge-1\n",
    )
    assert payload["exit_code"] == 1 and "openclaw config well-formed" not in out and "Cannot read" not in out
    for expected in (
        "openclaw.json missing gateway.port", "openclaw.json missing gateway.auth.token",
        "model config missing:", "Residual claweval agents: ['ClawEval-Mix']", "Residual workspace dirs: 1 found.",
    ):
        assert expected in out


def test_setup_env_run_check_mode_invalid_utf8_config_reports_unreadable(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "iso-bad-bytes").mkdir(parents=True)
    (home / "iso-bad-bytes" / "openclaw.json").write_bytes(b"\xff\xfeinvalid-utf8")
    payload, out = _run_setup_check(tmp_path, home, "~/iso-bad-bytes/openclaw.json", _VALID_CONFIG_YAML)
    assert payload["exit_code"] == 1 and "openclaw config unreadable:" in out


def test_prompt_task_send_prompt_isolated_utf8_config_and_sessions(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_json(home / ".openclaw" / "openclaw.json", {"gateway": {"port": 11111, "auth": {"token": "home-tok"}}})
    _write_text(home / ".openclaw" / "agents" / "claweval-t001" / "sessions" / "home-session.jsonl", "{}\n")
    iso_dir = home / "iso"
    _write_json(iso_dir / "openclaw.json", {"meta": {"note": "中文隔离网关 café"}, "gateway": {"port": 19999, "auth": {"token": "iso-tok-123"}}})
    iso_sess = iso_dir / "agents" / "claweval-t001" / "sessions"
    iso_file, iso_traj = _write_text(iso_sess / "iso-session.jsonl", "{}\n"), _write_text(iso_sess / "iso-session.trajectory.jsonl", "{}\n")
    os.utime(iso_file, (1_700_000_000, 1_700_000_000))
    os.utime(iso_traj, (1_700_000_100, 1_700_000_100))
    driver = (
        "import httpx, importlib.util, json, sys, types\nfrom pathlib import Path\n"
        "spec = importlib.util.spec_from_file_location('prompt_task_iso', Path(sys.argv[1]))\n"
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); calls = []\n"
        "httpx.post = lambda url, json=None, headers=None, timeout=None: ("
        "calls.append({'url': url, 'json': json, 'headers': headers, 'timeout': timeout}), types.SimpleNamespace(raise_for_status=lambda: None))[1]\n"
        "sp = mod._send_prompt('查看邮件列表', 'ClawEval-T001', 30)\n"
        "print('RESULT_JSON=' + json.dumps({'session_path': sp, 'calls': calls}, ensure_ascii=True))\n"
    )
    payload, _ = _run_driver(driver, home, {"OPENCLAW_CONFIG": "~/iso/openclaw.json"}, [str(PROMPT_TASK)])
    assert payload["session_path"] == str(iso_file) and len(payload["calls"]) == 1
    assert payload["calls"][0]["url"] == "http://127.0.0.1:19999/v1/chat/completions"
    assert payload["calls"][0]["headers"]["Authorization"] == "Bearer iso-tok-123"


def test_prompt_task_resolve_precedence_and_explicit_config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    mod = _load_script("prompt_task_prec", PROMPT_TASK)
    _assert_resolve_precedence(mod, home, monkeypatch, "pt", as_path=False)
    explicit_dir = home / "explicit-pt"
    _write_json(explicit_dir / "openclaw.json", {"meta": {"note": "显式路径"}, "gateway": {"port": 20001, "auth": {"token": "tok-explicit"}}})
    session_file = _write_text(explicit_dir / "agents" / "claweval-t002" / "sessions" / "explicit.jsonl", "{}\n")
    seen: list[str] = []
    monkeypatch.setattr(httpx, "post", lambda url, **kw: (seen.append(url), SimpleNamespace(raise_for_status=lambda: None))[1])
    got = mod._send_prompt("hello", "ClawEval-T002", 10, config_path="~/explicit-pt/openclaw.json")
    assert got == str(session_file) and seen == ["http://127.0.0.1:20001/v1/chat/completions"]


def test_prompt_task_main_forwards_resolved_config_to_all_phases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    task_yaml = _write_text(tmp_path / "task.yaml", "task_id: T001\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OPENCLAW_CONFIG", "~/iso-main/openclaw.json")
    expected_cfg = home / "iso-main" / "openclaw.json"
    mod = _load_script("prompt_task_main_fwd", PROMPT_TASK)
    handle = SimpleNamespace(run_id="r1", sandbox_url="http://127.0.0.1:20000")
    runner = SimpleNamespace(start_container=lambda run_id: handle, inject_files=lambda h, td, task_dir: 0, stop_container=lambda h: None)
    for name, attrs in (
        ("claw_eval", {"__path__": []}), ("claw_eval.models", {"__path__": []}), ("claw_eval.runner", {"__path__": []}),
        ("claw_eval.config", {"SandboxConfig": lambda image: SimpleNamespace(image=image)}),
        ("claw_eval.models.task", {"TaskDefinition": SimpleNamespace(from_yaml=lambda _p: SimpleNamespace(sandbox_files=[]))}),
        ("claw_eval.runner.sandbox_runner", {"SandboxRunner": lambda _cfg: runner}),
    ):
        stub = ModuleType(name)
        stub.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, stub)
    recorded: dict[str, object] = {}

    def fake_configure_tools(_ty: str, sandbox_url: str | None = None, config_path: str | None = None):
        recorded["configure_tools"] = config_path
        return "claweval-t001", None, {"config_path": config_path}

    for attr, fn in (
        ("check_gateway", lambda cp: (recorded.__setitem__("check_gateway", cp), 19888)[1]),
        ("configure_tools", fake_configure_tools), ("cleanup_mock_services", lambda: None),
        ("reset_services", lambda _ty: None), ("start_mock_services", lambda _ty, _td: None),
        ("restart_gateway", lambda cp, port: (recorded.__setitem__("restart_gateway", (cp, port)), True)[1]),
        ("cleanup_config", lambda context=None: recorded.__setitem__("cleanup", context)),
        ("_send_prompt", lambda _p, _a, _t, config_path=None: (recorded.__setitem__("send_prompt", config_path), str(tmp_path / "sess.jsonl"))[1]),
        ("_parse_assistant_response", lambda _sf: "ok"),
    ):
        monkeypatch.setattr(mod, attr, fn)
    monkeypatch.setattr(sys, "argv", ["prompt_task.py", str(task_yaml), "--prompt", "hi"])
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 0
    assert recorded == {
        "check_gateway": str(expected_cfg), "configure_tools": str(expected_cfg),
        "restart_gateway": (str(expected_cfg), 19888), "send_prompt": expected_cfg,
        "cleanup": {"config_path": str(expected_cfg)},
    }
