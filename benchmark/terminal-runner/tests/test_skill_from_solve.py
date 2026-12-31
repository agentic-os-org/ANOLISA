"""Regressions for skill hints generated from shell solutions."""

import asyncio
import importlib.util
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest


def _load_agent():
    source = Path(__file__).parents[1] / "external_agent" / "openclaw_external_agent.py"
    modules = {}
    for name in (
        "harbor",
        "harbor.agents",
        "harbor.agents.base",
        "harbor.environments",
        "harbor.environments.base",
        "harbor.models",
        "harbor.models.agent",
        "harbor.models.agent.context",
    ):
        modules[name] = types.ModuleType(name)
    modules["harbor.agents.base"].BaseAgent = object
    modules["harbor.environments.base"].BaseEnvironment = object
    modules["harbor.models.agent.context"].AgentContext = object
    spec = importlib.util.spec_from_file_location(
        "terminal_runner_openclaw_agent", source
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module.OpenClawExternalAgent


def test_auto_skill_preserves_quoted_hashes_and_removes_real_comments(tmp_path):
    solve_path = tmp_path / "sample-task" / "solution" / "solve.sh"
    solve_path.parent.mkdir(parents=True)
    commands = [
        'echo "revenue #1 in Q3" > report.txt',
        "sed 's/old #value/new/' config.ini",
        'echo "escaped \\" # still quoted"',
        r"echo escaped\ #value",
        r"echo escaped\#value",
        'echo "quoted #value" # remove this comment',
        "echo keep # remove this comment",
        "echo tab\t# remove this too",
        "echo after # remove this comment",
    ]
    solve_path.write_text("\n".join(commands), encoding="utf-8")

    hint = _load_agent()._auto_skill_from_solve(str(solve_path))

    for command in commands[:5]:
        assert command in hint
    assert 'echo "quoted #value"`' in hint
    assert 'echo "quoted #value" # remove' not in hint
    assert "echo keep # remove" not in hint
    assert "echo tab\t# remove" not in hint
    assert "echo after # remove" not in hint
    assert "echo keep`" in hint
    assert "echo tab`" in hint
    assert "echo after`" in hint


def test_auto_skill_keeps_heredoc_body_unchanged(tmp_path):
    solve_path = tmp_path / "sample-task" / "solution" / "solve.sh"
    solve_path.parent.mkdir(parents=True)
    solve_path.write_text(
        "cat <<'EOF' > output.txt\nquoted # content\nEOF\n", encoding="utf-8"
    )

    hint = _load_agent()._auto_skill_from_solve(str(solve_path))

    assert "quoted # content" in hint


def test_auto_skill_preserves_hash_after_non_breaking_space(tmp_path):
    solve_path = tmp_path / "sample-task" / "solution" / "solve.sh"
    solve_path.parent.mkdir(parents=True)
    command = "echo left\u00a0#right"
    solve_path.write_text(command + "\n", encoding="utf-8")

    agent = _load_agent()
    with patch("builtins.open", side_effect=lambda path: Path(path).open(encoding="utf-8")):
        hint = agent._auto_skill_from_solve(str(solve_path))

    assert f"`{command}`" in hint


@pytest.mark.parametrize(
    ("env_name", "session"),
    [
        ("report__daily", "report__daily__Abc1234"),
        ("report__daily", "custom-trial"),
        ("report__daily__Abc1234", None),
        ("report__daily__Abc1234", "Abc1234"),
        ("report__daily__Abc1234", " Abc1234 "),
        ("report__daily__Abc1234", "\treport__daily__Abc1234\n"),
        ("report__daily__Abc1234", "report__daily__Abc1234"),
    ],
)
def test_setup_keeps_double_underscore_in_task_hint(
    runner, tmp_path, monkeypatch, env_name, session
):
    monkeypatch.setenv("DATASET_DIR", str(tmp_path))
    for task, hint in (("report", "other task"), ("report__daily", "daily hint")):
        (tmp_path / task).mkdir()
        (tmp_path / task / "skill.md").write_text(hint, encoding="utf-8")

    agent = runner.OpenClawExternalAgent()
    env = types.SimpleNamespace(environment_name=env_name, session_id=session)
    monkeypatch.setattr(agent, "_detect_harbor_container", AsyncMock(return_value="cid"))
    monkeypatch.setattr(agent, "_validate_docker_container", AsyncMock())
    monkeypatch.setattr(agent, "_setup_container_info", AsyncMock())
    monkeypatch.setattr(agent, "_sync_run_openclaw", lambda cmd, env, cancelled: (0, "", ""))

    asyncio.run(agent.setup(env))

    prompt = agent._build_initial_instruction("task", "cid")
    assert env.session_id == session
    assert "daily hint" in prompt
    assert "other task" not in prompt


def test_manual_skill_uses_utf8_even_with_an_ascii_default(runner, tmp_path, monkeypatch):
    monkeypatch.setenv("DATASET_DIR", str(tmp_path))
    task = tmp_path / "sample-task"
    task.mkdir()
    hint = "Run the caf\u00e9 test \u2192 check logs"
    (task / "skill.md").write_text(hint, encoding="utf-8")
    agent = runner.OpenClawExternalAgent()
    agent._task_name = task.name

    def ascii_open(path, mode="r", encoding="ascii"):
        return Path(path).open(mode, encoding=encoding)

    with patch.object(runner, "open", ascii_open, create=True):
        assert agent._load_skill_hint() == hint


def test_unusable_manual_hint_does_not_abort_or_use_solution(runner, tmp_path, monkeypatch):
    monkeypatch.setenv("DATASET_DIR", str(tmp_path))
    monkeypatch.setenv("SKILL_FROM_SOLUTION", "1")
    task = tmp_path / "sample-task"
    (task / "solution").mkdir(parents=True)
    (task / "solution/solve.sh").write_text("echo answer", encoding="utf-8")
    agent = runner.OpenClawExternalAgent()
    agent._task_name = task.name
    for data in (b"", b" \t\r\n", b"bad\xff", b"broken\x00hint"):
        (task / "skill.md").write_bytes(data)
        assert agent._load_skill_hint() == ""


def test_manual_skill_read_error_does_not_use_solution(runner, tmp_path):
    task = tmp_path / "sample-task"
    (task / "solution").mkdir(parents=True)
    (task / "solution/solve.sh").write_text("echo answer", encoding="utf-8")
    manual = task / "skill.md"
    manual.write_text("manual hint", encoding="utf-8")
    agent = runner.OpenClawExternalAgent(
        extra_env={"DATASET_DIR": str(tmp_path), "SKILL_FROM_SOLUTION": "1"}
    )
    agent._task_name = task.name

    def fail_manual(path, *args, **kwargs):
        if Path(path) == manual:
            raise OSError("read failed")
        return open(path, *args, **kwargs)

    with patch.object(runner, "open", fail_manual, create=True):
        assert agent._load_skill_hint() == ""


def test_trial_opt_out_keeps_solution_out_of_prompt(runner, tmp_path, monkeypatch):
    monkeypatch.setenv("DATASET_DIR", str(tmp_path))
    monkeypatch.setenv("SKILL_FROM_SOLUTION", "1")
    solution = tmp_path / "sample-task/solution/solve.sh"
    solution.parent.mkdir(parents=True)
    solution.write_text("echo reference-answer\n", encoding="utf-8")

    def prompt(overrides):
        agent = runner.OpenClawExternalAgent(extra_env=overrides)
        agent._task_name = "sample-task"
        agent._skill_hint = agent._load_skill_hint()
        return agent._build_initial_instruction("task", "container")

    assert "reference-answer" not in prompt({"SKILL_FROM_SOLUTION": "0"})
    assert "reference-answer" not in prompt({"SKILL_FROM_SOLUTION": ""})
    assert "reference-answer" in prompt({})


def test_trial_dataset_and_opt_in_are_scoped_to_one_agent(runner, tmp_path, monkeypatch):
    host = tmp_path / "host"
    trial = tmp_path / "trial"
    monkeypatch.setenv("DATASET_DIR", str(host))
    monkeypatch.setenv("SKILL_FROM_SOLUTION", "0")
    (host / "sample-task").mkdir(parents=True)
    (host / "sample-task/skill.md").write_text("host hint", encoding="utf-8")
    (trial / "sample-task/solution").mkdir(parents=True)
    (trial / "sample-task/solution/solve.sh").write_text("echo trial-solution\n", encoding="utf-8")

    agent = runner.OpenClawExternalAgent(
        extra_env={"DATASET_DIR": str(trial), "SKILL_FROM_SOLUTION": "1"}
    )
    agent._task_name = "sample-task"
    assert "trial-solution" in agent._load_skill_hint()
    (trial / "sample-task/skill.md").write_text("trial hint", encoding="utf-8")
    assert agent._load_skill_hint() == "trial hint"

    other = runner.OpenClawExternalAgent()
    other._task_name = "sample-task"
    assert other._load_skill_hint() == "host hint"


@pytest.mark.parametrize("source", [b"echo bad\x00hint", b"cat <<EOF\nbody\x00text\nEOF"])
def test_unusable_solution_hint_keeps_prompt_launchable(runner, tmp_path, source):
    solution = tmp_path / "sample-task/solution/solve.sh"
    solution.parent.mkdir(parents=True)
    solution.write_bytes(source)
    agent = runner.OpenClawExternalAgent(
        extra_env={"DATASET_DIR": str(tmp_path), "SKILL_FROM_SOLUTION": "1"}
    )
    agent._task_name = "sample-task"
    agent._skill_hint = agent._load_skill_hint()
    prompt = agent._build_initial_instruction("original task", "container")
    subprocess.run([sys.executable, "-c", "pass", "--message", prompt], check=True)
    assert agent._skill_hint == ""
    assert "original task" in prompt
