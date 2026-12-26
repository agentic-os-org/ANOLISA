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

"""Each claw-eval invocation owns an independent trace directory."""

import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from ce_runner import _common, batch_runner, run_task

from .helpers import find_latest_trace
from .test_task_scores import _dir_timestamp


def test_same_minute_runs_preserve_independent_artifacts(tmp_path: Path) -> None:
    with patch.object(_common, "_REPO_DIR", tmp_path), patch("datetime.datetime") as clock:
        clock.now.return_value = datetime(2026, 10, 4, 12, 30)
        first = Path(_common.make_trace_dir())
        artifact = first / "batch_results.json"
        artifact.write_text('{"first": true}', encoding="utf-8")
        second = Path(_common.make_trace_dir())

    assert first != second
    assert artifact.read_text(encoding="utf-8") == '{"first": true}'
    assert not (second / "batch_results.json").exists()
    for directory in (first, second):
        assert directory.parent == tmp_path / "claw-eval" / "traces"
        assert directory.name.startswith("openclaw_26-10-04-12-30-")
        assert directory.is_dir()


def test_concurrent_runs_allocate_distinct_directories(tmp_path: Path) -> None:
    with patch.object(_common, "_REPO_DIR", tmp_path), patch("datetime.datetime") as clock:
        clock.now.return_value = datetime(2026, 10, 4, 12, 30)
        with ThreadPoolExecutor(max_workers=8) as executor:
            directories = list(executor.map(_common.make_trace_dir, ["custom"] * 24))

    assert len(set(directories)) == 24
    assert all(Path(directory).is_dir() for directory in directories)
    assert all(Path(directory).name.startswith("custom_26-10-04-12-30-") for directory in directories)


def test_trace_discovery_keeps_openclaw_prefix(tmp_path: Path) -> None:
    with patch.object(_common, "_REPO_DIR", tmp_path):
        directory = Path(_common.make_trace_dir())
    trace = directory / "T001_12345678.jsonl"
    trace.write_text("{}\n", encoding="utf-8")

    assert find_latest_trace(directory.parent, "T001", "openclaw") == (trace, directory.name)
    assert find_latest_trace(directory.parent, "T001", "") == (None, "")


@pytest.mark.parametrize(
    "name",
    ["openclaw_26-10-04-12-30", "openclaw_26-10-04-12-30-ab12_cd3", "custom_26-10-04-12-30-abcdef01"],
)
def test_report_timestamp_supports_unique_suffix(name: str) -> None:
    assert _dir_timestamp(name) == "26-10-04-12-30"


@pytest.mark.parametrize(
    ("raw_prefix", "expected"),
    [
        ("openclaw", "openclaw"),
        ("  custom  ", "custom"),
        ("qwen3.6-plus", "qwen3.6-plus"),
        ("run_v2.1-alpha", "run_v2.1-alpha"),
    ],
)
def test_make_trace_dir_accepts_and_trims_valid_prefixes(
    tmp_path: Path, raw_prefix: str, expected: str
) -> None:
    with patch.object(_common, "_REPO_DIR", tmp_path), patch("datetime.datetime") as clock:
        clock.now.return_value = datetime(2026, 10, 4, 12, 30)
        created = Path(_common.make_trace_dir(raw_prefix))

    trace_root = (tmp_path / "claw-eval" / "traces").resolve()
    assert created.is_dir()
    assert created.resolve().parent == trace_root
    assert created.name.startswith(f"{expected}_26-10-04-12-30-")


@pytest.mark.parametrize(
    "bad_prefix",
    [
        "",
        "   ",
        "\t\n",
        ".",
        "..",
        ".hidden",
        "../escaped",
        "../../outside",
        "..\\escaped",
        "nested/run",
        "nested\\run",
        "/tmp/escaped",
        "\\escaped",
        "C:escaped",
        "C:\\temp\\escaped",
        "bad\x00prefix",
        "bad\nprefix",
        None,
        123,
    ],
)
def test_make_trace_dir_rejects_invalid_prefix_without_creating_dirs(
    tmp_path: Path, bad_prefix: object
) -> None:
    with patch.object(_common, "_REPO_DIR", tmp_path):
        with pytest.raises(ValueError):
            _common.make_trace_dir(bad_prefix)  # type: ignore[arg-type]

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "argv",
    [
        ["ce-runner", "run", "T001", "--trace-prefix", "../escaped"],
        ["ce-runner", "T001", "--trace-prefix", "nested/run"],
        ["ce-runner", "batch", "--trace-prefix", "   "],
        ["ce-runner", "batch", "--dry-run", "--trace-prefix", ".."],
        ["ce-runner", "batch", "--trace-prefix", "C:escaped"],
    ],
)
def test_cli_rejects_invalid_trace_prefix_before_dispatch(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with (
        patch.object(sys, "argv", argv),
        patch.object(run_task, "run_single") as run_single_mock,
        patch.object(run_task.batch_runner, "run_batch") as run_batch_mock,
    ):
        with pytest.raises(SystemExit) as error:
            run_task.main()

    assert error.value.code == 2
    assert "--trace-prefix" in capsys.readouterr().err
    run_single_mock.assert_not_called()
    run_batch_mock.assert_not_called()


def test_cli_trims_valid_trace_prefix_for_run_and_batch() -> None:
    with (
        patch.object(sys, "argv", ["ce-runner", "run", "T001", "--trace-prefix", "  qwen3.6-plus  "]),
        patch.object(run_task, "run_single") as run_single_mock,
    ):
        run_task.main()
    assert run_single_mock.call_args[0][0].trace_prefix == "qwen3.6-plus"

    with (
        patch.object(sys, "argv", ["ce-runner", "batch", "--trace-prefix", "  exp-1  "]),
        patch.object(run_task.batch_runner, "run_batch") as run_batch_mock,
    ):
        run_task.main()
    assert run_batch_mock.call_args[0][0].trace_prefix == "exp-1"


def test_run_single_rejects_invalid_trace_prefix_before_setup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = SimpleNamespace(task=str(tmp_path), timeout=60, config=None, trace_prefix="../escaped")
    with (
        patch.object(run_task, "require_valid_config", side_effect=AssertionError("must fail fast")),
        patch.object(run_task, "check_gateway", side_effect=AssertionError("must fail fast")),
        patch.object(run_task, "make_trace_dir", side_effect=AssertionError("must fail fast")),
    ):
        with pytest.raises(SystemExit) as error:
            run_task.run_single(args)

    assert error.value.code == 1
    assert "path separators" in capsys.readouterr().out


def test_run_batch_rejects_invalid_trace_prefix_before_setup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = SimpleNamespace(
        tasks_dir=str(tmp_path),
        tag=None,
        parallel=2,
        config=None,
        timeout=60,
        trials=1,
        trace_prefix="../escaped",
    )
    with (
        patch.object(batch_runner, "require_valid_config", side_effect=AssertionError("must fail fast")),
        patch.object(batch_runner, "check_gateway", side_effect=AssertionError("must fail fast")),
        patch.object(batch_runner, "make_trace_dir", side_effect=AssertionError("must fail fast")),
    ):
        with pytest.raises(SystemExit) as error:
            batch_runner.run_batch(
                args, lambda _: {}, lambda _: {}, lambda _: {}, lambda *a, **kw: []
            )

    assert error.value.code == 1
    assert "path separators" in capsys.readouterr().out
