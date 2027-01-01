"""Validate credential fields reject internal whitespace and control/format chars."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
INVALID = ["sk-bad key", " sk\tbad ", "sk\nbad", "sk\u202ebad"]


def _fake_openai_env(tmp_path: Path) -> dict[str, str]:
    fake = tmp_path / "fake"
    fake.mkdir(exist_ok=True)
    (fake / "openai.py").write_text(
        "from types import SimpleNamespace\n"
        "class _Comp:\n"
        "    def create(self, **kw):\n"
        "        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='pong'))])\n"
        "class OpenAI:\n"
        "    def __init__(self, **kw):\n"
        "        self.chat = SimpleNamespace(completions=_Comp())\n",
        encoding="utf-8",
    )
    import os

    return {**os.environ, "PYTHONPATH": str(fake)}


def _run(script: str, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


@pytest.mark.parametrize("value", INVALID)
def test_check_api_key_rejects_malformed_cli_credentials(tmp_path: Path, value: str) -> None:
    env = _fake_openai_env(tmp_path)
    result = _run(
        "check_api_key.py",
        "--api-key", value, "--base-url", "https://example.invalid/v1", "--model-id", "m1",
        env=env,
    )
    assert result.returncode == 2
    assert "Error:" in result.stderr
    assert "must not contain whitespace, control, or format characters" in result.stderr
    assert "OK" not in result.stdout


@pytest.mark.parametrize("field", ["api_key", "base_url", "model_id"])
def test_check_api_key_rejects_malformed_yaml_credentials(tmp_path: Path, field: str) -> None:
    config = tmp_path / "config.yaml"
    values = {"api_key": "sk-ok", "base_url": "https://example.invalid/v1", "model_id": "m1"}
    values[field] = "bad value"
    config.write_text(
        "model:\n" + "".join(f"  {k}: {v}\n" for k, v in values.items()),
        encoding="utf-8",
    )
    result = _run("check_api_key.py", "--config", str(config), env=_fake_openai_env(tmp_path))
    assert result.returncode == 2
    assert "invalid config" in result.stderr


@pytest.mark.parametrize("value", INVALID)
def test_check_judge_rejects_malformed_cli_credentials(tmp_path: Path, value: str) -> None:
    env = _fake_openai_env(tmp_path)
    result = _run(
        "check_judge_multimodal.py",
        "--model", "m1", "--base-url", "https://example.invalid/v1", "--api-key", value,
        env=env,
    )
    assert result.returncode == 1
    assert "[ERROR]" in result.stdout
    assert "must not contain whitespace, control, or format characters" in result.stdout
    assert "PASS:" not in result.stdout


def test_check_judge_rejects_malformed_env_and_yaml_credentials(tmp_path: Path) -> None:
    import os

    env = _fake_openai_env(tmp_path)
    env.update({"JUDGE_MODEL_ID": "m1", "JUDGE_API_KEY": "sk bad"})
    result = _run(
        "check_judge_multimodal.py", "--base-url", "https://example.invalid/v1", env=env
    )
    assert result.returncode == 1
    assert "[ERROR] JUDGE_API_KEY must not contain" in result.stdout
    assert "PASS:" not in result.stdout

    config = tmp_path / "config.yaml"
    config.write_text(
        "judge:\n  model_id: m1\n  base_url: https://example.invalid/v1\n  api_key: sk bad\n",
        encoding="utf-8",
    )
    result = _run(
        "check_judge_multimodal.py", "--config", str(config), env=_fake_openai_env(tmp_path)
    )
    assert result.returncode == 1
    assert "[ERROR] Invalid 'judge.api_key' value" in result.stdout
    assert "PASS:" not in result.stdout


@pytest.mark.parametrize("field", ["--api-key", "--base-url", "--model-id"])
def test_configure_model_rejects_malformed_credentials_without_writing(tmp_path: Path, field: str) -> None:
    config_dir = tmp_path / "claw-eval"
    config_dir.mkdir()
    args = {
        "--api-key": "sk-ok",
        "--base-url": "https://example.invalid/v1",
        "--model-id": "m1",
    }
    args[field] = "bad value"
    result = _run("configure_model.py", "--config-dir", str(config_dir), *[
        item for pair in args.items() for item in pair
    ])
    assert result.returncode == 1
    assert "Error:" in result.stderr
    assert "must not contain whitespace, control, or format characters" in result.stderr
    assert not (config_dir / "config.yaml").exists()


def test_configure_model_trims_valid_credentials(tmp_path: Path) -> None:
    config_dir = tmp_path / "claw-eval"
    config_dir.mkdir()
    result = _run(
        "configure_model.py",
        "--config-dir", str(config_dir),
        "--api-key", "  sk-ok  ",
        "--base-url", "  https://example.invalid/v1  ",
        "--model-id", "  m1  ",
    )
    assert result.returncode == 0, result.stderr
    text = (config_dir / "config.yaml").read_text(encoding="utf-8")
    assert "api_key: sk-ok" in text
    assert "base_url: https://example.invalid/v1" in text
    assert "model_id: m1" in text


def test_clean_credential_rejects_nul_and_control_characters() -> None:
    sys.path.insert(0, str(SCRIPTS))
    from credential_validation import CredentialError, clean_credential

    for value in ("sk\x00bad", "sk\x1fbad", "sk\u200bbad"):
        with pytest.raises(CredentialError, match="must not contain"):
            clean_credential("api_key", value)


def _interactive_input(*values: str) -> str:
    return "\n".join(values) + "\n"


def test_configure_model_interactive_rejects_malformed_credentials(tmp_path: Path) -> None:
    config_dir = tmp_path / "claw-eval"
    config_dir.mkdir()
    stdin = _interactive_input(
        "sk bad", "y",
        "m1", "https://example.invalid/v1",
        "m1", "https://example.invalid/v1",
        "m1", "https://example.invalid/v1",
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "configure_model.py"), "--config-dir", str(config_dir)],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Error:" in result.stderr
    assert "must not contain whitespace, control, or format characters" in result.stderr
    assert not (config_dir / "config.yaml").exists()


def test_configure_model_interactive_rejects_malformed_env_default(tmp_path: Path) -> None:
    import os

    config_dir = tmp_path / "claw-eval"
    config_dir.mkdir()
    stdin = _interactive_input(
        "sk-ok", "y",
        "", "", "", "", "", "",
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "configure_model.py"), "--config-dir", str(config_dir)],
        input=stdin,
        capture_output=True,
        text=True,
        env={**os.environ, "MODEL_ID": "bad model"},
        check=False,
    )
    assert result.returncode == 1
    assert "MODEL_ID must not contain" in result.stderr
    assert not (config_dir / "config.yaml").exists()


def test_unicode_break_in_judge_env_cannot_select_default_endpoint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import Mock

    monkeypatch.syspath_prepend(str(SCRIPTS))
    import check_judge_multimodal as judge

    probe = Mock(return_value=True)
    monkeypatch.setattr(judge, "check_multimodal", probe)
    args = ["--model", "demo", "--api-key", "sample"]
    for value in ("\u2028", "\u2029", " \u2028\u2029 "):
        monkeypatch.setenv("JUDGE_BASE_URL", value)
        with pytest.raises(SystemExit) as exit_info:
            judge.main(args)
        probe.assert_not_called()
        assert exit_info.value.code == 1
        output = capsys.readouterr().out
        assert "[ERROR] JUDGE_BASE_URL must not contain" in output
        assert "Base URL:" not in output
        assert "sample" not in output


def test_unicode_break_in_judge_yaml_cannot_select_default_endpoint(
    tmp_path: Path,
) -> None:
    config = tmp_path / "judge.yaml"
    env = _fake_openai_env(tmp_path)
    # PyYAML decodes both the named escapes and the four-digit code points.
    for escape in (r"\L", r"\P", r"\u2028", r"\u2029"):
        config.write_text(
            "judge:\n"
            "  api_key: sample\n"
            "  model_id: demo\n"
            f'  base_url: "{escape}"\n',
            encoding="utf-8",
        )
        result = _run("check_judge_multimodal.py", "--config", str(config), env=env)
        assert result.returncode == 1, escape
        assert "Invalid 'judge.base_url' value" in result.stdout
        assert "must not contain" in result.stdout
        assert "Base URL:" not in result.stdout
        assert "sample" not in result.stdout + result.stderr


def test_unicode_break_cannot_inherit_simulator_fields_from_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import Mock

    monkeypatch.syspath_prepend(str(SCRIPTS))
    import check_api_key

    run = Mock(return_value=0)
    monkeypatch.setattr(check_api_key, "run", run)
    config = tmp_path / "roles.yaml"
    for field in ("api_key", "base_url", "model_id"):
        for escape in (r"\u2028", r"\u2029"):
            config.write_text(
                "judge:\n"
                "  api_key: sample\n"
                "  base_url: https://example.invalid/v1\n"
                "  model_id: demo\n"
                "user_agent_model:\n"
                f'  {field}: "{escape}"\n',
                encoding="utf-8",
            )
            status = check_api_key.main(["--config", str(config)])
            run.assert_not_called()
            assert status == 2
            error = capsys.readouterr().err
            assert f"section 'user_agent_model' field '{field}'" in error
            assert "sample" not in error


def test_unicode_break_in_direct_probe_flags_is_not_trimmed(tmp_path: Path) -> None:
    env = _fake_openai_env(tmp_path)
    for script, model_flag, status in (
        ("check_api_key.py", "--model-id", 2),
        ("check_judge_multimodal.py", "--model", 1),
    ):
        values = {
            "--api-key": "sample",
            "--base-url": "https://example.invalid/v1",
            model_flag: "demo",
        }
        for flag, text in values.items():
            args = {**values, flag: f"\u2028{text}\u2029"}
            argv = [arg for pair in args.items() for arg in pair]
            result = _run(script, *argv, env=env)
            assert result.returncode == status, (script, flag)
            output = result.stdout + result.stderr
            assert f"{flag} must not contain" in output
            assert text not in output
            assert "Traceback" not in output


def test_unicode_break_in_model_yaml_does_not_skip_a_role(tmp_path: Path) -> None:
    env = _fake_openai_env(tmp_path)
    config = tmp_path / "config.yaml"
    for escape in (r"\L", r"\P"):
        config.write_text(
            "model:\n"
            f'  api_key: "{escape}"\n'
            "  base_url: https://example.invalid/v1\n"
            "  model_id: model\n"
            "judge:\n"
            "  api_key: sample\n"
            "  base_url: https://example.invalid/v1\n"
            "  model_id: judge\n",
            encoding="utf-8",
        )
        result = _run("check_api_key.py", "--config", str(config), env=env)
        assert result.returncode == 2, escape
        assert "invalid config: section 'model' field 'api_key'" in result.stderr
        assert "Summary:" not in result.stdout


def test_unicode_break_in_config_flags_prevents_fallback_and_writes(
    tmp_path: Path,
) -> None:
    env = {
        "MODEL_BASE_URL": "https://example.invalid/fallback",
        "MODEL_ID": "fallback-model",
        "JUDGE_MODEL_ID": "fallback-judge",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
    }
    for flag in ("--base-url", "--model-id", "--judge-model-id"):
        for value in ("\u2028", "\u2029"):
            result = _run(
                "configure_model.py",
                "--config-dir",
                str(tmp_path),
                "--api-key",
                "sample",
                flag,
                value,
                env=env,
            )
            assert result.returncode == 1, (flag, value)
            assert f"{flag} must not contain" in result.stderr
            assert "sample" not in result.stdout + result.stderr
            assert not list(tmp_path.iterdir())


def test_unicode_break_in_model_env_preserves_all_existing_files(
    tmp_path: Path,
) -> None:
    files = {
        "config.yaml": b"model: {}\r\n",
        "config_general.yaml": b"judge: {}\n",
        "config_user_agent.yaml": b"user_agent_model: {}\n",
        "config_multimodal.yaml": b"# keep comment\n",
    }
    for name, original in files.items():
        (tmp_path / name).write_bytes(original)
    for variable, value in (
        ("MODEL_API_KEY", "sample\u2028"),
        ("MODEL_BASE_URL", "\u2029https://example.invalid/v1"),
        ("MODEL_ID", " \u2028demo "),
        ("JUDGE_MODEL_ID", "demo\u2029 "),
    ):
        result = _run(
            "configure_model.py",
            "--config-dir",
            str(tmp_path),
            "--non-interactive",
            env={
                "MODEL_API_KEY": "sample",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUTF8": "1",
                variable: value,
            },
        )
        assert result.returncode == 1, variable
        assert f"{variable} must not contain" in result.stderr
        assert "sample" not in result.stdout + result.stderr
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == files


def test_unicode_break_in_interactive_env_defaults_stops_before_update(
    tmp_path: Path,
) -> None:
    for name, value in (("MODEL_BASE_URL", "\u2029"), ("JUDGE_MODEL_ID", "\u2028")):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPTS / "configure_model.py"),
                "--config-dir",
                str(tmp_path),
            ],
            input=_interactive_input("sample", "y", "", "", "", "", "", ""),
            capture_output=True,
            text=True,
            env={"PYTHONUTF8": "1", name: value},
            timeout=15,
            check=False,
        )
        assert result.returncode == 1, name
        assert f"{name} must not contain" in result.stderr
        assert "Updating config files" not in result.stdout
        assert not (tmp_path / "config.yaml").exists()


def test_valid_space_padding_keeps_config_fallbacks(tmp_path: Path) -> None:
    import yaml

    for blank in (" ", "\t\r\n", "\u3000"):
        result = _run(
            "configure_model.py",
            "--config-dir",
            str(tmp_path),
            "--non-interactive",
            "--base-url",
            blank,
            env={
                "MODEL_API_KEY": "  sample  ",
                "MODEL_BASE_URL": "\u00a0https://example.invalid/v1\u00a0",
                "MODEL_ID": "\u3000demo\u3000",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUTF8": "1",
            },
        )
        assert result.returncode == 0, result.stderr
        config = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
        assert config["model"]["model_id"] == "demo"
        for role in ("model", "judge", "user_agent_model"):
            assert config[role]["base_url"] == "https://example.invalid/v1"
            assert config[role]["api_key"] == "sample"
