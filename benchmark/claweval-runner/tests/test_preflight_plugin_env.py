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

"""Offline regression tests for OpenClaw env pinning in ce_runner.preflight."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import MappingProxyType
from unittest.mock import patch

import pytest

from ce_runner import preflight


def _healthy_doctor() -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["openclaw", "plugins", "doctor"],
        returncode=0,
        stdout="No plugin issues detected.\n",
        stderr="",
    )


def test_openclaw_doctor_env_pins_openclaw_config_and_strips_ambient_profile_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    rel_cfg = "./env-profile/openclaw.json"
    expected_cfg = os.path.abspath(rel_cfg)
    expected_state = os.path.dirname(expected_cfg)

    monkeypatch.setenv("OPENCLAW_CONFIG", rel_cfg)
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")
    monkeypatch.setenv("OPENCLAW_PROFILE", "stale-profile")
    monkeypatch.setenv("CE_PREFLIGHT_TEST_MARKER", "keep-me")

    env = preflight._openclaw_doctor_env()

    assert env["OPENCLAW_CONFIG"] == expected_cfg
    assert env["OPENCLAW_CONFIG_PATH"] == expected_cfg
    assert env["OPENCLAW_STATE_DIR"] == expected_state
    assert "OPENCLAW_HOME" not in env
    assert "OPENCLAW_PROFILE" not in env
    assert env["CE_PREFLIGHT_TEST_MARKER"] == "keep-me"
    # Parent process environment must remain untouched.
    assert os.environ["OPENCLAW_CONFIG"] == rel_cfg
    assert os.environ["OPENCLAW_CONFIG_PATH"] == "/stale/openclaw.json"
    assert os.environ["OPENCLAW_STATE_DIR"] == "/stale/state"
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"
    assert os.environ["OPENCLAW_PROFILE"] == "stale-profile"

    # Default ~/.openclaw/openclaw.json fallback when OPENCLAW_CONFIG is unset/blank.
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("OPENCLAW_CONFIG", "   ")

    default_env = preflight._openclaw_doctor_env()
    expected_default_cfg = os.path.abspath(fake_home / ".openclaw" / "openclaw.json")
    assert default_env["OPENCLAW_CONFIG"] == expected_default_cfg
    assert default_env["OPENCLAW_CONFIG_PATH"] == expected_default_cfg
    assert default_env["OPENCLAW_STATE_DIR"] == os.path.dirname(expected_default_cfg)
    assert "OPENCLAW_HOME" not in default_env
    assert "OPENCLAW_PROFILE" not in default_env


def test_check_openclaw_plugins_default_pins_openclaw_config_and_strips_profile_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    expected_cfg = os.path.abspath(fake_home / "isolated" / "openclaw.json")
    expected_state = os.path.dirname(expected_cfg)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("OPENCLAW_CONFIG", "~/isolated/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")
    monkeypatch.setenv("OPENCLAW_PROFILE", "other-profile")
    monkeypatch.setenv("CE_PREFLIGHT_TEST_MARKER", "keep-default")

    with patch.object(
        preflight.subprocess, "run", return_value=_healthy_doctor()
    ) as mock_run:
        assert preflight.check_openclaw_plugins() == []

    mock_run.assert_called_once()
    assert mock_run.call_args.args[0] == ["openclaw", "plugins", "doctor"]
    passed_env = mock_run.call_args.kwargs.get("env")
    assert isinstance(passed_env, dict)
    assert passed_env["OPENCLAW_CONFIG"] == expected_cfg
    assert passed_env["OPENCLAW_CONFIG_PATH"] == expected_cfg
    assert passed_env["OPENCLAW_STATE_DIR"] == expected_state
    assert "OPENCLAW_HOME" not in passed_env
    assert "OPENCLAW_PROFILE" not in passed_env
    assert passed_env["CE_PREFLIGHT_TEST_MARKER"] == "keep-default"
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"
    assert os.environ["OPENCLAW_PROFILE"] == "other-profile"


def test_run_preflight_checks_forwards_explicit_config_path_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    explicit_rel = "./override-profile/openclaw.json"
    expected_cfg = os.path.abspath(explicit_rel)
    expected_state = os.path.dirname(expected_cfg)

    monkeypatch.setenv("OPENCLAW_CONFIG", str(tmp_path / "ambient" / "openclaw.json"))
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")
    monkeypatch.setenv("OPENCLAW_PROFILE", "ambient-profile")

    with (
        patch.object(
            preflight.subprocess, "run", return_value=_healthy_doctor()
        ) as mock_run,
        patch.object(preflight, "check_docker", return_value=[]),
    ):
        ok, errs = preflight.run_preflight_checks(config_path=explicit_rel)

    assert (ok, errs) == (True, [])
    mock_run.assert_called_once()
    passed_env = mock_run.call_args.kwargs.get("env")
    assert isinstance(passed_env, dict)
    assert passed_env["OPENCLAW_CONFIG"] == expected_cfg
    assert passed_env["OPENCLAW_CONFIG_PATH"] == expected_cfg
    assert passed_env["OPENCLAW_STATE_DIR"] == expected_state
    assert "OPENCLAW_HOME" not in passed_env
    assert "OPENCLAW_PROFILE" not in passed_env
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"
    assert os.environ["OPENCLAW_PROFILE"] == "ambient-profile"

    # Zero-arg run_preflight_checks() remains compatible with zero-arg test stubs.
    with (
        patch.object(preflight, "check_openclaw_plugins", list),
        patch.object(preflight, "check_docker", list),
    ):
        assert preflight.run_preflight_checks() == (True, [])


def test_check_openclaw_plugins_explicit_env_takes_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Even when ambient OPENCLAW_CONFIG and config_path are invalid, an explicit
    # env mapping takes precedence and is forwarded as a fresh dict copy.
    monkeypatch.setenv("OPENCLAW_CONFIG", "bad\nconfig")
    caller_env = MappingProxyType(
        {
            "PATH": "/usr/bin",
            "OPENCLAW_CONFIG": "/explicit/openclaw.json",
            "OPENCLAW_CONFIG_PATH": "/explicit/openclaw.json",
            "OPENCLAW_STATE_DIR": "/explicit",
            "OPENCLAW_PROFILE": "caller-owned",
        }
    )

    with patch.object(
        preflight.subprocess, "run", return_value=_healthy_doctor()
    ) as mock_run:
        assert (
            preflight.check_openclaw_plugins(env=caller_env, config_path=tmp_path)
            == []
        )

    mock_run.assert_called_once()
    passed_env = mock_run.call_args.kwargs["env"]
    assert type(passed_env) is dict
    assert passed_env == dict(caller_env)


def test_invalid_config_path_returns_error_without_spawning_openclaw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with patch.object(
        preflight.subprocess,
        "run",
        side_effect=AssertionError("must not spawn openclaw"),
    ):
        # 1. Control characters in ambient OPENCLAW_CONFIG
        monkeypatch.setenv("OPENCLAW_CONFIG", "\t\n")
        errs_ctrl = preflight.check_openclaw_plugins()
        assert len(errs_ctrl) == 1
        assert errs_ctrl[0].startswith("invalid OpenClaw config path:")
        assert "control characters" in errs_ctrl[0]

        # 2. Directory passed as explicit config_path
        monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
        errs_dir = preflight.check_openclaw_plugins(config_path=tmp_path)
        assert len(errs_dir) == 1
        assert errs_dir[0].startswith("invalid OpenClaw config path:")
        assert "directory" in errs_dir[0]

        # 3. Blank explicit config_path forwarded through run_preflight_checks()
        with patch.object(preflight, "check_docker", return_value=[]):
            ok, errs_blank = preflight.run_preflight_checks(config_path="   ")
        assert ok is False
        assert len(errs_blank) == 1
        assert errs_blank[0].startswith("invalid OpenClaw config path:")
        assert "empty" in errs_blank[0]

        # 4. Unavailable/blank HOME with OPENCLAW_CONFIG unset
        monkeypatch.setenv("HOME", "")
        monkeypatch.setenv("USERPROFILE", "")
        errs_home = preflight.check_openclaw_plugins()
        assert len(errs_home) == 1
        assert errs_home[0].startswith("invalid OpenClaw config path:")
        assert "home directory" in errs_home[0]


@pytest.mark.skipif(
    os.name == "nt", reason="POSIX shell shim test for real subprocess env"
)
def test_real_openclaw_shim_observes_default_pinned_env_and_stripped_profile_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    profile_env = tmp_path / "profile-env" / "openclaw.json"
    profile_override = tmp_path / "profile-override" / "openclaw.json"
    expected_env_cfg = os.path.abspath(profile_env)
    expected_override_cfg = os.path.abspath(profile_override)

    shim = bin_dir / "openclaw"
    shim.write_text(
        "#!/bin/sh\n"
        'if [ -n "${OPENCLAW_HOME+x}" ]; then\n'
        '  echo "- envcheck [load]: leaked OPENCLAW_HOME=${OPENCLAW_HOME}"\n'
        "  exit 0\n"
        "fi\n"
        'if [ -n "${OPENCLAW_PROFILE+x}" ]; then\n'
        '  echo "- envcheck [load]: leaked OPENCLAW_PROFILE=${OPENCLAW_PROFILE}"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "${OPENCLAW_CONFIG:-}" != "${EXPECTED_CFG:-}" ]; then\n'
        '  echo "- envcheck [load]: wrong OPENCLAW_CONFIG=${OPENCLAW_CONFIG:-}"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "${OPENCLAW_CONFIG_PATH:-}" != "${EXPECTED_CFG:-}" ]; then\n'
        '  echo "- envcheck [load]: wrong OPENCLAW_CONFIG_PATH=${OPENCLAW_CONFIG_PATH:-}"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "${OPENCLAW_STATE_DIR:-}" != "${EXPECTED_STATE:-}" ]; then\n'
        '  echo "- envcheck [load]: wrong OPENCLAW_STATE_DIR=${OPENCLAW_STATE_DIR:-}"\n'
        "  exit 0\n"
        "fi\n"
        'echo "No plugin issues detected."\n'
        "exit 0\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)

    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("OPENCLAW_CONFIG", str(profile_env))
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")
    monkeypatch.setenv("OPENCLAW_PROFILE", "stale-profile")

    # 1. Default check_openclaw_plugins() picks up OPENCLAW_CONFIG and strips stale vars.
    monkeypatch.setenv("EXPECTED_CFG", expected_env_cfg)
    monkeypatch.setenv("EXPECTED_STATE", os.path.dirname(expected_env_cfg))
    assert preflight.check_openclaw_plugins() == []

    # 2. run_preflight_checks(config_path=...) overrides OPENCLAW_CONFIG cleanly.
    monkeypatch.setenv("EXPECTED_CFG", expected_override_cfg)
    monkeypatch.setenv("EXPECTED_STATE", os.path.dirname(expected_override_cfg))
    with patch.object(preflight, "check_docker", return_value=[]):
        assert preflight.run_preflight_checks(config_path=profile_override) == (
            True,
            [],
        )

    assert os.environ["OPENCLAW_HOME"] == "/stale/home"
    assert os.environ["OPENCLAW_PROFILE"] == "stale-profile"
