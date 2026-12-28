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

"""Regression tests for ce_runner config isolation, sandbox cleanup, and debug teardown."""

from __future__ import annotations

import importlib.util
import json
import shlex
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import _common, sandbox_helpers

DEBUG_TASK_SCRIPT = REPO_ROOT / "scripts" / "debug_task.py"


def _load_debug_task() -> ModuleType:
    spec = importlib.util.spec_from_file_location("debug_task_under_test", DEBUG_TASK_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_common_agent_sessions_dir_tracks_openclaw_config_env_and_utf8_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    iso = tmp_path / "isolated" / "openclaw.json"
    monkeypatch.setenv("OPENCLAW_CONFIG", str(iso))
    assert _common._agent_sessions_dir("ClawEval-T001") == str(
        iso.parent / "agents" / "claweval-t001" / "sessions"
    )

    bad_yaml = tmp_path / "list.yaml"
    bad_yaml.write_text("- not\n- a-mapping\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mapping"):
        _common.load_task_yaml(str(bad_yaml))

    empty_cfg = tmp_path / "empty.yaml"
    empty_cfg.write_text("", encoding="utf-8")
    assert _common.load_config(str(empty_cfg)) == {}


def test_sandbox_helpers_probe_exec_handles_high_attempts_and_non_dict_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=0)

    responses = [
        SimpleNamespace(status_code=200, json=lambda: ["not", "a", "dict"]),
        SimpleNamespace(status_code=200, json=lambda: {"stdout": 12345}),
        SimpleNamespace(status_code=500, json=lambda: {}),
        SimpleNamespace(status_code=500, json=lambda: {}),
        SimpleNamespace(status_code=500, json=lambda: {}),
        SimpleNamespace(status_code=200, json=lambda: {"stdout": "ok\n"}),
    ]
    calls = {"n": 0}
    sleeps: list[float] = []

    def _fake_post(*_a, **_kw):
        idx = calls["n"]
        calls["n"] += 1
        return responses[idx]

    monkeypatch.setattr(sandbox_helpers.httpx, "post", _fake_post)
    monkeypatch.setattr(sandbox_helpers.time, "sleep", sleeps.append)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=6)
    assert calls["n"] == 6
    assert sleeps == [1, 2, 4, 4, 4]


def test_sandbox_helpers_start_releases_container_when_health_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class FakeContainer:
        def stop(self, timeout=10):
            events.append("stop")

        def remove(self, force=True):
            events.append("remove")

    fake_docker = ModuleType("docker")
    fake_docker.from_env = lambda: SimpleNamespace(
        containers=SimpleNamespace(run=lambda **_kw: FakeContainer())
    )
    fake_runner_mod = ModuleType("claw_eval.runner.sandbox_runner")
    fake_runner_mod.ContainerHandle = lambda **kw: SimpleNamespace(**kw)
    for mod_name in ("claw_eval", "claw_eval.runner"):
        pkg = ModuleType(mod_name)
        pkg.__path__ = []
        monkeypatch.setitem(sys.modules, mod_name, pkg)
    monkeypatch.setitem(sys.modules, "claw_eval.runner.sandbox_runner", fake_runner_mod)
    monkeypatch.setitem(sys.modules, "docker", fake_docker)
    monkeypatch.setattr(sandbox_helpers.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        sandbox_helpers,
        "_wait_healthy",
        lambda _url: (_ for _ in ()).throw(TimeoutError("unhealthy")),
    )

    with pytest.raises(TimeoutError, match="unhealthy"):
        sandbox_helpers.start_sandbox_container("img:latest", "run-1", 19001)
    assert events == ["stop", "remove"]


def _wire_debug_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    task_id: str,
    run_id: str,
    *,
    fail_reset: bool = False,
) -> tuple[ModuleType, Path, Path, Path, list[tuple[str, object]]]:
    mod = _load_debug_task()
    task_dir = tmp_path / task_id
    task_dir.mkdir()
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text(f"task_id: {task_id}\nprompt:\n  text: hi\n", encoding="utf-8")

    iso_cfg = tmp_path / "iso" / "openclaw.json"
    monkeypatch.setenv("OPENCLAW_CONFIG", str(iso_cfg))

    events: list[tuple[str, object]] = []
    handle = SimpleNamespace(run_id=run_id, sandbox_url="http://127.0.0.1:19002")
    runner = SimpleNamespace(
        start_container=lambda run_id: handle,
        inject_files=lambda _h, _td, task_dir: 0,
        stop_container=lambda h: events.append(("stop_container", h.run_id)),
    )
    for mod_name, attrs in (
        ("claw_eval", {"__path__": []}),
        ("claw_eval.config", {"SandboxConfig": lambda image: SimpleNamespace(image=image)}),
        ("claw_eval.models", {"__path__": []}),
        (
            "claw_eval.models.task",
            {"TaskDefinition": SimpleNamespace(from_yaml=lambda _p: SimpleNamespace(sandbox_files=[]))},
        ),
        ("claw_eval.runner", {"__path__": []}),
        ("claw_eval.runner.sandbox_runner", {"SandboxRunner": lambda _c: runner}),
    ):
        stub = ModuleType(mod_name)
        stub.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, mod_name, stub)

    monkeypatch.setattr(mod, "check_gateway", lambda cp: (events.append(("check_gateway", cp)), 18789)[1])
    monkeypatch.setattr(
        mod, "configure_tools",
        lambda ty, sandbox_url=None, config_path=None: (
            events.append(("configure_tools", config_path)),
            (f"claweval-{task_id.lower()}", None, SimpleNamespace(mcp_name="m", sandbox_mcp_name="s")),
        )[1],
    )
    monkeypatch.setattr(mod, "cleanup_mock_services", lambda: events.append(("cleanup_mock_services", None)))
    monkeypatch.setattr(mod, "start_mock_services", lambda ty, td: events.append(("start_mock_services", ty, td)))

    def _reset(ty: str, after_start: bool = False) -> None:
        events.append(("reset_services", ty, after_start))
        if fail_reset:
            raise RuntimeError("reset calendar returned HTTP 500")

    monkeypatch.setattr(mod, "reset_services", _reset)
    if fail_reset:
        monkeypatch.setattr(mod, "restart_gateway", lambda *_a, **_kw: pytest.fail("must not restart gateway"))
    else:
        monkeypatch.setattr(mod, "restart_gateway", lambda cp, _p: (events.append(("restart_gateway", cp)), False)[1])
    monkeypatch.setattr(mod, "kill_mcp_bridges", lambda ty: events.append(("kill_mcp_bridges", ty)))
    monkeypatch.setattr(
        mod, "cleanup_config",
        lambda context=None, config_path=None: events.append(("cleanup_config", config_path)),
    )
    return mod, task_dir, task_yaml, iso_cfg, events


def test_debug_task_cleans_up_container_and_config_on_restart_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, task_dir, task_yaml, iso_cfg, events = _wire_debug_lifecycle(
        tmp_path, monkeypatch, "T001_debug", "dbg-1"
    )
    with pytest.raises(SystemExit) as exc:
        mod.run_debug(SimpleNamespace(task=str(task_dir), config=None, sandbox_image=None))
    assert exc.value.code == 1
    assert ("check_gateway", str(iso_cfg)) in events
    assert ("configure_tools", str(iso_cfg)) in events
    start_idx = events.index(("start_mock_services", str(task_yaml), str(task_dir)))
    reset_idx = events.index(("reset_services", str(task_yaml), True))
    restart_idx = events.index(("restart_gateway", str(iso_cfg)))
    assert events.index(("cleanup_mock_services", None)) < start_idx < reset_idx < restart_idx
    assert ("stop_container", "dbg-1") in events
    assert ("kill_mcp_bridges", str(task_yaml)) in events
    assert ("cleanup_config", str(iso_cfg)) in events
    assert events.count(("cleanup_mock_services", None)) == 2


def test_debug_task_aborts_and_cleans_up_when_post_start_reset_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, task_dir, task_yaml, iso_cfg, events = _wire_debug_lifecycle(
        tmp_path, monkeypatch, "T002_reset_fail", "dbg-2", fail_reset=True
    )
    with pytest.raises(SystemExit) as exc:
        mod.run_debug(SimpleNamespace(task=str(task_dir), config=None, sandbox_image=None))
    assert exc.value.code == 1
    start_idx = events.index(("start_mock_services", str(task_yaml), str(task_dir)))
    assert start_idx < events.index(("reset_services", str(task_yaml), True))
    assert ("stop_container", "dbg-2") in events
    assert ("kill_mcp_bridges", str(task_yaml)) in events
    assert ("cleanup_config", str(iso_cfg)) in events
    assert events.count(("cleanup_mock_services", None)) == 2


@pytest.mark.parametrize("bad_task", ["", "   ", "bad\x00task"])
def test_debug_task_rejects_blank_or_nul_task_without_using_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_task: str
) -> None:
    mod = _load_debug_task()
    (tmp_path / "task.yaml").write_text("task_id: T001_cwd\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mod, "check_gateway", lambda _cp: pytest.fail("must not check gateway"))
    with pytest.raises(SystemExit) as exc:
        mod.run_debug(SimpleNamespace(task=bad_task, config=None, sandbox_image=None))
    assert exc.value.code == 1


def test_debug_task_expands_tilde_and_blocks_tasks_root_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_debug_task()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    home_task = tmp_path / "home_task"
    home_task.mkdir()
    (home_task / "task.yaml").write_text("task_id: T001_home\n", encoding="utf-8")
    assert tuple(Path(p) for p in mod._resolve_debug_task("~/home_task")) == (
        home_task / "task.yaml",
        home_task,
    )

    repo_root = tmp_path / "repo"
    (repo_root / "claw-eval" / "tasks").mkdir(parents=True)
    outside = repo_root / "claw-eval" / "outside"
    outside.mkdir()
    (outside / "task.yaml").write_text("task_id: T_OUT\n", encoding="utf-8")
    monkeypatch.setattr(mod, "_REPO_DIR", repo_root)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        mod._resolve_debug_task("../outside")
    assert exc.value.code == 1


@pytest.mark.parametrize(
    "yaml_text", ["task_id: ../../escape\n", "prompt:\n  text: hi\n", "- list\n"]
)
def test_debug_task_rejects_invalid_manifest_and_config_before_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, yaml_text: str
) -> None:
    mod = _load_debug_task()
    task_dir = tmp_path / "bad_task"
    task_dir.mkdir()
    (task_dir / "task.yaml").write_text(yaml_text, encoding="utf-8")
    monkeypatch.setattr(mod, "check_gateway", lambda _cp: pytest.fail("must not check gateway"))
    with pytest.raises(SystemExit) as exc:
        mod.run_debug(SimpleNamespace(task=str(task_dir), config=None, sandbox_image=None))
    assert exc.value.code == 1


@pytest.mark.parametrize("bad_cfg", ["", "   ", "bad\x00.yaml", "missing.yaml", "dir_cfg", "bad_yaml"])
def test_debug_task_rejects_blank_or_invalid_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_cfg: str
) -> None:
    mod = _load_debug_task()
    task_dir = tmp_path / "T001_ok"
    task_dir.mkdir()
    (task_dir / "task.yaml").write_text("task_id: T001_ok\n", encoding="utf-8")
    (tmp_path / "cfg_dir").mkdir()
    (tmp_path / "bad.yaml").write_text("- list\n", encoding="utf-8")
    cfg_map = {
        "dir_cfg": str(tmp_path / "cfg_dir"),
        "bad_yaml": str(tmp_path / "bad.yaml"),
        "missing.yaml": str(tmp_path / "missing.yaml"),
    }
    monkeypatch.setattr(mod, "check_gateway", lambda _cp: pytest.fail("must not check gateway"))
    with pytest.raises(SystemExit) as exc:
        mod.run_debug(SimpleNamespace(task=str(task_dir), config=cfg_map.get(bad_cfg, bad_cfg), sandbox_image=None))
    assert exc.value.code == 1


@pytest.mark.parametrize("argv", [["debug_task.py", ""], ["debug_task.py", "T001", "--config", ""]])
def test_debug_task_cli_rejects_blank_args(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    mod = _load_debug_task()
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(mod, "run_debug", lambda _a: pytest.fail("must not invoke run_debug"))
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2


_INVALID_DEBUG_IMAGES = [
    "",
    "   ",
    " img:v1",
    "img:v1 ",
    "-flag",
    "img name",
    "img\x00bad",
    "img\u0085bad",
]


@pytest.mark.parametrize("image", _INVALID_DEBUG_IMAGES)
def test_debug_cli_rejects_invalid_image(
    monkeypatch: pytest.MonkeyPatch, image: str
) -> None:
    mod = _load_debug_task()
    monkeypatch.setattr(
        sys, "argv", ["debug_task.py", "T001", f"--sandbox-image={image}"]
    )
    monkeypatch.setattr(
        mod, "run_debug", lambda _args: pytest.fail("must not start debug mode")
    )

    with pytest.raises(SystemExit) as exc:
        mod.main()

    assert exc.value.code == 2


@pytest.mark.parametrize("image", [None, "registry.example:5000/claw/agent:v1"])
def test_debug_cli_accepts_default_and_explicit_image(
    monkeypatch: pytest.MonkeyPatch,
    image: str | None,
) -> None:
    mod = _load_debug_task()
    argv = ["debug_task.py", "T001"]
    if image is not None:
        argv.extend(["--sandbox-image", image])
    monkeypatch.setattr(sys, "argv", argv)
    received: list[str | None] = []
    monkeypatch.setattr(
        mod, "run_debug", lambda args: received.append(args.sandbox_image)
    )

    mod.main()

    assert received == [image]


@pytest.mark.parametrize("image", [*_INVALID_DEBUG_IMAGES, 123])
def test_debug_direct_call_rejects_invalid_image_before_setup(
    monkeypatch: pytest.MonkeyPatch,
    image: object,
) -> None:
    mod = _load_debug_task()
    monkeypatch.setattr(
        mod, "_resolve_debug_task", lambda _task: pytest.fail("must not resolve task")
    )
    monkeypatch.setattr(
        mod, "check_gateway", lambda _path: pytest.fail("must not check gateway")
    )

    with pytest.raises(SystemExit) as exc:
        mod.run_debug(SimpleNamespace(task="T001", config=None, sandbox_image=image))

    assert exc.value.code == 1


@pytest.mark.parametrize(
    ("prompt", "model", "expected"),
    [
        (None, "local", ""),
        ({"text": None}, "local", ""),
        (123, "local", ""),
        ({"text": ["hello"]}, "local", ""),
        ("hi", None, ""),
        ("hi", 123, ""),
        (
            {"text": 'L\'été dit "bonjour"\n' + "a" * 35},
            "L'équipe",
            'L\'été dit "bonjour"\n' + "a" * 30,
        ),
    ],
)
def test_debug_banner_keeps_the_json_body_in_one_shell_argument(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prompt: object,
    model: object,
    expected: str,
) -> None:
    mod, task_dir, _, _, events = _wire_debug_lifecycle(
        tmp_path, monkeypatch, "T003_prompt", "dbg-3"
    )
    monkeypatch.setattr(
        mod,
        "load_task_yaml",
        lambda _path: {"task_id": "T003_prompt", "prompt": prompt},
    )
    monkeypatch.setattr(mod, "restart_gateway", lambda _path, _port: True)
    monkeypatch.setattr(mod, "verify_mcp_tools", lambda _path: [])
    monkeypatch.setattr(mod, "get_model_config", lambda _cfg: {"model_id": model})
    monkeypatch.setattr(mod.signal, "signal", lambda _sig, _handler: None)

    def interrupt(_delay: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(mod.time, "sleep", interrupt)

    mod.run_debug(
        SimpleNamespace(task=str(task_dir), config=None, sandbox_image="custom:latest")
    )

    out = capsys.readouterr().out
    assert "Debug Session Ready" in out
    assert ("stop_container", "dbg-3") in events
    if not isinstance(model, str):
        assert "Or send messages via API:" not in out
        return
    command = out.split("Or send messages via API:\n", 1)[1].split("\n\n", 1)[0]
    args = shlex.split(command.replace("\\\n", ""))
    assert args[:-1] == [
        "curl",
        "-s",
        "-X",
        "POST",
        "http://127.0.0.1:18789/v1/chat/completions",
        "-H",
        "Content-Type: application/json",
        "-d",
    ]
    assert json.loads(args[-1]) == {
        "model": model,
        "messages": [{"role": "user", "content": expected}],
    }
