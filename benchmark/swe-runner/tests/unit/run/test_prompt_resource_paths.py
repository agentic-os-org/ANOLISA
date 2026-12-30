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

"""Exercise prompt and skill text through the paths used by both agents."""

from __future__ import annotations

import sys
from codecs import BOM_UTF8
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from swe_runner.agents.openclaw.adapter import _resolve_openclaw_agents_text
from swe_runner.agents.openclaw.prompts import build_openclaw_agents_text, build_openclaw_prompt
from swe_runner.common.commands import run_command
from swe_runner.common.models import AgentConfig, Settings, SWEInstance
from swe_runner.run.prompting import prompt_resources as pr
from swe_runner.run.prompting.prompts import build_prompt


class PromptResourceTextTests(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.prompts = root / "case prompts"
        self.skills = root / "shared skills"
        self.prompt = self.prompts / "demo__repo-7"
        self.skill = self.skills / pr.SKILL_NAME / "SKILL.md"
        self.prompts.mkdir()
        self.skill.parent.mkdir(parents=True)

    def test_required_prompt_reports_decode_failure_with_case_and_path(self) -> None:
        self.prompt.write_bytes(b"line one\n\xffline two")
        with self.assertRaisesRegex(RuntimeError, "Failed to load per-case prompt") as raised:
            pr.load_required_custom_prompt(self.prompt.name, prompts_dir=self.prompts)
        message = str(raised.exception)
        self.assertIn(f"per-case prompt for {self.prompt.name}", message)
        self.assertIn(str(self.prompt), message)
        self.assertNotIn("line one", message)
        self.assertIsInstance(raised.exception.__cause__, UnicodeDecodeError)

    def test_required_prompt_preserves_nul_text(self) -> None:
        for data, expected in (
            (b"\x00", "\x00"),
            (b"\x00start", "\x00start"),
            (b"end\x00", "end\x00"),
            (b"line one\n\x00line two", "line one\n\x00line two"),
        ):
            with self.subTest(data=data):
                self.prompt.write_bytes(data)
                self.assertEqual(pr.load_custom_prompt(self.prompt.name, prompts_dir=self.prompts), expected)
                self.assertEqual(pr.load_required_custom_prompt(self.prompt.name, prompts_dir=self.prompts), expected)

    def test_required_skill_preserves_nul_after_a_bom(self) -> None:
        for data, expected in (
            (b"\x00", "\x00"),
            (b"  \x00  ", "\x00"),
            (b"# Skill\n\nRead\x00tests", "# Skill\n\nRead\x00tests"),
            (b"Check\n\x00", "Check\n\x00"),
        ):
            with self.subTest(data=data):
                self.skill.write_bytes(BOM_UTF8 + data)
                self.assertEqual(pr.load_builtin_skill_text(skills_dir=self.skills), expected)
                self.assertEqual(pr.load_optional_builtin_skill_text(skills_dir=self.skills), expected)
                self.assertTrue(pr.builtin_skill_available(skills_dir=self.skills))

    def test_bomless_wide_text_decodes_to_nul_text_for_builders(self) -> None:
        for encoding in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
            with self.subTest(encoding=encoding):
                data = "Read the tests".encode(encoding)
                expected = data.decode("utf-8").strip()
                self.assertIn("\x00", expected)
                self.prompt.write_bytes(data)
                self.skill.write_bytes(data)
                self.assertEqual(pr.load_custom_prompt(self.prompt.name, prompts_dir=self.prompts), expected)
                self.assertTrue(pr.builtin_skill_available(skills_dir=self.skills))
                self.assertEqual(pr.load_optional_builtin_skill_text(skills_dir=self.skills), expected)

    def test_nul_after_a_long_valid_prefix_is_preserved_for_builders(self) -> None:
        for offset in (8191, 8192, 8193):
            with self.subTest(offset=offset):
                data = b"x" * offset + b"\x00last line"
                expected = data.decode("utf-8")
                self.prompt.write_bytes(data)
                self.skill.write_bytes(data)
                self.assertEqual(pr.load_custom_prompt(self.prompt.name, prompts_dir=self.prompts), expected)
                self.assertTrue(pr.builtin_skill_available(skills_dir=self.skills))
                self.assertEqual(pr.load_required_custom_prompt(self.prompt.name, prompts_dir=self.prompts), expected)
                self.assertEqual(pr.load_builtin_skill_text(skills_dir=self.skills), expected)

    def test_escaped_examples_and_normal_markdown_remain_intact(self) -> None:
        for text in (
            r"Check the literal escapes \0, \x00 and \u0000.",
            "# Outline\n\n\tIndented line\n\n- item",
            "Review the café example \u2603 and symbol \u2400.",
            "A mid-text \ufeff character is content.",
        ):
            with self.subTest(text=text):
                data = BOM_UTF8 + f"  {text}\r\n".encode()
                self.prompt.write_bytes(data)
                self.skill.write_bytes(data)
                self.assertEqual(pr.load_custom_prompt(self.prompt.name, prompts_dir=self.prompts), text)
                self.assertEqual(pr.load_required_custom_prompt(self.prompt.name, prompts_dir=self.prompts), text)
                self.assertTrue(pr.builtin_skill_available(skills_dir=self.skills))
                self.assertEqual(pr.load_builtin_skill_text(skills_dir=self.skills), text)
                self.assertEqual(pr.load_optional_builtin_skill_text(skills_dir=self.skills), text)

    def test_decode_errors_still_preserve_the_original_cause(self) -> None:
        for data in (b"\xff", BOM_UTF8 + b"note\xc3", b"text\x00\x80"):
            with self.subTest(data=data):
                self.prompt.write_bytes(data)
                self.skill.write_bytes(data)
                with self.assertRaisesRegex(RuntimeError, "Failed to load per-case prompt") as prompt_error:
                    pr.load_required_custom_prompt(self.prompt.name, prompts_dir=self.prompts)
                with self.assertRaisesRegex(RuntimeError, "Failed to load SWE-bench skill") as skill_error:
                    pr.load_builtin_skill_text(skills_dir=self.skills)
                for error in (prompt_error.exception, skill_error.exception):
                    self.assertIsInstance(error.__cause__, UnicodeDecodeError)

    def test_empty_file_stays_distinct_from_invalid_text(self) -> None:
        for data in (b"", BOM_UTF8, b" \t\r\n", BOM_UTF8 + b" \n"):
            with self.subTest(data=data):
                self.prompt.write_bytes(data)
                self.skill.write_bytes(data)
                with self.assertRaisesRegex(RuntimeError, "Per-case prompt file is empty"):
                    pr.load_required_custom_prompt(self.prompt.name, prompts_dir=self.prompts)
                with self.assertRaisesRegex(RuntimeError, "SWE-bench skill file is empty"):
                    pr.load_builtin_skill_text(skills_dir=self.skills)
                self.assertIsNone(pr.load_custom_prompt(self.prompt.name, prompts_dir=self.prompts))
                self.assertIsNone(pr.load_optional_builtin_skill_text(skills_dir=self.skills))
                self.assertFalse(pr.builtin_skill_available(skills_dir=self.skills))

    def test_missing_resources_are_never_read(self) -> None:
        with patch.object(Path, "read_text", side_effect=AssertionError("read missing file")):
            self.assertIsNone(pr.load_custom_prompt(self.prompt.name, prompts_dir=self.prompts))
            self.assertFalse(pr.builtin_skill_available(skills_dir=self.skills))
            self.assertIsNone(pr.load_optional_builtin_skill_text(skills_dir=self.skills))
            with self.assertRaises(FileNotFoundError) as prompt_error:
                pr.load_required_custom_prompt(self.prompt.name, prompts_dir=self.prompts)
            with self.assertRaises(FileNotFoundError) as skill_error:
                pr.load_builtin_skill_text(skills_dir=self.skills)
        self.assertIn(str(self.prompt), str(prompt_error.exception))
        self.assertIn(str(self.skill), str(skill_error.exception))

    def test_io_error_policy_survives_shared_text_validation(self) -> None:
        self.prompt.touch()
        self.skill.touch()
        for error in (PermissionError("denied"), OSError("read failed")):
            with self.subTest(error=error), patch.object(Path, "read_text", side_effect=error):
                self.assertIsNone(pr.load_custom_prompt(self.prompt.name, prompts_dir=self.prompts))
                self.assertFalse(pr.builtin_skill_available(skills_dir=self.skills))
                self.assertIsNone(pr.load_optional_builtin_skill_text(skills_dir=self.skills))
                with self.assertRaises(RuntimeError) as prompt_error:
                    pr.load_required_custom_prompt(self.prompt.name, prompts_dir=self.prompts)
                with self.assertRaises(RuntimeError) as skill_error:
                    pr.load_builtin_skill_text(skills_dir=self.skills)
                self.assertIs(prompt_error.exception.__cause__, error)
                self.assertIs(skill_error.exception.__cause__, error)

    def test_invalid_path_is_never_downgraded_to_optional_content(self) -> None:
        for invalid_root in (self.prompt, self.skill):
            with self.subTest(root=invalid_root):
                invalid_root.write_bytes(b"bad\x00file")
                with self.assertRaisesRegex(ValueError, "prompts_dir"):
                    pr.load_custom_prompt(self.prompt.name, prompts_dir=invalid_root)
                with self.assertRaisesRegex(ValueError, "skills_dir"):
                    pr.builtin_skill_available(skills_dir=invalid_root)
                with self.assertRaisesRegex(ValueError, "skills_dir"):
                    pr.load_optional_builtin_skill_text(skills_dir=invalid_root)

    def test_in_directory_aliases_follow_edits_to_the_target(self) -> None:
        prompt_target = self.prompts / "shared"
        skill_target = self.skills / "version.md"
        try:
            self.prompt.symlink_to(prompt_target)
            self.skill.symlink_to(skill_target)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        for data, expected in ((b"first", "first"), (b"bad\x00", "bad\x00"), (b"\xff", None), (b"repaired", "repaired")):
            with self.subTest(data=data):
                prompt_target.write_bytes(data)
                skill_target.write_bytes(data)
                self.assertEqual(pr.load_custom_prompt(self.prompt.name, prompts_dir=self.prompts), expected)
                self.assertEqual(pr.load_optional_builtin_skill_text(skills_dir=self.skills), expected)
                self.assertEqual(pr.builtin_skill_available(skills_dir=self.skills), expected is not None)


class AgentGuidanceTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.case = SWEInstance(
            instance_id="demo__repo-7",
            repo="demo/repo",
            version="1",
            base_commit="abc123",
            problem_statement="Restore sorting.",
            patch="",
            test_patch="",
        )
        self.prompt = self.root / self.case.instance_id

    def test_cosh_prompt_can_cross_a_real_process_argument_boundary(self) -> None:
        for data in (b"before\x00after", "Review tests".encode("utf-16-le")):
            with self.subTest(data=data):
                self.prompt.write_bytes(data)
                prompt = build_prompt(
                    self.case,
                    Path("/testbed"),
                    "swe-container",
                    use_per_case_prompt=True,
                    prompts_dir=self.root,
                )
                self.assertNotIn("\x00", prompt)
                self.assertIn("<custom_instructions>", prompt)
                # Exercise the same argument conversion as cosh without invoking Docker.
                result = run_command(
                    [sys.executable, "-I", "-B", "-c", "import sys; print(sys.argv[1].splitlines()[0])", prompt],
                    check=True,
                    timeout=10,
                )
                self.assertEqual(result.stdout.strip(), "<custom_instructions>")

    def test_openclaw_escapes_nul_guidance(self) -> None:
        for data, expected in (
            (b"before\x00after", "before\\x00after"),
            (BOM_UTF8 + b"\x00", "\\x00"),
            (b"check\x00\n", "check\\x00"),
        ):
            with self.subTest(data=data):
                self.prompt.write_bytes(data)
                actual = build_openclaw_prompt(self.case, use_per_case_prompt=True, prompts_dir=self.root)
                self.assertNotIn("\x00", actual)
                self.assertIn(f"<task_guidance>\n\n{expected}\n\n</task_guidance>", actual)
                self.assertIn(self.case.problem_statement, actual)

    def test_openclaw_skill_text_is_escaped(self) -> None:
        skill = self.root / pr.SKILL_NAME / "SKILL.md"
        skill.parent.mkdir()
        settings = Settings(agent=AgentConfig(name="openclaw", use_skill=True, skills_dir=self.root))
        for data, expected in ((b"# Instructions\x00", "# Instructions\\x00"), (b"\x00", "\\x00"), (b"OK\n", "OK")):
            with self.subTest(data=data):
                skill.write_bytes(data)
                mode, rules = _resolve_openclaw_agents_text(settings)
                self.assertEqual(mode, "skill")
                self.assertEqual(rules, build_openclaw_agents_text(skill_text=expected))
                self.assertNotIn("\x00", rules)
        skill.write_bytes(b"\xff")
        mode, rules = _resolve_openclaw_agents_text(settings)
        self.assertEqual(mode, "skill-unavailable")
        self.assertEqual(rules, build_openclaw_agents_text())

    def test_repairing_one_case_leaves_its_neighbor_unchanged(self) -> None:
        other = self.case.model_copy(update={"instance_id": "demo__repo-8"})
        (self.root / other.instance_id).write_bytes(b"Other guidance")
        for data, expected_text in ((b"damaged\x00", "damaged\\x00"), (BOM_UTF8 + b"Fixed", "Fixed")):
            with self.subTest(data=data):
                self.prompt.write_bytes(data)
                first = build_openclaw_prompt(self.case, use_per_case_prompt=True, prompts_dir=self.root)
                second = build_openclaw_prompt(other, use_per_case_prompt=True, prompts_dir=self.root)
                self.assertIn("<task_guidance>", first)
                self.assertIn(expected_text, first)
                self.assertIn("Other guidance", second)
                self.assertNotIn(expected_text, second)
