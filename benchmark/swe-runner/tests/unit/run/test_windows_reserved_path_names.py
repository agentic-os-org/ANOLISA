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
from pathlib import Path

from pydantic import ValidationError

from swe_runner.agents.openclaw.artifacts import OpenClawArtifacts, resolve_optional_path
from swe_runner.agents.openclaw.identifiers import safe_session_component
from swe_runner.agents.openclaw.profile import validate_profile_instance_id
from swe_runner.common.models import EvaluationConfig
from swe_runner.common.path_validation import is_windows_reserved_name
from swe_runner.run.prompting.prompt_resources import resolve_custom_prompt_path, validate_instance_id


class IsWindowsReservedNameTests(unittest.TestCase):
    def test_reports_device_names_with_or_without_extensions(self) -> None:
        from swe_runner.common.path_validation import is_windows_reserved_name

        for value in (
            "CON",
            "con",
            "PRN",
            "AUX",
            "NUL",
            "nul.txt",
            "COM1",
            "com9.log",
            "LPT1",
            "lpt9.json",
            "CON .txt",
            "NUL .json",
            "COM1 .log",
            "con .",
            "NUL ",
        ):
            with self.subTest(value=value):
                self.assertTrue(is_windows_reserved_name(value))
        for value in ("console", "COM0", "COM10", "LPT0", "case-1", "django__django-1", "a.b", "", ".hidden"):
            with self.subTest(value=value):
                self.assertFalse(is_windows_reserved_name(value))


class RunIdWindowsNameTests(unittest.TestCase):
    def test_rejects_trailing_dot_and_reserved_device_names(self) -> None:
        for run_id in (
            "eval.",
            "eval..",
            "CON",
            "nul",
            "com1",
            "LPT9.json",
            "CON .txt",
            "NUL .json",
            "COM1 .log",
            "eval ",
            "eval. ",
        ):
            with self.subTest(run_id=run_id), self.assertRaisesRegex(ValidationError, "single path component"):
                EvaluationConfig(run_id=run_id)

    def test_keeps_regular_run_ids(self) -> None:
        for run_id in ("eval", "eval-1", "run_2026", "v1.2"):
            with self.subTest(run_id=run_id):
                self.assertEqual(EvaluationConfig(run_id=run_id).run_id, run_id)


class ProfileIdWindowsNameTests(unittest.TestCase):
    def test_rejects_device_names_and_trailing_spaces(self) -> None:
        for profile_id in (
            "CON",
            "CON .txt",
            "NUL .json",
            "COM1 .log",
            "team/aux",
            "team/aux/case",
            "case-1 ",
            "team/case-1 /sub",
        ):
            with self.subTest(profile_id=profile_id), self.assertRaisesRegex(ValueError, "Invalid OpenClaw instance_id"):
                validate_profile_instance_id(profile_id)

    def test_keeps_trailing_dot_and_empty_segment_compatibility(self) -> None:
        for profile_id in ("case-1.", "team//case-1", "team/case-1.", "project bug", "org/repo__1"):
            with self.subTest(profile_id=profile_id):
                validate_profile_instance_id(profile_id)


class SessionComponentWindowsNameTests(unittest.TestCase):
    def test_reserved_inputs_never_collapse_or_name_devices(self) -> None:
        values = ("CON", "con", "CON.txt", "CON.", "NUL", "COM1.log", "LPT1")
        components = [safe_session_component(value) for value in values]
        self.assertEqual(len(set(components)), len(values))
        for value, component in zip(values, components):
            with self.subTest(value=value):
                self.assertFalse(is_windows_reserved_name(component))
                self.assertLessEqual(len(component.encode("utf-8")), 200)
                self.assertEqual(component, safe_session_component(value))

    def test_regular_components_stay_readable(self) -> None:
        self.assertEqual(safe_session_component("django/django#13448"), "django-django-13448")
        self.assertEqual(safe_session_component("CONtrol"), "CONtrol")


class ArtifactWindowsNameTests(unittest.TestCase):
    def setUp(self) -> None:
        self.artifacts = OpenClawArtifacts.from_metadata(
            {
                "openclaw_profile_dir": "profile",
                "openclaw_workspace_root": "workspace",
            }
        )

    def test_rejects_device_names_trailing_dots_and_controls(self) -> None:
        for session_id in ("CON", "CON.txt", "NUL .json", "COM1 .log", "sess.", "bad\x85session", "bad\x7fsession"):
            with self.subTest(session_id=session_id):
                self.assertIsNone(self.artifacts.session_file("case-1", session_id))
                self.assertIsNone(self.artifacts.trajectory_file("case-1", session_id))
        for part in ("CON", "CON .txt", "NUL .json", "sess.", "bad\x85part", "bad\x7fpart"):
            with self.subTest(part=part):
                self.assertIsNone(self.artifacts.workspace_path(".runner", part))
        for path in ("profile\x85", "bad\x85path", "bad\x7fpath", "bad\x00path"):
            with self.subTest(path=path):
                self.assertIsNone(resolve_optional_path(path))

    def test_keeps_valid_spaced_and_dotted_segments(self) -> None:
        self.assertEqual(
            self.artifacts.session_file("case-1", "sess.v1"),
            Path("profile/agents/case-1/sessions/sess.v1.jsonl"),
        )
        self.assertEqual(
            self.artifacts.workspace_path(".runner", "my dir", "file.v1"),
            Path("workspace/.runner/my dir/file.v1"),
        )
        self.assertEqual(resolve_optional_path("  profile  "), Path("profile"))


class InstanceIdWindowsNameTests(unittest.TestCase):
    def test_rejects_trailing_dot_and_reserved_segments(self) -> None:
        for instance_id in (
            "case-1.",
            "team/case-1.",
            "CON",
            "team/NUL",
            "nul.txt",
            "team/aux/case",
            "team/CON .txt",
            "team/NUL .json",
            "team/COM1 .log",
            "team/dir /case",
            "team/case ",
        ):
            with self.subTest(instance_id=instance_id), self.assertRaisesRegex(ValueError, "Invalid instance_id"):
                validate_instance_id(instance_id)

    def test_custom_prompt_path_rejects_reserved_instance_id(self) -> None:
        with self.assertRaisesRegex(ValueError, "Invalid instance_id"):
            resolve_custom_prompt_path("case-1.", "prompts")

    def test_keeps_regular_instance_ids(self) -> None:
        for instance_id in ("django__django-1", "team/case-1", "foo.bar-1_2", "a.b"):
            with self.subTest(instance_id=instance_id):
                self.assertEqual(validate_instance_id(instance_id), instance_id)


if __name__ == "__main__":
    unittest.main()
