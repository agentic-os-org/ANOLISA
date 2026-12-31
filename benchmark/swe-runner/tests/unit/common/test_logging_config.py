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
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.common.logging_config import setup_logging


def test_setup_logging_uses_command_suffix(tmp_path):
    setup_logging(tmp_path, suffix="evaluate")

    logging.getLogger("test").info("hello")

    log_file = tmp_path / "swe-runner.evaluate.log"
    assert log_file.exists()
    assert "hello" in log_file.read_text()


def test_setup_logging_keeps_default_name_without_suffix(tmp_path):
    setup_logging(tmp_path)

    logging.getLogger("test").info("hello")

    assert (tmp_path / "swe-runner.log").exists()


def test_reconfigure_closes_only_the_runners_log(tmp_path: Path) -> None:
    root = logging.Logger("isolated")
    with patch("swe_runner.common.logging_config.logging.getLogger", return_value=root):
        setup_logging(tmp_path)
        previous = root.handlers[0]
        external = logging.FileHandler(tmp_path / "host.log")
        root.addHandler(external)
        try:
            setup_logging(tmp_path, suffix="evaluate")
            root.info("second run")
            assert previous.stream is None
            assert external.stream is not None
            assert "second run" not in (tmp_path / "swe-runner.log").read_text()
            assert "second run" in (tmp_path / "swe-runner.evaluate.log").read_text()
        finally:
            previous.close()
            external.close()
            for handler in root.handlers:
                handler.close()


@pytest.mark.parametrize(
    "close_error",
    [OSError("disk full"), ValueError("stream is closed")],
    ids=["oserror", "valueerror"],
)
def test_reconfigure_keeps_new_handler_and_detaches_external_when_close_fails(
    tmp_path: Path, close_error: Exception
) -> None:
    root = logging.Logger("isolated")
    with patch("swe_runner.common.logging_config.logging.getLogger", return_value=root):
        setup_logging(tmp_path / "first")
        previous = root.handlers[0]
        external = logging.FileHandler(tmp_path / "host.log")
        root.addHandler(external)
        try:
            with patch.object(previous, "flush", side_effect=close_error):
                setup_logging(tmp_path / "second")
            root.info("second run")
            assert len(root.handlers) == 1
            assert root.handlers[0] is not previous
            assert external.stream is not None
            assert "second run" in (tmp_path / "second" / "swe-runner.log").read_text()
        finally:
            external.close()
            for handler in root.handlers:
                handler.close()
            previous.close()


def test_setup_logging_rejects_hard_linked_log_without_modifying_original(tmp_path: Path) -> None:
    original = tmp_path / "older.log"
    original.write_bytes(b"older log\n")
    log = tmp_path / "swe-runner.evaluate.log"
    log.hardlink_to(original)

    with pytest.raises(ValueError, match="hard link"):
        setup_logging(tmp_path, suffix="evaluate")

    assert original.read_bytes() == b"older log\n"
    assert log.read_bytes() == b"older log\n"
