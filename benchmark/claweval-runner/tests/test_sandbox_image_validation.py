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

"""Offline tests for --sandbox-image validation across ce_runner entry points."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ce_runner import batch_runner, run_task, sandbox, sandbox_helpers, tool_injector

VALID_IMAGES = [
    "claw-eval-agent:latest",
    "localhost:5000/team/claw-eval-agent:v1.2.3",
    "ghcr.io/agentic-os-org/claw-eval-agent@sha256:" + "a" * 64,
    "registry.example.com:8443/org/agent_img:2026.12-rc1",
    "1234567890abcdef",
]

INVALID_IMAGES = [
    ("", "must not be blank"),
    ("   ", "must not be blank"),
    ("\u00a0", "must not be blank"),
    (" claw-eval-agent:latest", "whitespace"),
    ("claw-eval-agent:latest ", "whitespace"),
    ("claw eval:latest", "whitespace"),
    ("claw\u00a0eval:latest", "whitespace"),
    ("claw\x00eval:latest", "control characters"),
    ("claw\neval:latest", "control characters"),
    ("claw\x7feval:latest", "control characters"),
    ("claw\u0085eval:latest", "control characters"),
    ("\u009f", "control characters"),
    ("-bad:latest", "must not start with '-'"),
    ("--privileged", "must not start with '-'"),
]

SAMPLE_BAD = ["", "   ", "bad img:v1", "img\u0085:v1", "-bad:v1"]


@pytest.mark.parametrize("image", VALID_IMAGES)
def test_validate_and_resolve_accept_valid_docker_references(image: str) -> None:
    assert sandbox_helpers.validate_sandbox_image(image) == image
    assert sandbox_helpers.resolve_sandbox_image(image) == image


def test_resolve_sandbox_image_uses_default_only_when_omitted() -> None:
    assert sandbox_helpers.resolve_sandbox_image(None) == sandbox_helpers.DEFAULT_SANDBOX_IMAGE
    with pytest.raises(ValueError, match="non-empty string"):
        sandbox_helpers.validate_sandbox_image(None)
    with pytest.raises(ValueError, match="non-empty string"):
        sandbox_helpers.validate_sandbox_image(123)


@pytest.mark.parametrize(("bad_image", "pattern"), INVALID_IMAGES)
def test_validate_and_resolve_reject_invalid_images(bad_image: str, pattern: str) -> None:
    with pytest.raises(ValueError, match=pattern):
        sandbox_helpers.validate_sandbox_image(bad_image)
    with pytest.raises(ValueError, match=pattern):
        sandbox_helpers.resolve_sandbox_image(bad_image)


@pytest.mark.parametrize(
    "argv",
    [
        ["ce-runner", "run", "T001", "--sandbox-image", ""],
        ["ce-runner", "run", "T001", "--sandbox-image", "   "],
        ["ce-runner", "run", "T001", "--sandbox-image", "img\u0085:v1"],
        ["ce-runner", "run", "T001", "--sandbox-image=-bad:v1"],
        ["ce-runner", "T001", "--sandbox-image", ""],
        ["ce-runner", "batch", "--dry-run", "--sandbox-image", ""],
        ["ce-runner", "batch", "--dry-run", "--sandbox-image", "my img:v1"],
        ["ce-runner", "batch", "--dry-run", "--sandbox-image", "img\u0085:v1"],
        ["ce-runner", "batch", "--dry-run", "--sandbox-image=--privileged"],
    ],
)
def test_cli_rejects_invalid_sandbox_image_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(run_task, "run_single", lambda *_a, **_kw: calls.append("run"))
    monkeypatch.setattr(batch_runner, "run_batch", lambda *_a, **_kw: calls.append("batch"))
    with pytest.raises(SystemExit) as excinfo:
        run_task.main()
    assert excinfo.value.code == 2
    assert calls == []


@pytest.mark.parametrize("bad_image", SAMPLE_BAD)
def test_run_single_and_batch_reject_invalid_sandbox_image_before_setup(
    monkeypatch: pytest.MonkeyPatch, bad_image: str
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(run_task, "load_config", lambda *_a, **_kw: calls.append("config"))
    monkeypatch.setattr(run_task, "resolve_task", lambda *_a, **_kw: calls.append("task"))
    monkeypatch.setattr(run_task, "make_trace_dir", lambda *_a, **_kw: calls.append("trace"))
    monkeypatch.setattr(run_task, "check_gateway", lambda *_a, **_kw: calls.append("gateway"))

    run_args = SimpleNamespace(
        task="T001", timeout=60, config=None, sandbox_image=bad_image, trace_prefix="openclaw"
    )
    with pytest.raises(SystemExit) as excinfo:
        run_task.run_single(run_args)
    assert excinfo.value.code == 1
    assert calls == []

    batch_args = SimpleNamespace(
        tasks_dir=None, tasks_file=None, tasks_string=None, tag=None, range=None,
        filter=None, prefix=None, parallel=2, grade_parallel=0, chunk_size=2,
        config=None, timeout=60, trials=1, sandbox_image=bad_image,
        trace_prefix="openclaw", skip_preflight=True, dry_run=True,
        resume_from=None, retry_failed=False,
    )
    with pytest.raises(SystemExit) as excinfo:
        batch_runner.run_batch(
            batch_args,
            get_judge_config=lambda _cfg: calls.append("judge") or {},
            get_model_config=lambda _cfg: calls.append("model") or {},
            get_user_agent_config=lambda _cfg: calls.append("ua") or {},
            discover_tasks=lambda *_a, **_kw: calls.append("discover") or [],
        )
    assert excinfo.value.code == 1
    assert calls == []


@pytest.mark.parametrize("bad_image", SAMPLE_BAD)
def test_runtime_apis_reject_invalid_sandbox_image_before_side_effects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_image: str
) -> None:
    config_file = tmp_path / "openclaw.json"
    config_file.write_text("{}", encoding="utf-8")
    init_calls: list[str] = []
    monkeypatch.setattr(
        tool_injector, "init_config_defaults", lambda *_a, **_kw: init_calls.append("init")
    )
    with pytest.raises(ValueError):
        tool_injector.ToolInjector(config_file).setup_parallel_workers(
            [], parallel=1, sandbox_image=bad_image
        )
    assert init_calls == []
    assert config_file.read_text(encoding="utf-8") == "{}"

    with pytest.raises(ValueError):
        sandbox.execute_task_sandbox(
            str(tmp_path / "missing.yaml"), str(tmp_path), str(tmp_path),
            model_config={}, sandbox_image=bad_image,
        )

    docker_calls: list[str] = []
    monkeypatch.setitem(
        sys.modules, "docker", SimpleNamespace(from_env=lambda: docker_calls.append("docker"))
    )
    with pytest.raises(ValueError):
        sandbox_helpers.start_sandbox_container(bad_image, "run-1", 19001)
    assert docker_calls == []
