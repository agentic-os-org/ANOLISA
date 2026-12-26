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

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from swe_runner.agents import (
    ADAPTER_REGISTRY,
    AGENT_DESCRIPTOR_REGISTRY,
    AgentAdapter,
    AgentDescriptor,
    AgentEnvironmentError,
    register_agent,
    register_agent_descriptor,
)
from swe_runner.cli import app
from swe_runner.cli_commands import CommandUsageError, build_evaluation_config, build_run_settings
from swe_runner.common.logging_config import setup_logging
from swe_runner.common.models import AgentConfig, EvaluationConfig, OutputConfig, Settings
from swe_runner.evaluation import run_evaluation
from swe_runner.run.session import RunSession


def test_build_run_settings_maps_cli_values_to_settings(tmp_path: Path) -> None:
    settings = build_run_settings(
        agent="openclaw",
        subset="lite",
        split="test",
        output=tmp_path,
        timeout=120,
        step_limit=10,
        slice_range="0:2",
        filter_regex="django",
        instance_id="a, b",
        workers=2,
        docker_pull_registry="mirror.local",
        use_skill=False,
        skills_dir=tmp_path / "skills",
        tokenless=True,
        per_case_prompt=True,
        prompts_dir=tmp_path / "prompts",
    )

    assert settings.agent.name == "openclaw"
    assert settings.agent.timeout == 120
    assert settings.agent.step_limit == 10
    assert settings.agent.workers == 2
    assert settings.agent.docker_pull_registry == "mirror.local"
    assert settings.agent.skills_dir == tmp_path / "skills"
    assert settings.agent.tokenless is True
    assert settings.agent.per_case_prompt is True
    assert settings.agent.prompts_dir == tmp_path / "prompts"
    assert settings.dataset.subset == "lite"
    assert settings.dataset.split == "test"
    assert settings.dataset.slice_range == "0:2"
    assert settings.dataset.filter_regex == "django"
    assert settings.dataset.instance_ids == ["a", "b"]
    assert settings.output.output_dir == tmp_path / "run"


def test_build_run_settings_rejects_conflicting_prompt_guidance(tmp_path: Path) -> None:
    with pytest.raises(CommandUsageError, match="mutually exclusive"):
        build_run_settings(
            agent="openclaw",
            subset="lite",
            split="test",
            output=tmp_path,
            timeout=120,
            step_limit=0,
            slice_range=None,
            filter_regex=None,
            instance_id=None,
            workers=1,
            docker_pull_registry=None,
            use_skill=True,
            tokenless=False,
            per_case_prompt=True,
        )


def test_build_run_settings_rejects_unsupported_tokenless_agent(tmp_path: Path) -> None:
    with pytest.raises(CommandUsageError, match="not supported"):
        build_run_settings(
            agent="cosh",
            subset="lite",
            split="test",
            output=tmp_path,
            timeout=120,
            step_limit=0,
            slice_range=None,
            filter_regex=None,
            instance_id=None,
            workers=1,
            docker_pull_registry=None,
            use_skill=False,
            tokenless=True,
            per_case_prompt=False,
        )


def test_build_run_settings_rejects_unsupported_headroom_agent(tmp_path: Path) -> None:
    with pytest.raises(CommandUsageError, match="not supported"):
        build_run_settings(
            agent="cosh",
            subset="lite",
            split="test",
            output=tmp_path,
            timeout=120,
            step_limit=0,
            slice_range=None,
            filter_regex=None,
            instance_id=None,
            workers=1,
            docker_pull_registry=None,
            use_skill=False,
            tokenless=False,
            headroom=True,
            per_case_prompt=False,
        )


def test_build_run_settings_rejects_tokenless_combined_with_headroom(tmp_path: Path) -> None:
    with pytest.raises(CommandUsageError, match="mutually exclusive"):
        build_run_settings(
            agent="openclaw",
            subset="lite",
            split="test",
            output=tmp_path,
            timeout=120,
            step_limit=0,
            slice_range=None,
            filter_regex=None,
            instance_id=None,
            workers=1,
            docker_pull_registry=None,
            use_skill=False,
            tokenless=True,
            headroom=True,
            per_case_prompt=False,
        )


def test_build_run_settings_maps_headroom_into_agent_config(tmp_path: Path) -> None:
    settings = build_run_settings(
        agent="openclaw",
        subset="lite",
        split="test",
        output=tmp_path,
        timeout=120,
        step_limit=0,
        slice_range=None,
        filter_regex=None,
        instance_id=None,
        workers=1,
        docker_pull_registry=None,
        use_skill=False,
        tokenless=False,
        headroom=True,
        per_case_prompt=False,
    )

    assert settings.agent.headroom is True
    assert settings.agent.tokenless is False


@pytest.mark.parametrize(
    ("extra_args", "expected_flag", "expected_detail"),
    [
        (["--timeout", "0"], "--timeout", "greater than 0"),
        (["--workers", "0"], "--workers", "greater than or equal to 1"),
        (["--step-limit", "-1"], "--step-limit", "greater than or equal to 0"),
        (["--temperature", "-0.1"], "--temperature", "greater than or equal to 0"),
        (["--temperature", "2.5"], "--temperature", "less than or equal to 2"),
        (["--temperature", "nan"], "--temperature", "finite"),
        (["--temperature", "inf"], "--temperature", "finite"),
    ],
)
def test_run_cli_reports_usage_error_for_out_of_range_options(
    tmp_path: Path,
    extra_args: list[str],
    expected_flag: str,
    expected_detail: str,
) -> None:
    output = tmp_path / "out"
    with (
        patch("swe_runner.cli_commands.setup_logging") as mock_logging,
        patch("swe_runner.cli_commands.RunSession") as mock_session,
    ):
        result = CliRunner().invoke(app, ["run", "--agent", "openclaw", "--output", str(output), *extra_args])

    mock_logging.assert_not_called()
    mock_session.assert_not_called()
    assert not output.exists()
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Error:" in result.output
    assert expected_flag in result.output
    assert expected_detail in result.output


def test_build_run_settings_converts_model_validation_errors(tmp_path: Path) -> None:
    with pytest.raises(CommandUsageError, match="--temperature.*finite"):
        build_run_settings(
            agent="openclaw",
            subset="lite",
            split="test",
            output=tmp_path,
            timeout=1,
            step_limit=0,
            slice_range=None,
            filter_regex=None,
            instance_id=None,
            workers=1,
            docker_pull_registry=None,
            use_skill=False,
            tokenless=False,
            per_case_prompt=False,
            temperature=float("nan"),
        )


def test_build_evaluation_config_maps_valid_values_and_generates_run_id() -> None:
    explicit = build_evaluation_config(
        subset="verified",
        split="dev",
        workers=2,
        timeout=600,
        run_id="manual-run_1",
        cache_level="base",
        namespace="ghcr.io/my-org",
    )
    assert explicit.subset == "verified"
    assert explicit.split == "dev"
    assert explicit.workers == 2
    assert explicit.timeout == 600
    assert explicit.run_id == "manual-run_1"
    assert explicit.cache_level == "base"
    assert explicit.namespace == "ghcr.io/my-org"

    generated = build_evaluation_config(
        subset="lite",
        split="test",
        workers=4,
        timeout=1800,
        run_id=None,
        cache_level="env",
    )
    assert generated.run_id.startswith("eval-")
    assert generated.namespace == "swebench"

    for local_namespace in ("none", "NONE", None):
        local_cfg = build_evaluation_config(
            subset="lite",
            split="test",
            workers=4,
            timeout=1800,
            run_id="local-run",
            cache_level="env",
            namespace=local_namespace,
        )
        assert local_cfg.namespace is None


@pytest.mark.parametrize(
    ("extra_args", "expected_flag", "expected_detail"),
    [
        (["--workers", "0"], "--workers", "greater than or equal to 1"),
        (["--workers", "-2"], "--workers", "greater than or equal to 1"),
        (["--timeout", "0"], "--timeout", "greater than 0"),
        (["--timeout", "-10"], "--timeout", "greater than 0"),
        (["--cache-level", "bogus"], "--cache-level", "'none', 'base', 'env' or 'instance'"),
        (["--run-id", ""], "--run-id", "single path component"),
        (["--run-id", "   "], "--run-id", "single path component"),
        (["--run-id", " manual "], "--run-id", "single path component"),
        (["--run-id", ".."], "--run-id", "single path component"),
        (["--run-id", "../escape"], "--run-id", "single path component"),
        (["--run-id", "a/b"], "--run-id", "single path component"),
        (["--run-id", r"a\b"], "--run-id", "single path component"),
        (["--subset", "   "], "--subset", "non-empty"),
        (["--split", "   "], "--split", "non-empty"),
        (["--namespace", ""], "--namespace", "Docker image namespace"),
        (["--namespace", "   "], "--namespace", "Docker image namespace"),
        (["--namespace", " swebench "], "--namespace", "Docker image namespace"),
        (["--namespace", " none "], "--namespace", "Docker image namespace"),
        (["--namespace", "my repo"], "--namespace", "Docker image namespace"),
        (["--namespace", "/swebench"], "--namespace", "Docker image namespace"),
        (["--namespace", "swebench/"], "--namespace", "Docker image namespace"),
        (["--namespace", "org//sub"], "--namespace", "Docker image namespace"),
        (["--namespace", "../escape"], "--namespace", "Docker image namespace"),
        (["--namespace", r"org\sub"], "--namespace", "Docker image namespace"),
        (["--namespace", "https://registry.example.com"], "--namespace", "Docker image namespace"),
        (["--namespace", "swebench?tag=1"], "--namespace", "Docker image namespace"),
        (["--namespace", "swebench:latest"], "--namespace", "Docker image namespace"),
        (["--namespace", "ghcr.io/org:v1"], "--namespace", "Docker image namespace"),
        (["--namespace", "localhost:70000/swebench"], "--namespace", "Docker image namespace"),
        (["--namespace", "registry:0000/team"], "--namespace", "Docker image namespace"),
        (["--namespace", "registry:65536/team"], "--namespace", "Docker image namespace"),
        (["--namespace", "registry:065536/team"], "--namespace", "Docker image namespace"),
        (["--namespace", "registry:+5000/team"], "--namespace", "Docker image namespace"),
        (["--namespace", "registry:-1/team"], "--namespace", "Docker image namespace"),
        (["--namespace", "registry:/team"], "--namespace", "Docker image namespace"),
        (["--namespace", "registry:abc/team"], "--namespace", "Docker image namespace"),
        (["--namespace", "[not-ipv6]:5000/swebench"], "--namespace", "Docker image namespace"),
        (["--namespace", "org/UpperCase"], "--namespace", "Docker image namespace"),
        (["--namespace", "Registry/Team"], "--namespace", "Docker image namespace"),
        (["--namespace", "Registry_bad"], "--namespace", "Docker image namespace"),
        (["--namespace", "-Registry"], "--namespace", "Docker image namespace"),
        (["--namespace", "Registry_bad/team"], "--namespace", "Docker image namespace"),
        (["--namespace", "-Registry/team"], "--namespace", "Docker image namespace"),
        (["--namespace", "registry:05000/Team"], "--namespace", "Docker image namespace"),
        (["--namespace", "ghcr.io/org/UpperCase"], "--namespace", "Docker image namespace"),
        (["--namespace", "[::1]:5000/UpperCase"], "--namespace", "Docker image namespace"),
        (["--namespace", "-bad.example.com/swebench"], "--namespace", "Docker image namespace"),
        (["--namespace", "org/bad_"], "--namespace", "Docker image namespace"),
    ],
)
def test_evaluate_cli_reports_usage_error_for_invalid_options(
    tmp_path: Path,
    extra_args: list[str],
    expected_flag: str,
    expected_detail: str,
) -> None:
    preds = tmp_path / "preds.json"
    preds.write_text('{"i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"}}', encoding="utf-8")
    output = tmp_path / "out"
    with (
        patch("swe_runner.cli_commands.setup_logging") as mock_logging,
        patch("swe_runner.cli_commands.run_patch_evaluation") as mock_eval,
    ):
        result = CliRunner().invoke(
            app,
            ["evaluate", "--predictions", str(preds), "--output", str(output), *extra_args],
        )

    mock_logging.assert_not_called()
    mock_eval.assert_not_called()
    assert not output.exists()
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    normalized_output = " ".join(result.output.split())
    assert "Error:" in normalized_output
    assert expected_flag in normalized_output
    assert expected_detail in normalized_output


@pytest.mark.parametrize(
    ("kwargs", "expected_field"),
    [
        ({"workers": 0}, "workers"),
        ({"timeout": 0}, "timeout"),
        ({"cache_level": "invalid"}, "cache_level"),
        ({"run_id": "../escape"}, "run_id"),
        ({"run_id": "   "}, "run_id"),
        ({"subset": "  "}, "subset"),
        ({"split": "  "}, "split"),
        ({"namespace": ""}, "namespace"),
        ({"namespace": "   "}, "namespace"),
        ({"namespace": " swebench "}, "namespace"),
        ({"namespace": " none "}, "namespace"),
        ({"namespace": "my repo"}, "namespace"),
        ({"namespace": "swebench\x00"}, "namespace"),
        ({"namespace": "/swebench"}, "namespace"),
        ({"namespace": "org/../sub"}, "namespace"),
        ({"namespace": "https://registry.example.com"}, "namespace"),
        ({"namespace": "swebench:latest"}, "namespace"),
        ({"namespace": "ghcr.io/my-org:v1"}, "namespace"),
        ({"namespace": "localhost:0/swebench"}, "namespace"),
        ({"namespace": "registry:0000/team"}, "namespace"),
        ({"namespace": "registry:65536/team"}, "namespace"),
        ({"namespace": "registry:065536/team"}, "namespace"),
        ({"namespace": "registry:+5000/team"}, "namespace"),
        ({"namespace": "registry:-1/team"}, "namespace"),
        ({"namespace": "registry:/team"}, "namespace"),
        ({"namespace": "registry:abc/team"}, "namespace"),
        ({"namespace": "[::1]extra/swebench"}, "namespace"),
        ({"namespace": "org/UpperCase"}, "namespace"),
        ({"namespace": "Registry/Team"}, "namespace"),
        ({"namespace": "Registry/team/UpperCase"}, "namespace"),
        ({"namespace": "Registry_bad"}, "namespace"),
        ({"namespace": "-Registry"}, "namespace"),
        ({"namespace": "Registry_bad/team"}, "namespace"),
        ({"namespace": "registry:05000/Team"}, "namespace"),
        ({"namespace": "LOCALHOST/Team"}, "namespace"),
        ({"namespace": "LocalHost/Team"}, "namespace"),
        ({"namespace": "ghcr.io/org/UpperCase"}, "namespace"),
        ({"namespace": "[::1]:5000/UpperCase"}, "namespace"),
        ({"namespace": "bad_host.example.com/swebench"}, "namespace"),
        ({"namespace": "999.999.999.999/swebench"}, "namespace"),
        ({"namespace": "org/a..b"}, "namespace"),
    ],
)
def test_run_evaluation_rejects_invalid_options_before_side_effects(
    tmp_path: Path,
    kwargs: dict[str, object],
    expected_field: str,
) -> None:
    preds = tmp_path / "preds.json"
    preds.write_text('{"i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"}}', encoding="utf-8")
    output = tmp_path / "evaluate"
    with patch("swebench.run_evaluation") as mock_backend, pytest.raises(ValueError, match=expected_field):
        run_evaluation(preds, output, **kwargs)  # type: ignore[arg-type]

    mock_backend.assert_not_called()
    assert not output.exists()


@pytest.mark.parametrize(
    "raw_namespace",
    [
        "",
        "   ",
        " none ",
        "https://registry.example.com",
        "../escape",
        "org/UpperCase",
        "Registry/Team",
        "Registry_bad",
        "-Registry",
        "registry:0000/team",
        "registry:65536/team",
        "LOCALHOST/Team",
        "ghcr.io/org/UpperCase",
        "-bad.example.com/swebench",
    ],
)
def test_evaluate_cli_rejects_invalid_namespace_without_creating_or_truncating_logs(
    tmp_path: Path,
    raw_namespace: str,
) -> None:
    preds = tmp_path / "preds.json"
    preds.write_text('{"i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"}}', encoding="utf-8")
    fresh_output = tmp_path / "fresh"
    existing_output = tmp_path / "existing"
    eval_dir = existing_output / "evaluate"
    eval_dir.mkdir(parents=True)
    eval_log = eval_dir / "swe-runner.evaluate.log"
    eval_log.write_text("previous evaluate log\n", encoding="utf-8")
    prior_snapshot = eval_dir / "predictions.normalized.json"
    prior_snapshot.write_text('{"prior": true}\n', encoding="utf-8")

    for target in (fresh_output, existing_output):
        with (
            patch("swe_runner.cli_commands.setup_logging", wraps=setup_logging) as mock_logging,
            patch("swe_runner.evaluation.service._save_normalized_predictions") as mock_snapshot,
            patch("swebench.run_evaluation") as mock_backend,
        ):
            result = CliRunner().invoke(
                app,
                ["evaluate", "--predictions", str(preds), "--output", str(target), "--namespace", raw_namespace],
            )

        mock_logging.assert_not_called()
        mock_snapshot.assert_not_called()
        mock_backend.assert_not_called()
        assert result.exit_code == 1
        assert "Invalid --namespace:" in result.output

    assert not fresh_output.exists()
    assert eval_log.read_text(encoding="utf-8") == "previous evaluate log\n"
    assert prior_snapshot.read_text(encoding="utf-8") == '{"prior": true}\n'
    assert not (eval_dir / "prediction-inputs").exists()


@pytest.mark.parametrize(
    ("raw_namespace", "expected_namespace"),
    [
        ("none", None),
        ("NONE", None),
        ("swebench", "swebench"),
        ("my-org/sub_team-1.2", "my-org/sub_team-1.2"),
        ("ghcr.io/my-org", "ghcr.io/my-org"),
        ("Registry", "Registry"),
        ("LocalHost", "LocalHost"),
        ("LOCALHOST", "LOCALHOST"),
        ("My-Registry.io", "My-Registry.io"),
        ("registry:05000", "registry:05000"),
        ("[::1]:05000", "[::1]:05000"),
        ("LOCALHOST/team", "LOCALHOST/team"),
        ("LocalHost/team", "LocalHost/team"),
        ("LOCALHOST:5000/team", "LOCALHOST:5000/team"),
        ("Registry/team", "Registry/team"),
        ("My-Registry/team/sub", "My-Registry/team/sub"),
        ("MyRegistry.io/team", "MyRegistry.io/team"),
        ("registry:05000/team", "registry:05000/team"),
        ("Registry:05000/team", "Registry:05000/team"),
        ("Registry.Example.COM:5000/swebench", "Registry.Example.COM:5000/swebench"),
        ("127.0.0.1:5000/swebench", "127.0.0.1:5000/swebench"),
        ("[::1]:5000/swebench", "[::1]:5000/swebench"),
        ("[::1]:05000/team", "[::1]:05000/team"),
    ],
)
def test_evaluate_cli_and_run_evaluation_forward_valid_and_local_namespaces(
    tmp_path: Path,
    raw_namespace: str,
    expected_namespace: str | None,
) -> None:
    preds = tmp_path / "preds.json"
    preds.write_text('{"i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"}}', encoding="utf-8")
    cli_output = tmp_path / "cli_out"
    with patch("swe_runner.cli_commands.run_patch_evaluation") as mock_eval:
        result = CliRunner().invoke(
            app,
            ["evaluate", "--predictions", str(preds), "--output", str(cli_output), "--namespace", raw_namespace],
        )
    assert result.exit_code == 0, result.output
    assert mock_eval.call_args.kwargs["namespace"] == expected_namespace

    direct_output = tmp_path / "direct_out"
    with patch("swebench.run_evaluation") as mock_backend:
        run_evaluation(preds, direct_output, run_id="ns-test", namespace=raw_namespace)
    assert mock_backend.call_args.kwargs["namespace"] == expected_namespace


def test_evaluation_config_and_run_evaluation_preserve_existing_snapshots_on_invalid_namespace(tmp_path: Path) -> None:
    from pydantic import ValidationError

    for invalid in (
        123,
        True,
        "org/UpperCase",
        "Registry/Team",
        "Registry/team/UpperCase",
        "Registry_bad",
        "-Registry",
        "Registry-",
        "Registry_bad/team",
        "-Registry/team",
        "Registry-/team",
        "registry:05000/Team",
        "ghcr.io/UpperCase",
        "localhost/UpperCase",
        "LOCALHOST/Team",
        "LocalHost/Team",
        "[::1]:5000/UpperCase",
        "org/-bad",
        "org/bad-",
        "org/a___b",
        "bad-.example.com/org",
        "bad_host.example.com/org",
        "999.999.999.999/org",
        "swebench:tag",
        "ghcr.io/org:tag",
        "[::1]:99999/org",
        "[::1]:0000/org",
        "[::1]:065536/org",
        "localhost:0",
        "registry:0/team",
        "registry:0000/team",
        "registry:65536/team",
        "registry:065536/team",
        "registry:+5000/team",
        "registry:-1/team",
        "registry:/team",
        "registry:abc/team",
        "a//b",
        " none ",
    ):
        with pytest.raises(ValidationError):
            EvaluationConfig.model_validate({"namespace": invalid})

    assert EvaluationConfig(namespace="localhost").namespace == "localhost"
    assert EvaluationConfig(namespace="LocalHost").namespace == "LocalHost"
    assert EvaluationConfig(namespace="LOCALHOST").namespace == "LOCALHOST"
    assert EvaluationConfig(namespace="Registry").namespace == "Registry"
    assert EvaluationConfig(namespace="My-Registry.io").namespace == "My-Registry.io"
    assert EvaluationConfig(namespace="registry:05000").namespace == "registry:05000"
    assert EvaluationConfig(namespace="[::1]:05000").namespace == "[::1]:05000"
    assert EvaluationConfig(namespace="LOCALHOST/team").namespace == "LOCALHOST/team"
    assert EvaluationConfig(namespace="LocalHost/team").namespace == "LocalHost/team"
    assert EvaluationConfig(namespace="localhost:5000").namespace == "localhost:5000"
    assert EvaluationConfig(namespace="LOCALHOST:5000/team").namespace == "LOCALHOST:5000/team"
    assert EvaluationConfig(namespace="Registry/team").namespace == "Registry/team"
    assert EvaluationConfig(namespace="MyRegistry.io/team").namespace == "MyRegistry.io/team"
    assert EvaluationConfig(namespace="registry:05000/team").namespace == "registry:05000/team"
    assert EvaluationConfig(namespace="registry:005000/team").namespace == "registry:005000/team"
    assert EvaluationConfig(namespace="Registry:05000/team").namespace == "Registry:05000/team"
    assert EvaluationConfig(namespace="[::1]:05000/team").namespace == "[::1]:05000/team"
    assert EvaluationConfig(namespace="[::1]/swebench").namespace == "[::1]/swebench"
    assert EvaluationConfig(namespace="ghcr.io/my-org/sub__1").namespace == "ghcr.io/my-org/sub__1"
    assert EvaluationConfig(namespace="None").namespace is None
    assert EvaluationConfig(namespace=None).namespace is None

    preds = tmp_path / "preds.json"
    preds.write_text('{"i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"}}', encoding="utf-8")
    output = tmp_path / "evaluate"
    output.mkdir()
    prior_snapshot = output / "predictions.normalized.json"
    prior_snapshot.write_text('{"prior": true}\n', encoding="utf-8")

    for bad_namespace in ("org/UpperCase", "LOCALHOST/Team", "ghcr.io/org/UpperCase", "swebench:latest"):
        with (
            patch("swe_runner.evaluation.service._install_swebench_rootless_copy_patch") as mock_patch,
            patch("swe_runner.evaluation.service._ensure_docker_host_for_rootless_context") as mock_docker,
            patch("swebench.run_evaluation") as mock_backend,
            pytest.raises(ValueError, match="Invalid evaluation namespace"),
        ):
            run_evaluation(preds, output, run_id="preserve-run", namespace=bad_namespace)

        mock_patch.assert_not_called()
        mock_docker.assert_not_called()
        mock_backend.assert_not_called()
        assert prior_snapshot.read_text(encoding="utf-8") == '{"prior": true}\n'
        assert not (output / "prediction-inputs").exists()


def test_run_evaluation_forwards_normalized_namespace_to_explicit_harness_signature(tmp_path: Path) -> None:
    preds = tmp_path / "preds.json"
    preds.write_text('{"i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"}}', encoding="utf-8")
    received: list[str | None] = []

    def fake_v4_harness(
        dataset_name: str,
        split: str,
        instance_ids: list[str],
        predictions_path: str,
        max_workers: int,
        run_id: str,
        timeout: int,
        namespace: str | None = "swebench",
        report_dir: str = ".",
    ) -> None:
        del dataset_name, split, instance_ids, predictions_path, max_workers, run_id, timeout, report_dir
        received.append(namespace)

    with patch("swebench.run_evaluation", new=fake_v4_harness):
        run_evaluation(preds, tmp_path / "eval_none", run_id="v4-none", namespace="NONE")
        run_evaluation(preds, tmp_path / "eval_reg", run_id="v4-reg", namespace="ghcr.io/my-org")

    assert received == [None, "ghcr.io/my-org"]


@pytest.mark.parametrize("agent_name", ["nonexistent", "", " cosh "])
@pytest.mark.parametrize(
    ("tokenless", "headroom"),
    [(False, False), (True, False), (False, True)],
)
def test_build_run_settings_rejects_unknown_agent_before_option_checks(
    tmp_path: Path,
    agent_name: str,
    tokenless: bool,
    headroom: bool,
) -> None:
    with pytest.raises(CommandUsageError, match=f"Unknown agent '{agent_name}'.*Available agents:"):
        build_run_settings(
            agent=agent_name,
            subset="lite",
            split="test",
            output=tmp_path,
            timeout=120,
            step_limit=0,
            slice_range=None,
            filter_regex=None,
            instance_id=None,
            workers=1,
            docker_pull_registry=None,
            use_skill=False,
            tokenless=tokenless,
            headroom=headroom,
            per_case_prompt=False,
        )


def test_run_cli_rejects_unknown_agent_without_creating_or_truncating_logs(tmp_path: Path) -> None:
    fresh_output = tmp_path / "fresh"
    existing_output = tmp_path / "existing"
    run_log = existing_output / "run" / "swe-runner.run.log"
    run_log.parent.mkdir(parents=True)
    run_log.write_text("previous log line\n", encoding="utf-8")

    for target, extra_args in ((fresh_output, []), (existing_output, ["--tokenless"])):
        with (
            patch("swe_runner.cli_commands.setup_logging") as mock_logging,
            patch("swe_runner.cli_commands.RunSession") as mock_session,
        ):
            result = CliRunner().invoke(
                app,
                ["run", "--agent", "nonexistent", "--output", str(target), *extra_args],
            )

        mock_logging.assert_not_called()
        mock_session.assert_not_called()
        assert result.exit_code == 1
        assert "Unknown agent 'nonexistent'" in result.output
        assert "Available agents:" in result.output
        assert "not supported" not in result.output

    assert not fresh_output.exists()
    assert run_log.read_text(encoding="utf-8") == "previous log line\n"


def test_run_session_rejects_unknown_agent_before_environment_checks(tmp_path: Path) -> None:
    settings = Settings(
        agent=AgentConfig(name="nonexistent"),
        output=OutputConfig(output_dir=tmp_path / "run"),
    )
    with (
        patch(
            "swe_runner.run.session.check_agent_environment",
            side_effect=AgentEnvironmentError("Docker daemon is not accessible"),
        ) as mock_env_check,
        pytest.raises(KeyError, match="Unknown agent 'nonexistent'"),
    ):
        RunSession(settings).execute()

    mock_env_check.assert_not_called()


def test_build_run_settings_accepts_dynamically_registered_agent(tmp_path: Path) -> None:
    class _DummyAdapter(AgentAdapter):
        @property
        def name(self) -> str:
            return "custom-test-agent"

        def prepare(self, instance, settings):  # type: ignore[no-untyped-def]
            raise NotImplementedError

        def run(self, prepared):  # type: ignore[no-untyped-def]
            raise NotImplementedError

    register_agent("custom-test-agent", _DummyAdapter)
    try:
        settings = build_run_settings(
            agent="custom-test-agent",
            subset="lite",
            split="test",
            output=tmp_path,
            timeout=60,
            step_limit=0,
            slice_range=None,
            filter_regex=None,
            instance_id=None,
            workers=1,
            docker_pull_registry=None,
            use_skill=False,
            tokenless=False,
            per_case_prompt=False,
        )
        assert settings.agent.name == "custom-test-agent"
    finally:
        ADAPTER_REGISTRY.pop("custom-test-agent", None)
        AGENT_DESCRIPTOR_REGISTRY.pop("custom-test-agent", None)


def _build_run_settings_for_test(tmp_path: Path, *, agent: str, **overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "agent": agent,
        "subset": "lite",
        "split": "test",
        "output": tmp_path,
        "timeout": 120,
        "step_limit": 0,
        "slice_range": None,
        "filter_regex": None,
        "instance_id": None,
        "workers": 1,
        "docker_pull_registry": None,
        "use_skill": False,
        "tokenless": False,
        "per_case_prompt": False,
        **overrides,
    }
    return build_run_settings(**defaults)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("extra_kwargs", "expected_flag"),
    [
        ({"base_config": Path("openclaw.json")}, "--base-config"),
        ({"temperature": 0.0}, "--temperature"),
        ({"temperature": 0.7}, "--temperature"),
        ({"seed": 0}, "--seed"),
        ({"seed": 42}, "--seed"),
    ],
)
def test_build_run_settings_rejects_unsupported_openclaw_options_for_cosh(
    tmp_path: Path,
    extra_kwargs: dict[str, object],
    expected_flag: str,
) -> None:
    with pytest.raises(CommandUsageError, match=f"{expected_flag} is not supported by agent 'cosh'"):
        _build_run_settings_for_test(tmp_path, agent="cosh", **extra_kwargs)


def test_build_run_settings_accepts_base_config_and_sampling_overrides_for_openclaw(tmp_path: Path) -> None:
    base_config = tmp_path / "openclaw.json"
    settings = _build_run_settings_for_test(tmp_path, agent="openclaw", base_config=base_config, temperature=0.0, seed=0)
    assert (settings.agent.base_config, settings.agent.temperature, settings.agent.seed) == (base_config, 0.0, 0)


@pytest.mark.parametrize(
    ("extra_args", "expected_flag"),
    [
        (["--base-config", "openclaw.json"], "--base-config"),
        (["--temperature", "0.7"], "--temperature"),
        (["--seed", "42"], "--seed"),
    ],
)
def test_run_cli_rejects_unsupported_agent_options_without_creating_or_truncating_logs(
    tmp_path: Path,
    extra_args: list[str],
    expected_flag: str,
) -> None:
    fresh_output = tmp_path / "fresh"
    existing_output = tmp_path / "existing"
    run_log = existing_output / "run" / "swe-runner.run.log"
    run_log.parent.mkdir(parents=True)
    run_log.write_text("previous log line\n", encoding="utf-8")

    for target in (fresh_output, existing_output):
        with (
            patch("swe_runner.cli_commands.setup_logging") as mock_logging,
            patch("swe_runner.cli_commands.RunSession") as mock_session,
        ):
            result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--output", str(target), *extra_args])

        mock_logging.assert_not_called()
        mock_session.assert_not_called()
        assert result.exit_code == 1
        assert f"{expected_flag} is not supported by agent 'cosh'" in result.output

    assert not fresh_output.exists()
    assert run_log.read_text(encoding="utf-8") == "previous log line\n"


@pytest.mark.parametrize(
    ("agent_kwargs", "expected_flag"),
    [
        ({"tokenless": True}, "--tokenless"),
        ({"headroom": True}, "--headroom"),
        ({"base_config": Path("openclaw.json")}, "--base-config"),
        ({"temperature": 0.5}, "--temperature"),
        ({"seed": 7}, "--seed"),
    ],
)
def test_run_session_rejects_unsupported_agent_options_before_construction_and_env_checks(
    tmp_path: Path,
    agent_kwargs: dict[str, object],
    expected_flag: str,
) -> None:
    settings = Settings(
        agent=AgentConfig(name="cosh", **agent_kwargs),  # type: ignore[arg-type]
        output=OutputConfig(output_dir=tmp_path / "run"),
    )
    with (
        patch(
            "swe_runner.run.session.get_agent",
            side_effect=RuntimeError("adapter constructor should not run"),
        ) as mock_get_agent,
        patch(
            "swe_runner.run.session.check_agent_environment",
            side_effect=AgentEnvironmentError("Docker daemon is not accessible"),
        ) as mock_env_check,
        pytest.raises(ValueError, match=f"{expected_flag} is not supported by agent 'cosh'"),
    ):
        RunSession(settings).execute()

    mock_get_agent.assert_not_called()
    mock_env_check.assert_not_called()


def test_run_session_rejects_unsupported_option_before_adapter_constructor_and_env_check(tmp_path: Path) -> None:
    constructor_calls = 0

    class _FailingConstructorAdapter(AgentAdapter):
        def __init__(self) -> None:
            nonlocal constructor_calls
            constructor_calls += 1
            raise RuntimeError("adapter construction failed")

        @property
        def name(self) -> str:
            return "failing-ctor-agent"

        def prepare(self, instance, settings):  # type: ignore[no-untyped-def]
            raise NotImplementedError

        def run(self, prepared):  # type: ignore[no-untyped-def]
            raise NotImplementedError

    register_agent_descriptor(
        AgentDescriptor(
            name="failing-ctor-agent",
            adapter_cls=_FailingConstructorAdapter,
            supported_run_options=("temperature",),
        )
    )
    try:
        settings = Settings(
            agent=AgentConfig(name="failing-ctor-agent", seed=7),
            output=OutputConfig(output_dir=tmp_path / "run"),
        )
        with (
            patch(
                "swe_runner.run.session.check_agent_environment",
                side_effect=AgentEnvironmentError("Docker daemon is not accessible"),
            ) as mock_env_check,
            pytest.raises(ValueError, match="--seed is not supported by agent 'failing-ctor-agent'"),
        ):
            RunSession(settings).execute()

        assert constructor_calls == 0
        mock_env_check.assert_not_called()
    finally:
        ADAPTER_REGISTRY.pop("failing-ctor-agent", None)
        AGENT_DESCRIPTOR_REGISTRY.pop("failing-ctor-agent", None)


@pytest.mark.parametrize(
    "agent_kwargs",
    [
        {},
        {"tokenless": True},
        {"temperature": 0.5, "seed": 7},
    ],
)
def test_run_session_preserves_unknown_agent_key_error_with_run_options(
    tmp_path: Path,
    agent_kwargs: dict[str, object],
) -> None:
    settings = Settings(
        agent=AgentConfig(name="nonexistent", **agent_kwargs),  # type: ignore[arg-type]
        output=OutputConfig(output_dir=tmp_path / "run"),
    )
    with (
        patch("swe_runner.run.session.get_agent") as mock_get_agent,
        patch(
            "swe_runner.run.session.check_agent_environment",
            side_effect=AgentEnvironmentError("Docker daemon is not accessible"),
        ) as mock_env_check,
        pytest.raises(KeyError, match="Unknown agent 'nonexistent'"),
    ):
        RunSession(settings).execute()

    mock_get_agent.assert_not_called()
    mock_env_check.assert_not_called()


def test_build_run_settings_respects_custom_agent_supported_run_options(tmp_path: Path) -> None:
    class _CustomSamplingAdapter(AgentAdapter):
        @property
        def name(self) -> str:
            return "custom-sampling-agent"

        def prepare(self, instance, settings):  # type: ignore[no-untyped-def]
            raise NotImplementedError

        def run(self, prepared):  # type: ignore[no-untyped-def]
            raise NotImplementedError

    register_agent_descriptor(
        AgentDescriptor(
            name="custom-sampling-agent",
            adapter_cls=_CustomSamplingAdapter,
            supported_run_options=("temperature", "seed"),
        )
    )
    try:
        settings = _build_run_settings_for_test(tmp_path, agent="custom-sampling-agent", temperature=0.3, seed=9)
        assert (settings.agent.temperature, settings.agent.seed) == (0.3, 9)
        with pytest.raises(CommandUsageError, match="--base-config is not supported by agent 'custom-sampling-agent'"):
            _build_run_settings_for_test(tmp_path, agent="custom-sampling-agent", base_config=tmp_path / "base.json")
    finally:
        ADAPTER_REGISTRY.pop("custom-sampling-agent", None)
        AGENT_DESCRIPTOR_REGISTRY.pop("custom-sampling-agent", None)


@pytest.mark.parametrize(
    ("raw_registry", "expected"),
    [
        (None, None),
        ("mirror.local", "mirror.local"),
        ("mirror.local/", "mirror.local"),
        ("Mirror.Example.COM:5000/swebench/", "Mirror.Example.COM:5000/swebench"),
        ("localhost", "localhost"),
        ("LOCALHOST:5000/team/swe_v1", "LOCALHOST:5000/team/swe_v1"),
        ("myregistry:5000", "myregistry:5000"),
        ("127.0.0.1:5000/swebench", "127.0.0.1:5000/swebench"),
        ("[::1]:5000/swebench", "[::1]:5000/swebench"),
        ("[2001:db8::1]/org/sub", "[2001:db8::1]/org/sub"),
    ],
)
def test_build_run_settings_accepts_and_normalizes_valid_docker_pull_registry(
    tmp_path: Path,
    raw_registry: str | None,
    expected: str | None,
) -> None:
    settings = _build_run_settings_for_test(tmp_path, agent="cosh", docker_pull_registry=raw_registry)
    assert settings.agent.docker_pull_registry == expected


@pytest.mark.parametrize(
    "bad_registry",
    [
        "",
        "   ",
        "/",
        "//",
        " mirror.local ",
        "mirror local",
        "mirror.local\n",
        "mirror.local\x00",
        "/mirror.local",
        "mirror.local//",
        "mirror.local/swebench//",
        "mirror.local/a//b",
        r"mirror.local\swebench",
        "https://mirror.local",
        "http://localhost:5000/swebench",
        "mirror.local/swebench:latest",
        "mirror.local/swebench@sha256:deadbeef",
        "mirror.local/swebench?tag=1",
        "mirror.local/UpperCase",
        "localhost/Team",
        "[::1]:5000/UpperCase",
        "mirror.local/..",
        "mirror.local/bad_",
        "swebench",
        "myregistry",
        "Registry",
        "1.2.3.999",
        "mirror.local:0",
        "mirror.local:65536",
        "mirror.local:abc",
        "mirror.local:+5000",
        "mirror.local:²",
        "[not-ipv6]:5000",
        "[fe80::1%eth0]:5000",
        "::1",
    ],
)
def test_run_cli_rejects_invalid_docker_pull_registry_before_logging_and_session(
    tmp_path: Path,
    bad_registry: str,
) -> None:
    with pytest.raises(CommandUsageError, match="Invalid --docker-pull-registry:"):
        _build_run_settings_for_test(tmp_path, agent="cosh", docker_pull_registry=bad_registry)

    if "\x00" in bad_registry:
        return

    fresh_output = tmp_path / "fresh"
    existing_output = tmp_path / "existing"
    run_log = existing_output / "run" / "swe-runner.run.log"
    run_log.parent.mkdir(parents=True)
    run_log.write_text("previous run log\n", encoding="utf-8")

    for target in (fresh_output, existing_output):
        with (
            patch("swe_runner.cli_commands.setup_logging") as mock_logging,
            patch("swe_runner.cli_commands.RunSession") as mock_session,
        ):
            result = CliRunner().invoke(
                app,
                ["run", "--agent", "cosh", "--output", str(target), "--docker-pull-registry", bad_registry],
            )
        assert result.exit_code == 1
        assert "Invalid --docker-pull-registry:" in result.output
        mock_logging.assert_not_called()
        mock_session.assert_not_called()

    assert not fresh_output.exists()
    assert run_log.read_text(encoding="utf-8") == "previous run log\n"


@pytest.mark.parametrize("bad_registry", ["", "   ", "/", "https://mirror.local", "mirror.local/UpperCase"])
def test_run_session_rejects_mutated_invalid_docker_pull_registry_before_env_check(
    tmp_path: Path,
    bad_registry: str,
) -> None:
    settings = Settings(agent=AgentConfig(name="cosh"), output=OutputConfig(output_dir=tmp_path / "run"))
    settings.agent.docker_pull_registry = bad_registry
    with (
        patch("swe_runner.run.session.get_agent") as mock_get_agent,
        patch(
            "swe_runner.run.session.check_agent_environment",
            side_effect=AgentEnvironmentError("Docker daemon is not accessible"),
        ) as mock_env_check,
        pytest.raises(ValueError, match="Docker pull registry"),
    ):
        RunSession(settings).execute()

    mock_get_agent.assert_not_called()
    mock_env_check.assert_not_called()


def test_run_and_evaluate_cli_render_bracketed_paths_literally_in_errors(tmp_path: Path) -> None:
    missing_ids = tmp_path / "ids[bold]1.txt"
    missing_preds = tmp_path / "preds[bold]1.json"
    run_res = CliRunner().invoke(app, ["run", "--agent", "cosh", "--instances-file", str(missing_ids)])
    eval_res = CliRunner().invoke(app, ["evaluate", "--predictions", str(missing_preds)])
    assert run_res.exit_code == 1 and "ids[bold]1.txt" in run_res.output
    assert eval_res.exit_code == 1 and "preds[bold]1.json" in eval_res.output
