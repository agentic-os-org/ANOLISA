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

"""The integration script must keep running when stdout cannot encode CJK or emoji."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_integration_test.py"
REPO_ROOT = SCRIPT.parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))


def run_integration(encoding: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Run the script with a forced console encoding, like a cp936 or C locale."""
    existing_path = os.environ.get("PYTHONPATH", "")
    src = str(REPO_ROOT / "src")
    env = {
        **os.environ,
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONIOENCODING": encoding,
        "LC_ALL": "C",
        "PYTHONPATH": os.pathsep.join([src, existing_path]) if existing_path else src,
    }
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        cwd=str(REPO_ROOT),
        env=env,
    )


@pytest.mark.parametrize("encoding", ["gbk", "ascii"])
def test_banner_survives_non_utf8_console(encoding: str) -> None:
    result = run_integration(encoding, "--range", "1-2")

    assert result.returncode == 1
    assert b"Traceback" not in result.stderr
    assert b"UnicodeEncodeError" not in result.stderr
    assert b"===" in result.stdout


def test_empty_range_reaches_its_selection_error_on_gbk_console() -> None:
    result = run_integration("gbk", "--range", "")

    assert result.returncode == 2
    assert b"Traceback" not in result.stderr
    assert b"UnicodeEncodeError" not in result.stderr
    assert b"--range" in result.stderr


def test_help_survives_ascii_console() -> None:
    result = run_integration("ascii", "--help")

    assert result.returncode == 0
    assert b"Traceback" not in result.stderr
    assert b"usage:" in result.stdout


class _Stream:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[dict[str, str]] = []
        self.error = error

    def reconfigure(self, **kwargs: str) -> None:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error


def test_configure_stream_replaces_errors() -> None:
    from ce_runner.console_streams import configure_stream

    stream = _Stream()

    assert configure_stream(stream) is True
    assert stream.calls == [{"errors": "replace"}]


@pytest.mark.parametrize("error", [OSError("closed"), ValueError("detached")])
def test_configure_stream_treats_failures_as_unconfigured(error: Exception) -> None:
    from ce_runner.console_streams import configure_stream

    assert configure_stream(_Stream(error=error)) is False


def test_configure_stream_skips_streams_without_reconfigure() -> None:
    from ce_runner.console_streams import configure_stream

    assert configure_stream(object()) is False
    assert configure_stream(None) is False


def test_configure_output_streams_keeps_configuring_after_a_failure() -> None:
    from ce_runner.console_streams import configure_output_streams

    broken, stderr = _Stream(error=OSError("closed")), _Stream()

    assert configure_output_streams((broken, stderr)) == 1
    assert broken.calls == [{"errors": "replace"}]
    assert stderr.calls == [{"errors": "replace"}]


def test_configure_output_streams_defaults_to_stdout_and_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ce_runner import console_streams

    stdout, stderr = _Stream(), _Stream()
    monkeypatch.setattr(console_streams.sys, "stdout", stdout)
    monkeypatch.setattr(console_streams.sys, "stderr", stderr)

    assert console_streams.configure_output_streams() == 2
    assert stdout.calls == [{"errors": "replace"}]
    assert stderr.calls == [{"errors": "replace"}]


def test_main_configures_output_streams_before_argparse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import run_integration_test as integration

    calls: list[str] = []
    monkeypatch.setattr(integration, "configure_output_streams", lambda: calls.append("configured"))
    monkeypatch.setattr(sys, "argv", ["run_integration_test.py", "--help"])

    with pytest.raises(SystemExit) as error:
        integration.main()

    assert error.value.code == 0
    assert calls == ["configured"]
