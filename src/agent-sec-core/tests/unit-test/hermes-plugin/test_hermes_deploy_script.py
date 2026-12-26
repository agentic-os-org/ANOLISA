"""Tests for the Hermes plugin deployment script."""

import os
import subprocess
import tomllib
from pathlib import Path

import pytest

_PLUGIN_DIR = Path(__file__).resolve().parents[3] / "hermes-plugin"
_DEPLOY_SCRIPT = _PLUGIN_DIR / "scripts" / "deploy.sh"
_SHIPPED_CONFIG = (_PLUGIN_DIR / "src" / "config.toml").read_text()


def _deploy(tmp_path: Path, returncode: int = 0) -> Path:
    """Run deploy.sh with stub binaries and return the installed config path."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("hermes", "agent-sec-cli"):
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        HERMES_HOME=str(tmp_path / "hermes-home"),
        HERMES_BIN="hermes",
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
    )
    result = subprocess.run(
        ["bash", str(_DEPLOY_SCRIPT)],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == returncode, result.stderr
    plugins = tmp_path / "hermes-home" / "plugins"
    return plugins / "agent-sec-core-hermes-plugin" / "config.toml"


def test_redeploy_keeps_user_config_and_writes_defaults(tmp_path: Path) -> None:
    config = _deploy(tmp_path)
    assert config.read_text() == _SHIPPED_CONFIG
    edited = _SHIPPED_CONFIG.replace("enable_block = false", "enable_block = true")
    config.write_text(edited)
    config.chmod(0o600)

    _deploy(tmp_path)

    assert config.read_text() == edited
    assert config.stat().st_mode & 0o777 == 0o600
    assert config.with_name("config.toml.dist").read_text() == _SHIPPED_CONFIG


def test_redeploy_appends_only_missing_capability_sections(tmp_path: Path) -> None:
    config = _deploy(tmp_path)
    config.write_text("[capabilities.code-scan]\nenabled = false\ntimeout = 3")

    _deploy(tmp_path)
    _deploy(tmp_path)

    merged = tomllib.loads(config.read_text())["capabilities"]
    expected = tomllib.loads(_SHIPPED_CONFIG)["capabilities"]
    expected["code-scan"] = {"enabled": False, "timeout": 3}
    assert merged == expected


@pytest.mark.parametrize("existing", ["", "# mine\nnote = 1\n"])
def test_redeploy_appends_sections_to_config_without_capabilities(
    tmp_path: Path, existing: str
) -> None:
    config = _deploy(tmp_path)
    config.write_text(existing)

    _deploy(tmp_path)

    merged = tomllib.loads(config.read_text())
    assert merged["capabilities"] == tomllib.loads(_SHIPPED_CONFIG)["capabilities"]
    assert config.read_text().startswith(existing)


def test_redeploy_matches_capability_tables_not_substrings(tmp_path: Path) -> None:
    config = _deploy(tmp_path)
    # observability is only named in a comment, skill-ledger only inside another
    # id; the quoted, commented and dotted forms do define their capability.
    config.write_text(
        "capabilities.pii-scan-user-input.enabled = false\n"
        "# [capabilities.observability]\n"
        '[capabilities."code-scan"]  # mine\n'
        "enabled = false\n"
        "[capabilities.skill-ledger-extra]\n"
        "enabled = false\n"
    )

    _deploy(tmp_path)

    merged = tomllib.loads(config.read_text())["capabilities"]
    expected = tomllib.loads(_SHIPPED_CONFIG)["capabilities"]
    expected["code-scan"] = {"enabled": False}
    expected["pii-scan-user-input"] = {"enabled": False}
    expected["skill-ledger-extra"] = {"enabled": False}
    assert merged == expected


def test_failed_copy_restores_user_config(tmp_path: Path) -> None:
    config = _deploy(tmp_path)
    edited = _SHIPPED_CONFIG.replace("enable_block = false", "enable_block = true")
    config.write_text(edited)
    # A directory where a plugin file belongs makes cp fail part-way.
    manifest = config.with_name("plugin.yaml")
    manifest.unlink()
    manifest.mkdir()

    _deploy(tmp_path, returncode=1)

    assert config.read_text() == edited
