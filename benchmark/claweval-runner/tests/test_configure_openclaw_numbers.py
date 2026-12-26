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

"""Regression tests for keeping JSON numbers intact in the OpenClaw config."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import _common  # noqa: E402

SCRIPT = REPO_ROOT / "scripts" / "configure_openclaw.py"
SECRET = "sk-fixture-secret"

UNSAFE_NUMBERS = [
    "1e400",
    "-1e400",
    "1e-400",
    "0.1234567890123456789",
    "9007199254740993.0",
    "1e99999999999999999999",
    "NaN",
    "Infinity",
    "-Infinity",
]
SAFE_NUMBERS = [
    "0.1",
    "1.10",
    "-0.0",
    "0e5",
    "1e2",
    "1E-7",
    "0.00000015",
    "0.30000000000000004",
    "5e-324",
    "1.7976931348623157e308",
    "9007199254740993",
    "123456789012345678901234567890",
]


def _config(number: str) -> bytes:
    return (
        '{"channels": {"token": "%s", "ratio": %s}, "gateway": {"port": 19000}}\n'
        % (SECRET, number)
    ).encode()


def _run(config_path: Path) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "CE_RESERVE_TOKENS"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--config", str(config_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
    )


def _reject_constant(token: str) -> None:
    raise AssertionError(f"non-standard JSON constant: {token}")


def _ratio(content: bytes) -> Decimal:
    parsed = json.loads(
        content, parse_float=Decimal, parse_int=Decimal, parse_constant=_reject_constant
    )
    return parsed["channels"]["ratio"]


@pytest.fixture
def module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("configure_openclaw_numbers", SCRIPT)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


@pytest.mark.parametrize("number", UNSAFE_NUMBERS)
def test_unsafe_number_leaves_the_config_untouched(tmp_path: Path, number: str) -> None:
    config_path = tmp_path / "openclaw.json"
    original = _config(number)
    config_path.write_bytes(original)
    config_path.chmod(0o640)

    result = _run(config_path)

    assert result.returncode == 1
    assert "failed to load" in result.stderr
    assert "Traceback" not in result.stderr
    assert "Updated" not in result.stdout
    output = result.stdout + result.stderr
    assert SECRET not in output
    if number not in ("NaN", "Infinity"):  # The message names these two constants.
        assert number not in output
    assert config_path.read_bytes() == original
    assert [p.name for p in tmp_path.iterdir()] == ["openclaw.json"]
    if os.name == "posix":
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o640


def test_unsafe_number_behind_a_symlink_keeps_link_and_target(tmp_path: Path) -> None:
    target, link = tmp_path / "actual.json", tmp_path / "openclaw.json"
    original = _config("1e400")
    target.write_bytes(original)
    try:
        link.symlink_to(target.name)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")

    assert _run(link).returncode == 1
    assert link.is_symlink()
    assert target.read_bytes() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["actual.json", "openclaw.json"]


def test_oversized_integer_is_reported_without_a_traceback(tmp_path: Path) -> None:
    if not getattr(sys, "get_int_max_str_digits", lambda: 0)():
        pytest.skip("this interpreter does not limit integer parsing")
    config_path = tmp_path / "openclaw.json"
    original = _config("7" * (sys.get_int_max_str_digits() + 1))
    config_path.write_bytes(original)

    result = _run(config_path)

    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert "7777" not in result.stdout + result.stderr
    assert config_path.read_bytes() == original


@pytest.mark.parametrize("number", SAFE_NUMBERS)
def test_ordinary_number_keeps_its_value_and_reruns_are_stable(
    tmp_path: Path, number: str
) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_bytes(_config(number))

    first = _run(config_path)
    assert first.returncode == 0, first.stderr
    published = config_path.read_bytes()
    assert _ratio(published) == Decimal(number)
    assert json.loads(published)["channels"]["token"] == SECRET
    assert json.loads(published)["agents"]["defaults"]["params"]["temperature"] == 0

    second = _run(config_path)
    assert second.returncode == 0, second.stderr
    assert config_path.read_bytes() == published


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_writer_refuses_non_finite_values(
    module: ModuleType, tmp_path: Path, value: float
) -> None:
    config_path = tmp_path / "openclaw.json"
    original = _config("0.5")
    config_path.write_bytes(original)

    with pytest.raises(ValueError):
        module.write_config_atomically({"first": "written", "ratio": value}, config_path)

    assert config_path.read_bytes() == original
    assert [p.name for p in tmp_path.iterdir()] == ["openclaw.json"]


def test_unencodable_text_is_reported_without_a_traceback(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    original = b'{"note": "%s \\ud800"}' % SECRET.encode()
    config_path.write_bytes(original)

    result = _run(config_path)

    assert result.returncode == 1
    assert "failed to write" in result.stderr
    assert "Traceback" not in result.stderr
    assert SECRET not in result.stdout + result.stderr
    assert config_path.read_bytes() == original
    assert [p.name for p in tmp_path.iterdir()] == ["openclaw.json"]


@pytest.mark.parametrize(("number", "warned"), [("1e400", True), ("0.5", False)])
def test_runner_logs_when_defaults_are_not_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, number: str, warned: bool
) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_bytes(_config(number))
    monkeypatch.setenv("OPENCLAW_CONFIG", str(config_path))
    monkeypatch.delenv("CE_RESERVE_TOKENS", raising=False)
    messages: list[str] = []
    monkeypatch.setattr(_common, "log", messages.append)

    _common.init_config_defaults()

    assert len(messages) == warned
    if warned:
        assert "defaults were not applied" in messages[0]
        assert "without changing its value" in messages[0]
        assert SECRET not in messages[0]


DEEP_JSON = ('{"nested":' + "[" * 10000 + "]" * 10000 + "}").encode("utf-8")


def _fail_load(*args: object, **kwargs: object) -> None:
    raise RecursionError("maximum recursion depth exceeded")


def test_deep_json_default_path_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    module: ModuleType,
) -> None:
    home = tmp_path / "home"
    config_path = home / ".openclaw" / "openclaw.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_bytes(DEEP_JSON)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    monkeypatch.setattr(module, "OPENCLAW_CONFIG", module._DEFAULT_OPENCLAW_CONFIG)
    monkeypatch.setattr(module.json, "load", _fail_load)

    with pytest.raises(SystemExit) as stopped:
        module.main([])

    assert stopped.value.code == 1
    captured = capsys.readouterr()
    assert "failed to load" in captured.err
    assert "nested too deeply to rewrite" in captured.err
    assert "Traceback" not in captured.err
    assert config_path.read_bytes() == DEEP_JSON


def test_deep_json_monkeypatched_global_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    module: ModuleType,
) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_bytes(DEEP_JSON)
    monkeypatch.setattr(module, "OPENCLAW_CONFIG", str(config_path))
    monkeypatch.setattr(module.json, "load", _fail_load)

    with pytest.raises(SystemExit) as stopped:
        module.main([])

    assert stopped.value.code == 1
    captured = capsys.readouterr()
    assert "failed to load" in captured.err
    assert "nested too deeply to rewrite" in captured.err
    assert config_path.read_bytes() == DEEP_JSON
