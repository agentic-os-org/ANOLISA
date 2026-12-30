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

"""Batch progress reporting for runner orchestration."""

from __future__ import annotations

import logging
import math
import threading
from types import TracebackType
from typing import Protocol

from rich.markup import escape
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    Task,
    TaskID,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.text import Text

from swe_runner.common.models import InstanceResult

logger = logging.getLogger(__name__)


class _LiteralTextColumn(TextColumn):
    """Render progress text without Rich emoji substitution."""

    def render(self, task: Task) -> Text:
        text = self.text_format.format(task=task)
        if self.markup:
            rendered = Text.from_markup(text, style=self.style, justify=self.justify, emoji=False)
        else:
            rendered = Text(text, style=self.style, justify=self.justify)
        if self.highlighter:
            self.highlighter.highlight(rendered)
        return rendered


def sanitize_instance_id(instance_id: str) -> str:
    """Escape backslashes and non-printable characters so instance IDs stay on one progress and log line."""
    parts: list[str] = []
    for char in instance_id:
        if char == "\\":
            parts.append("\\\\")
        elif char.isprintable():
            parts.append(char)
        elif ord(char) <= 0xFF:
            parts.append(f"\\x{ord(char):02x}")
        elif ord(char) <= 0xFFFF:
            parts.append(f"\\u{ord(char):04x}")
        else:
            parts.append(f"\\U{ord(char):08x}")
    return "".join(parts)


def _validated_total_instances(total_instances: object) -> int:
    if isinstance(total_instances, bool) or not isinstance(total_instances, int):
        raise TypeError(
            f"total_instances must be a non-negative integer, got {type(total_instances).__name__}"
        )
    if total_instances < 0:
        raise ValueError(f"total_instances must be non-negative, got {total_instances}")
    return total_instances


def _safe_duration_seconds(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    duration = float(value)
    if not math.isfinite(duration) or duration < 0:
        return 0.0
    return duration


def _completion_description(
    completed_count: int, total_instances: int, instance_id: str, success: bool, duration: float
) -> str:
    status = "\u2713" if success else "\u2717"
    return f"[{completed_count}/{total_instances}] {escape(instance_id)} {status} ({duration:.1f}s)"


def _require_started_task_id(task_id: TaskID | None) -> TaskID:
    if task_id is None:
        raise RuntimeError("Batch progress reporter has not been started")
    return task_id


class BatchProgressReporter(Protocol):
    """Progress reporter interface used by the batch orchestrator."""

    def __enter__(self) -> BatchProgressReporter:
        """Start progress reporting."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Stop progress reporting."""
        ...

    def record_completion(self, result: InstanceResult, *, workers: int) -> None:
        """Record one completed instance result."""
        ...


class RichBatchProgress:
    """Rich-backed progress reporter for batch runs."""

    def __init__(self, total_instances: int) -> None:
        self._total_instances = _validated_total_instances(total_instances)
        self._progress = Progress(
            SpinnerColumn(),
            _LiteralTextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            TimeElapsedColumn(),
        )
        self._task_id: TaskID | None = None
        self._completed_count = 0
        self._lock = threading.Lock()

    def __enter__(self) -> RichBatchProgress:
        if self._task_id is not None:
            raise RuntimeError("Batch progress reporter has already been started")
        self._progress.__enter__()
        try:
            self._task_id = self._progress.add_task("Processing instances", total=self._total_instances)
        except BaseException:
            self._progress.__exit__(None, None, None)
            raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        try:
            self._progress.__exit__(exc_type, exc_val, exc_tb)
        finally:
            self._task_id = None

    def record_completion(self, result: InstanceResult, *, workers: int) -> None:
        """Update progress state for one completed instance."""
        task_id = _require_started_task_id(self._task_id)

        with self._lock:
            self._completed_count += 1
            duration = _safe_duration_seconds(result.agent_result.duration_seconds)
            instance_id = sanitize_instance_id(result.instance.instance_id)
            description = _completion_description(
                self._completed_count,
                self._total_instances,
                instance_id,
                result.success,
                duration,
            )
            self._progress.update(task_id, description=description)
            self._progress.advance(task_id)
            logger.info(
                "BATCH_PROGRESS index=%s/%s instance=%s workers=%s thread=%s success=%s duration=%.2fs",
                self._completed_count,
                self._total_instances,
                instance_id,
                workers,
                threading.current_thread().name,
                result.success,
                duration,
            )
