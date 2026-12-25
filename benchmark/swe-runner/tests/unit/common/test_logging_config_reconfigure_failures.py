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

"""Regression tests for logging reconfiguration when closing a prior handler fails."""

from __future__ import annotations

import logging
from contextlib import suppress
from pathlib import Path
from unittest.mock import Mock

import pytest

from swe_runner.common.logging_config import _RunFileHandler, setup_logging


@pytest.fixture(autouse=True)
def _isolate_root_logger():
    root = logging.getLogger()
    original_handlers, original_level = list(root.handlers), root.level
    for handler in original_handlers:
        root.removeHandler(handler)
    try:
        yield root
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            with suppress(Exception):
                handler.close()
        for handler in original_handlers:
            root.addHandler(handler)
        root.setLevel(original_level)


def _fail_flush(handler: logging.Handler, exc: BaseException) -> None:
    handler.flush = Mock(side_effect=exc)


def _fail_close(handler: logging.Handler, exc: BaseException, mode: str) -> None:
    if mode == "stream":
        handler.stream = Mock(close=Mock(side_effect=exc))
        return
    original_close = handler.close

    def close() -> None:
        original_close()
        raise exc

    handler.close = close


@pytest.mark.parametrize("flush_on_close", [True, False], ids=["flush-on-close", "no-flush-on-close"])
@pytest.mark.parametrize("exc", [OSError("disk full"), ValueError("closed stream")], ids=["oserror", "valueerror"])
def test_reconfigure_installs_new_handler_when_previous_flush_fails(
    tmp_path: Path, exc: Exception, flush_on_close: bool
) -> None:
    root = logging.getLogger()
    setup_logging(tmp_path / "first", suffix="run")
    previous = root.handlers[0]
    previous.flushOnClose = flush_on_close
    _fail_flush(previous, exc)

    setup_logging(tmp_path / "second", suffix="run", verbose=True)

    assert len(root.handlers) == 1
    current = root.handlers[0]
    assert isinstance(current, _RunFileHandler)
    assert current is not previous
    assert previous.stream is None
    assert root.level == logging.DEBUG
    logging.getLogger("test").info("second-run-message")
    assert "second-run-message" in (tmp_path / "second" / "swe-runner.run.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", ["close", "stream"], ids=["close", "stream-close"])
@pytest.mark.parametrize("exc", [OSError("close failed"), ValueError("closed stream")], ids=["oserror", "valueerror"])
def test_reconfigure_installs_new_handler_when_previous_close_fails(
    tmp_path: Path, exc: Exception, mode: str
) -> None:
    root = logging.getLogger()
    setup_logging(tmp_path / "first", suffix="run")
    previous = root.handlers[0]
    second = _RunFileHandler(str(tmp_path / "extra.log"), mode="w", encoding="utf-8")
    root.addHandler(second)
    _fail_close(previous, exc, mode)

    setup_logging(tmp_path / "second", suffix="run")

    assert len(root.handlers) == 1
    current = root.handlers[0]
    assert isinstance(current, _RunFileHandler)
    assert current is not previous
    assert previous.stream is None
    assert second.stream is None
    assert root.level == logging.INFO
    logging.getLogger("test").info("after-close-failure")
    assert "after-close-failure" in (tmp_path / "second" / "swe-runner.run.log").read_text(encoding="utf-8")


def test_reconfigure_same_file_after_flush_failure(tmp_path: Path) -> None:
    root = logging.getLogger()
    setup_logging(tmp_path, suffix="run")
    previous = root.handlers[0]
    logging.getLogger("test").info("first-entry")
    _fail_flush(previous, OSError("disk full"))

    setup_logging(tmp_path, suffix="run")
    logging.getLogger("test").info("second-entry-longer-than-first")

    lines = (tmp_path / "swe-runner.run.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert lines[0].endswith("[INFO] test: second-entry-longer-than-first")
    assert len(root.handlers) == 1
