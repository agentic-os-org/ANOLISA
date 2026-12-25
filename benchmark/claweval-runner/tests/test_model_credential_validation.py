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
