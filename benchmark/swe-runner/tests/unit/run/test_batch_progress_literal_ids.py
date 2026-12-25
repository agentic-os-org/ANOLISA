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

"""Regression tests for literal instance IDs in batch progress output."""

from __future__ import annotations

import io
import logging
from contextlib import redirect_stdout

import pytest
from rich.progress import Task

from swe_runner.common.models import AgentResult, InstanceResult, SWEInstance
from swe_runner.run.execution.batch_progress import RichBatchProgress


def _result(instance_id: str, *, success: bool = True, duration: float = 1.25) -> InstanceResult:
    instance = SWEInstance(
        instance_id=instance_id,
        repo="example/repo",
        version="1.0",
        base_commit="abc123",
        problem_statement="Fix",
        patch="",
        test_patch="",
    )
    return InstanceResult(
        instance=instance,
        prediction=None,
        agent_result=AgentResult(
            raw_output="",
            patch=None,
            success=success,
            duration_seconds=duration,
        ),
        success=success,
    )


def _render(instance_id: str, *, success: bool = True) -> str:
    output = io.StringIO()
    with redirect_stdout(output), RichBatchProgress(total_instances=1) as reporter:
        reporter.record_completion(_result(instance_id, success=success), workers=1)
    return output.getvalue()


def test_progress_renders_emoji_shortcode_instance_id_literally() -> None:
    rendered = _render("case:rocket:1")

    assert "case:rocket:1" in rendered
    assert "\U0001f680" not in rendered


def test_progress_renders_markup_instance_id_literally() -> None:
    rendered = _render("x[/bold]y")

    assert "x[/bold]y" in rendered


def test_progress_preserves_printable_unicode_instance_id() -> None:
    rendered = _render("案例-\U0001f680-1")

    assert "案例-\U0001f680-1" in rendered


def test_progress_handles_empty_instance_id() -> None:
    rendered = _render("")

    assert "[1/1]" in rendered
    assert "\u2713" in rendered


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("\n", "\\x0a"),
        ("\r", "\\x0d"),
        ("\t", "\\x09"),
        ("\x1b", "\\x1b"),
        ("\x7f", "\\x7f"),
        ("\u2028", "\\u2028"),
        ("\U0001d173", "\\U0001d173"),
        ("\U000e0001", "\\U000e0001"),
        ("\\", "\\\\"),
    ],
    ids=[
        "newline",
        "carriage-return",
        "tab",
        "ansi-escape",
        "delete",
        "line-separator",
        "astral-musical",
        "astral-language-tag",
        "backslash",
    ],
)
def test_progress_escapes_control_characters_in_output_and_log(
    raw: str, escaped: str, caplog: pytest.LogCaptureFixture
) -> None:
    instance_id = f"case{raw}next"
    with caplog.at_level(logging.INFO, logger="swe_runner.run.execution.batch_progress"):
        rendered = _render(instance_id)

    assert f"case{escaped}next" in rendered
    assert instance_id not in rendered
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1
    assert f"instance=case{escaped}next" in messages[0]
    assert f"instance={instance_id}" not in messages[0]


def test_progress_failure_status_uses_sanitized_instance_id() -> None:
    rendered = _render("bad\ncase", success=False)

    assert "bad\\x0acase" in rendered
    assert "\u2717" in rendered


def test_progress_renders_multiple_completions_with_sanitized_ids(caplog: pytest.LogCaptureFixture) -> None:
    output = io.StringIO()
    with (
        caplog.at_level(logging.INFO, logger="swe_runner.run.execution.batch_progress"),
        redirect_stdout(output),
        RichBatchProgress(total_instances=2) as reporter,
    ):
        reporter.record_completion(_result("case:rocket:1"), workers=2)
        reporter.record_completion(_result("case\nnext", success=False), workers=2)
    rendered = output.getvalue()

    assert "[2/2] case\\x0anext" in rendered
    assert "\U0001f680" not in rendered
    assert "case\nnext" not in rendered
    messages = [record.getMessage() for record in caplog.records]
    assert "instance=case:rocket:1" in messages[0]
    assert "instance=case\\x0anext" in messages[1]


def test_progress_renders_emoji_shortcode_and_markup_together() -> None:
    rendered = _render(":rocket:[red]x")

    assert ":rocket:[red]x" in rendered
    assert "\U0001f680" not in rendered


def test_sanitize_instance_id_distinguishes_newline_from_literal_escape() -> None:
    from swe_runner.run.execution.batch_progress import sanitize_instance_id

    assert sanitize_instance_id("case\nnext") == "case\\x0anext"
    assert sanitize_instance_id("case\\x0anext") == "case\\\\x0anext"


def test_literal_text_column_honors_markup_false() -> None:
    from swe_runner.run.execution.batch_progress import _LiteralTextColumn

    column = _LiteralTextColumn("[red]x", markup=False)
    rendered = column.render(Task(0, description="", total=1, completed=0, _get_time=lambda: 0.0))

    assert rendered.plain == "[red]x"
    assert rendered.spans == []
