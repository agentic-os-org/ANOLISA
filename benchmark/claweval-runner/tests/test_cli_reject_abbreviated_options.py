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

"""CLI option abbreviations must be rejected instead of silently accepted."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

RUNNER_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = RUNNER_DIR / "scripts"
SRC_DIR = RUNNER_DIR / "src"

CASES = [
    ("debug_task.py", ["--conf", "x"], ["--config", "x"]),
    ("generate_trial_reports.py", ["--conf", "x"], ["--config", "x"]),
    ("summarize_results.py", ["--conf", "x"], ["--config", "x"]),
    ("prompt_task.py", ["--conf", "x"], ["--config", "x"]),
    ("analyze.py", ["--conf", "x"], ["--config", "x"]),
    ("check_api_key.py", ["--conf", "x"], ["--config", "x"]),
    ("check_judge_multimodal.py", ["--conf", "x"], ["--config", "x"]),
    ("check_openclaw_env.py", ["--conf", "x"], ["--config", "x"]),
    (
        "compare_batch_results.py",
        ["--baseline", "a", "--candidate", "b", "--out", "c"],
        ["--baseline", "a", "--candidate", "b", "--output", "c"],
    ),
    ("compare_session_trace_tokens.py", ["--ro", "x"], ["--root", "x"]),
    ("configure_model.py", ["--api", "x"], ["--api-key", "x"]),
    ("configure_openclaw.py", ["--conf", "x"], ["--config", "x"]),
    ("list_tasks.py", ["--pre", "T"], ["--prefix", "T"]),
    ("run_integration_test.py", ["--conf", "x"], ["--config", "x"]),
    ("run_task_compare.py", ["--conf", "x"], ["--config", "x"]),
    ("setup_env.py", ["--che"], ["--check"]),
    ("task_index_map.py", ["--pre", "T"], ["--prefix", "T"]),
]

_SETUP_ENV_WRAPPER = (
    "import collections, runpy, sys\n"
    "if sys.version_info < (3, 11):\n"
    "    vi = collections.namedtuple('vi', 'major minor micro releaselevel serial')\n"
    "    sys.version_info = vi(3, 11, 0, 'final', 0)\n"
    "script = sys.argv[1]\n"
    "sys.argv = [script, *sys.argv[2:]]\n"
    "runpy.run_path(script, run_name='__main__')\n"
)


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(SRC_DIR), os.environ.get("PYTHONPATH")]))}
    if extra:
        env.update(extra)
    return env


def _run(script: str, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    script_path = SCRIPTS_DIR / script
    if script == "setup_env.py":
        cmd = [sys.executable, "-c", _SETUP_ENV_WRAPPER, str(script_path), *args]
    else:
        cmd = [sys.executable, str(script_path), *args]
    return subprocess.run(
        cmd,
        cwd=RUNNER_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        env=env if env is not None else _env(),
    )


@pytest.mark.parametrize(("script", "abbrev", "full"), CASES)
def test_abbreviated_option_is_rejected(script: str, abbrev: list[str], full: list[str]) -> None:
    result = _run(script, *abbrev)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "unrecognized arguments" in result.stderr


@pytest.mark.parametrize(("script", "abbrev", "full"), CASES)
def test_full_option_still_reaches_help(script: str, abbrev: list[str], full: list[str]) -> None:
    result = _run(script, *full, "--help")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "usage:" in result.stdout.lower()


def _fake_claw_eval(root: Path) -> Path:
    package = root / "claw_eval"
    (package / "graders").mkdir(parents=True)
    (package / "models").mkdir()
    (package / "trace").mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "graders" / "__init__.py").write_text("", encoding="utf-8")
    (package / "graders" / "registry.py").write_text(
        "def get_grader(*args, **kwargs):\n    raise RuntimeError('stub')\n", encoding="utf-8"
    )
    (package / "graders" / "llm_judge.py").write_text(
        "class LLMJudge:\n    def __init__(self, *args, **kwargs):\n        pass\n",
        encoding="utf-8",
    )
    (package / "models" / "__init__.py").write_text("", encoding="utf-8")
    (package / "models" / "scoring.py").write_text(
        "def compute_task_score(value):\n    return value\n"
        "def is_pass(value):\n    return True\n",
        encoding="utf-8",
    )
    (package / "models" / "task.py").write_text(
        "class TaskDefinition:\n    pass\n", encoding="utf-8"
    )
    (package / "trace" / "__init__.py").write_text("", encoding="utf-8")
    (package / "trace" / "reader.py").write_text(
        "def load_trace(*args, **kwargs):\n    raise RuntimeError('stub')\n", encoding="utf-8"
    )
    return root


@pytest.mark.parametrize(
    ("script", "abbrev", "full"),
    [
        (
            "mcp_mock_services.py",
            ["--task-yaml", "{task}", "--he"],
            ["--task-yaml", "{task}", "--help"],
        ),
        (
            "mcp_sandbox_tools.py",
            ["--sandbox-url", "http://127.0.0.1:1", "--he"],
            ["--sandbox-url", "http://127.0.0.1:1", "--help"],
        ),
        (
            "session_trace_converter.py",
            ["--session", "s", "--task-yaml", "t", "--output", "o", "--he"],
            ["--session", "s", "--task-yaml", "t", "--output", "o", "--help"],
        ),
        (
            "grader_runner.py",
            ["--trace", "t", "--task-yaml", "y", "--he"],
            ["--trace", "t", "--task-yaml", "y", "--help"],
        ),
    ],
)
def test_ce_runner_entrypoints_reject_abbreviations(
    tmp_path: Path, script: str, abbrev: list[str], full: list[str]
) -> None:
    task = tmp_path / "task.yaml"
    task.write_text("task_id: T001\n", encoding="utf-8")
    env = _env({
        "PYTHONPATH": os.pathsep.join(
            filter(
                None,
                [
                    str(_fake_claw_eval(tmp_path / "fake")),
                    str(SRC_DIR),
                    os.environ.get("PYTHONPATH"),
                ],
            )
        )
    })
    script_path = SRC_DIR / "ce_runner" / script
    abbrev_args = [arg.format(task=task) for arg in abbrev]
    full_args = [arg.format(task=task) for arg in full]

    result = subprocess.run(
        [sys.executable, str(script_path), *abbrev_args],
        cwd=RUNNER_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        env=env,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "unrecognized arguments" in result.stderr

    result = subprocess.run(
        [sys.executable, str(script_path), *full_args],
        cwd=RUNNER_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "usage:" in result.stdout.lower()


@pytest.mark.parametrize(
    ("abbrev", "full"),
    [
        (["run", "--conf", "x"], ["run", "--config", "x"]),
        (["batch", "--conf", "x"], ["batch", "--config", "x"]),
    ],
)
def test_ce_runner_subcommands_reject_abbreviations(
    abbrev: list[str], full: list[str]
) -> None:
    env = _env()
    result = subprocess.run(
        [sys.executable, "-m", "ce_runner", *abbrev],
        cwd=RUNNER_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        env=env,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "unrecognized arguments" in result.stderr

    result = subprocess.run(
        [sys.executable, "-m", "ce_runner", *full, "--help"],
        cwd=RUNNER_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "usage:" in result.stdout.lower()
