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

import logging
import logging.handlers
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path

import pytest

from swe_runner.common.logging_config import setup_logging


@pytest.fixture(autouse=True)
def _restore_root_logger() -> Iterator[None]:
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    for handler in original_handlers:
        root.removeHandler(handler)
    try:
        yield
    finally:
        try:
            for handler in list(root.handlers):
                root.removeHandler(handler)
                with suppress(Exception):
                    handler.close()
        finally:
            for handler in original_handlers:
                root.addHandler(handler)
            root.setLevel(original_level)


def test_setup_logging_uses_command_suffix(tmp_path: Path) -> None:
    setup_logging(tmp_path, suffix="evaluate")

    logging.getLogger("test").info("hello")

    log_file = tmp_path / "swe-runner.evaluate.log"
    assert log_file.exists()
    assert "hello" in log_file.read_text(encoding="utf-8")


def test_setup_logging_keeps_default_name_without_suffix(tmp_path: Path) -> None:
    setup_logging(tmp_path)

    logging.getLogger("test").info("hello")

    assert (tmp_path / "swe-runner.log").exists()


def test_setup_logging_flushes_and_closes_previous_file_handler_on_reconfigure(tmp_path: Path) -> None:
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"

    setup_logging(first_dir)
    root = logging.getLogger()
    assert len(root.handlers) == 1
    first_handler = root.handlers[0]
    assert isinstance(first_handler, logging.FileHandler)
    first_stream = first_handler.stream
    assert first_stream is not None
    assert not first_stream.closed
    logging.getLogger("test").info("first-run-message")

    setup_logging(second_dir, verbose=True)

    assert first_stream.closed
    assert first_handler.stream is None
    assert first_handler not in root.handlers
    assert len(root.handlers) == 1
    assert root.level == logging.DEBUG

    first_log = first_dir / "swe-runner.log"
    assert "first-run-message" in first_log.read_text(encoding="utf-8")
    first_log.unlink()
    assert not first_log.exists()

    logging.getLogger("test").debug("second-run-message")
    second_log = second_dir / "swe-runner.log"
    assert "second-run-message" in second_log.read_text(encoding="utf-8")


def test_setup_logging_reconfigure_same_file_closes_prior_handle(tmp_path: Path) -> None:
    setup_logging(tmp_path, suffix="run")
    first_handler = logging.getLogger().handlers[0]
    assert isinstance(first_handler, logging.FileHandler)
    first_stream = first_handler.stream
    assert first_stream is not None
    logging.getLogger("test").info("first-entry")

    setup_logging(tmp_path, suffix="run")

    assert first_stream.closed
    assert first_handler.stream is None
    logging.getLogger("test").info("second-entry")

    content = (tmp_path / "swe-runner.run.log").read_text(encoding="utf-8")
    assert "second-entry" in content
    assert "first-entry" not in content


def test_setup_logging_flushes_before_closing_prior_handlers(tmp_path: Path) -> None:
    events: list[str] = []

    class RecordingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            del record

        def acquire(self) -> None:
            events.append("acquire")
            super().acquire()

        def flush(self) -> None:
            events.append("flush")

        def close(self) -> None:
            events.append("close")
            super().close()

        def release(self) -> None:
            events.append("release")
            super().release()

    root = logging.getLogger()
    spy = RecordingHandler()
    root.addHandler(spy)

    setup_logging(tmp_path)

    assert events == ["acquire", "flush", "close", "release"]
    assert spy not in root.handlers


def test_setup_logging_respects_memory_handler_flush_on_close_false(tmp_path: Path) -> None:
    received: list[logging.LogRecord] = []

    class ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            received.append(record)

    target = ListHandler()
    memory_handler = logging.handlers.MemoryHandler(capacity=10, flushOnClose=False, target=target)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(memory_handler)
    logging.getLogger("test").info("buffered-record")
    assert len(memory_handler.buffer) == 1

    setup_logging(tmp_path)

    assert received == []
    assert memory_handler not in root.handlers
    assert memory_handler.target is None
    assert len(root.handlers) == 1


@pytest.mark.parametrize("flush_error", [OSError("broken pipe"), ValueError("closed stream")])
def test_setup_logging_closes_handlers_when_flush_fails(tmp_path: Path, flush_error: Exception) -> None:
    closed = False

    class FailingFlushHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            del record

        def flush(self) -> None:
            raise flush_error

        def close(self) -> None:
            nonlocal closed
            closed = True
            super().close()

    prior_log = tmp_path / "prior.log"
    prior_file_handler = logging.FileHandler(str(prior_log), mode="w", encoding="utf-8")
    prior_stream = prior_file_handler.stream
    assert prior_stream is not None

    root = logging.getLogger()
    root.addHandler(FailingFlushHandler())
    root.addHandler(prior_file_handler)

    setup_logging(tmp_path / "next")

    assert closed is True
    assert prior_stream.closed
    assert prior_file_handler.stream is None
    assert len(root.handlers) == 1


@pytest.mark.parametrize("close_error", [OSError("close failed"), ValueError("closed stream")])
def test_setup_logging_closes_remaining_handlers_when_close_fails(tmp_path: Path, close_error: Exception) -> None:
    class FailingCloseHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            del record

        def close(self) -> None:
            super().close()
            raise close_error

    prior_log = tmp_path / "prior.log"
    prior_file_handler = logging.FileHandler(str(prior_log), mode="w", encoding="utf-8")
    prior_stream = prior_file_handler.stream
    assert prior_stream is not None

    root = logging.getLogger()
    root.addHandler(FailingCloseHandler())
    root.addHandler(prior_file_handler)

    setup_logging(tmp_path / "next")

    assert prior_stream.closed
    assert prior_file_handler.stream is None
    assert len(root.handlers) == 1
