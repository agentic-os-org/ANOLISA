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

"""Windows device names and trailing dots in run IDs and instance IDs."""

from __future__ import annotations

import unittest

from pydantic import ValidationError

from swe_runner.common.models import EvaluationConfig
from swe_runner.run.prompting.prompt_resources import resolve_custom_prompt_path, validate_instance_id


class IsWindowsReservedNameTests(unittest.TestCase):
    def test_reports_device_names_with_or_without_extensions(self) -> None:
        from swe_runner.common.path_validation import is_windows_reserved_name

        for value in (
            "CON", "con", "PRN", "AUX", "NUL", "nul.txt", "COM1", "com9.log", "LPT1", "lpt9.json",
            "CON ", "NUL .json", "COM1 .log", "LPT9 .", "aux ..txt",
        ):
            with self.subTest(value=value):
                self.assertTrue(is_windows_reserved_name(value))
        for value in ("console", "COM0", "COM10", "LPT0", "case-1", "django__django-1", "a.b", "", ".hidden", "case-1 .txt"):
            with self.subTest(value=value):
                self.assertFalse(is_windows_reserved_name(value))


class RunIdWindowsNameTests(unittest.TestCase):
    def test_rejects_trailing_dot_and_reserved_device_names(self) -> None:
        for run_id in ("eval.", "eval..", "CON", "nul", "com1", "LPT9.json", "CON .txt", "NUL .json", "com1 .log"):
            with self.subTest(run_id=run_id), self.assertRaisesRegex(ValidationError, "single path component"):
                EvaluationConfig(run_id=run_id)

    def test_keeps_regular_run_ids(self) -> None:
        for run_id in ("eval", "eval-1", "run_2026", "v1.2"):
            with self.subTest(run_id=run_id):
                self.assertEqual(EvaluationConfig(run_id=run_id).run_id, run_id)


class InstanceIdWindowsNameTests(unittest.TestCase):
    def test_rejects_trailing_dot_and_reserved_segments(self) -> None:
        for instance_id in (
            "case-1.", "team/case-1.", "CON", "team/NUL", "nul.txt", "team/aux/case",
            "team/case /x", "team/case. /x", "team/CON .txt", "team/NUL .json", "team/COM1 .log", "team/nul ",
        ):
            with self.subTest(instance_id=instance_id), self.assertRaisesRegex(ValueError, "Invalid instance_id"):
                validate_instance_id(instance_id)

    def test_custom_prompt_path_rejects_reserved_instance_id(self) -> None:
        with self.assertRaisesRegex(ValueError, "Invalid instance_id"):
            resolve_custom_prompt_path("case-1.", "prompts")

    def test_custom_prompt_path_rejects_reserved_trailing_space_id(self) -> None:
        for instance_id in ("CON .txt", "team/case ", "case-1."):
            with self.subTest(instance_id=instance_id), self.assertRaisesRegex(ValueError, "Invalid instance_id"):
                resolve_custom_prompt_path(instance_id, "prompts")

    def test_keeps_regular_instance_ids(self) -> None:
        for instance_id in (
            "django__django-1", "team/case-1", "foo.bar-1_2", "a.b",
            "my case/foo .bar-1", "team/project/case-1",
            "org:repo__1",
        ):
            with self.subTest(instance_id=instance_id):
                self.assertEqual(validate_instance_id(instance_id), instance_id)


if __name__ == "__main__":
    unittest.main()
