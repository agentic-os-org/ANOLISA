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

"""Absolute home validation for tilde expansion in swe-runner."""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

from swe_runner.common.dataset_registry import _has_available_home, expand_home_path
from swe_runner.common.models import DatasetConfig, OutputConfig
from swe_runner.common.path_validation import resolve_io_path

_HOME_KEYS = {"HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE"}


def _env(**values: str) -> dict[str, str]:
    base = {key: value for key, value in os.environ.items() if key not in _HOME_KEYS}
    base.update(values)
    return base


class WindowsHomeAvailabilityTests(unittest.TestCase):
    def test_relative_userprofile_is_unavailable(self) -> None:
        with patch.dict(os.environ, _env(USERPROFILE="relative-home"), clear=True), patch.object(os, "name", "nt"):
            self.assertFalse(_has_available_home("~/out"))

    def test_drive_relative_userprofile_is_unavailable(self) -> None:
        with patch.dict(os.environ, _env(USERPROFILE="C:relative-home"), clear=True), patch.object(os, "name", "nt"):
            self.assertFalse(_has_available_home("~/out"))

    def test_relative_homedrive_homepath_is_unavailable(self) -> None:
        with patch.dict(os.environ, _env(HOMEDRIVE="C:", HOMEPATH="Users\\alice"), clear=True), patch.object(os, "name", "nt"):
            self.assertFalse(_has_available_home("~/out"))

    def test_incomplete_unc_userprofile_is_unavailable(self) -> None:
        with patch.dict(os.environ, _env(USERPROFILE="\\\\server"), clear=True), patch.object(os, "name", "nt"):
            self.assertFalse(_has_available_home("~/out"))

    def test_absolute_userprofile_remains_available(self) -> None:
        with patch.dict(os.environ, _env(USERPROFILE="C:\\Users\\alice"), clear=True), patch.object(os, "name", "nt"):
            self.assertTrue(_has_available_home("~/out"))

    def test_absolute_homedrive_homepath_remains_available(self) -> None:
        with patch.dict(os.environ, _env(HOMEDRIVE="C:", HOMEPATH="\\Users\\alice"), clear=True), patch.object(os, "name", "nt"):
            self.assertTrue(_has_available_home("~/out"))


@unittest.skipIf(sys.platform == "win32", "POSIX home resolution requires a POSIX passwd lookup")
class PosixHomeAvailabilityTests(unittest.TestCase):
    def test_relative_home_is_unavailable(self) -> None:
        with patch.dict(os.environ, _env(HOME="relative-home"), clear=True):
            self.assertFalse(_has_available_home("~/out"))
            with self.assertRaisesRegex(ValueError, "home directory is unavailable"):
                expand_home_path("~/out")

    def test_absolute_home_remains_available(self) -> None:
        with patch.dict(os.environ, _env(HOME="/home/alice"), clear=True):
            self.assertTrue(_has_available_home("~/out"))


@unittest.skipUnless(sys.platform == "win32", "Windows home environment resolution")
class WindowsHomeExpansionTests(unittest.TestCase):
    def test_relative_userprofile_rejects_tilde_settings_and_paths(self) -> None:
        with patch.dict(os.environ, _env(USERPROFILE="relative-home"), clear=True):
            with self.assertRaisesRegex(ValueError, "home directory is unavailable"):
                expand_home_path("~/outputs")
            with self.assertRaisesRegex(ValueError, "home directory is unavailable"):
                resolve_io_path("~/outputs", label="output_dir")
            with self.assertRaisesRegex(ValueError, "home directory is unavailable"):
                OutputConfig(output_dir="~/outputs")
            with self.assertRaisesRegex(ValueError, "home directory is unavailable"):
                DatasetConfig(subset="~/cases.jsonl")

    def test_relative_userprofile_rejects_cli_tilde_paths(self) -> None:
        try:
            from swe_runner.cli_commands import CommandUsageError, _resolve_cli_path
        except ImportError as exc:
            self.skipTest(f"CLI dependencies are not installed: {exc}")
        with patch.dict(os.environ, _env(USERPROFILE="relative-home"), clear=True):
            with self.assertRaisesRegex(CommandUsageError, "cannot expand home directory"):
                _resolve_cli_path("~/out.json", option="--output")


if __name__ == "__main__":
    unittest.main()
