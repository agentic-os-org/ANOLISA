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

"""Regression tests for embedded NULs in the positional cosh prompt."""

from __future__ import annotations

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from swe_runner.agents.cosh.adapter import CoshAdapter
from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.common.commands import CommandResult, run_command
from swe_runner.common.models import AgentConfig, Settings, SWEInstance
from swe_runner.run.io.input_manifest import build_input_manifest, dataset_row_digest
from swe_runner.run.io.manifest_records import text_record
from swe_runner.run.prompting.prompt_resources import load_custom_prompt
from swe_runner.run.prompting.prompts import build_prompt

_PROMPTS = "swe_runner.run.prompting.prompts"
_ADAPTER = "swe_runner.agents.cosh.adapter"


def _case(**fields: str) -> SWEInstance:
    return SWEInstance.from_dataset_row(
        {
            "instance_id": "example__reader-7",
            "repo": "example/reader",
            "version": "1",
            "base_commit": "abc123",
            "problem_statement": "Split the record",
            "patch": "",
            "test_patch": "",
            **fields,
        }
    )


class TestPromptIdentifiers(TestCase):
    def test_invalid_identity_names_the_field_without_echoing_it(self) -> None:
        for field in ("repo", "base_commit"):
            for value in ("\x00hidden", "hidden\x00tail", "hidden\x00"):
                with self.subTest(field=field, value=value):
                    instance = _case(**{field: value})
                    with self.assertRaisesRegex(ValueError, rf"{field}.*NUL") as raised:
                        build_prompt(instance, Path("/work"), "reader")

                    self.assertNotIn("hidden", str(raised.exception))
                    self.assertNotIn("\x00", str(raised.exception))

    def test_invalid_identity_precedes_optional_resource_io(self) -> None:
        for field in ("repo", "base_commit"):
            for use_skill in (True, False):
                with (
                    self.subTest(field=field, use_skill=use_skill),
                    patch(f"{_PROMPTS}.builtin_skill_available") as skill,
                    patch(f"{_PROMPTS}.load_custom_prompt") as guidance,
                ):
                    with self.assertRaisesRegex(ValueError, field):
                        build_prompt(
                            _case(**{field: "a\x00b"}),
                            Path("/work"),
                            "reader",
                            use_skill=use_skill,
                            use_per_case_prompt=not use_skill,
                        )
                    skill.assert_not_called()
                    guidance.assert_not_called()

    def test_nul_in_a_path_or_name_cannot_be_rendered_as_prose(self) -> None:
        for label, case_id, directory, container in (
            ("instance_id", "bad\x00id", "/work", "reader"),
            ("work_dir", "case", "/work\x00dir", "reader"),
            ("container_name", "case", "/work", "read\x00er"),
        ):
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, label):
                build_prompt(_case(instance_id=case_id), Path(directory), container)

    def test_printable_identity_values_survive_a_binary_example(self) -> None:
        for repo, revision in (
            ("example/x00", "0000000"),
            ("team/reader", "refs/heads/fix-0"),
            ("例/读取", "abc123"),
        ):
            with self.subTest(repo=repo):
                instance = _case(repo=repo, base_commit=revision, problem_statement="foo\x00bar")
                prompt = build_prompt(instance, Path("/work"), "reader")
                header = f"Repository: {repo}\nIssue ID: {instance.instance_id}\nBase Commit: {revision}\n"
                self.assertIn(header, prompt)
                self.assertIn(r"foo\x00bar", prompt)


class TestCustomPromptFiles(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.instance = _case()
        self.path = self.root / self.instance.instance_id

    def _build(self) -> str:
        return build_prompt(
            self.instance,
            Path("/work"),
            "reader",
            use_per_case_prompt=True,
            prompts_dir=self.root,
        )

    def test_rendering_follows_bom_removal_and_universal_newlines(self) -> None:
        for raw, expected in (
            (b"\xef\xbb\xbf  left\x00right\r\nnext  ", "left\\x00right\nnext"),
            (b"\r\n\x00\r\n", r"\x00"),
            ("先\r后\x00".encode(), "先\n后\\x00"),
        ):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                prompt = self._build()
                self.assertTrue(prompt.startswith(f"<custom_instructions>\n\n{expected}\n\n</custom_instructions>"))
                self.assertNotIn("\x00", prompt)
                self.assertEqual(self.path.read_bytes(), raw)

    def test_loader_still_returns_unescaped_text_to_other_consumers(self) -> None:
        for value in ("before\x00after", "\x00\x00", r"\x00" + "\x00"):
            with self.subTest(value=value):
                self.path.write_bytes(value.encode())
                prompt = self._build()
                loaded = load_custom_prompt(self.instance.instance_id, prompts_dir=self.root)
                self.assertEqual(loaded, value)
                self.assertNotIn("\x00", prompt)
                self.assertEqual(self._build(), prompt)

    def test_unavailable_guidance_keeps_the_rendered_problem(self) -> None:
        self.instance = _case(problem_statement="first\x00last")
        for content in (None, b"", b"\xef\xbb\xbf \n", b"\xff\x00"):
            with self.subTest(content=content):
                if content is None:
                    self.path.unlink(missing_ok=True)
                else:
                    self.path.write_bytes(content)
                prompt = self._build()
                self.assertTrue(prompt.startswith("<pr_description>"))
                self.assertNotIn("<custom_instructions>", prompt)
                self.assertIn(r"first\x00last", prompt)

    def test_warnings_identify_only_affected_fields(self) -> None:
        for problem, custom, fields in (
            ("detail\x00\x00", "hint", ["problem_statement"]),
            ("detail", "hint\x00", ["custom_prompt"]),
            ("detail\x00", "\x00hint", ["problem_statement", "custom_prompt"]),
        ):
            with self.subTest(fields=fields):
                self.instance = _case(problem_statement=problem)
                self.path.write_bytes(custom.encode())
                with self.assertLogs(_PROMPTS, level="WARNING") as logs:
                    self._build()

                self.assertCountEqual(
                    [record.getMessage() for record in logs.records],
                    [f"PROMPT_NUL_ESCAPED field={field}" for field in fields],
                )


class TestCoshPromptArgument(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.docker = self.enterContext(patch(f"{_ADAPTER}.DockerManager")).return_value
        self.docker.container_name = "reader"
        self.docker.start.return_value = self.root
        self.enterContext(patch(f"{_ADAPTER}.get_git_revision", return_value="abc123"))
        self.adapter = CoshAdapter()

    def _prepare(self, problem: str, guidance: str | None) -> PreparedAgentRun:
        instance = _case(problem_statement=problem)
        if guidance is not None:
            (self.root / instance.instance_id).write_bytes(guidance.encode())
        config = AgentConfig(name="cosh", per_case_prompt=guidance is not None, prompts_dir=self.root)
        prepared = self.adapter.prepare(instance, Settings(agent=config))
        self.addCleanup(prepared.cleanup)
        return prepared

    def test_prompt_survives_a_real_subprocess_argument_round_trip(self) -> None:
        # Hex keeps the test independent of newline conversion on stdout.
        probe = "import sys; print(len(sys.argv), sys.argv[1].encode().hex())"
        for problem, guidance in (
            ("one\x00two", None),
            ("one", "two\x00three"),
            ("one\x00two\r\n", "three\x00four"),
        ):
            with self.subTest(problem=problem, guidance=guidance):
                prepared = self._prepare(problem, guidance)
                result = run_command(
                    [sys.executable, "-I", "-B", "-S", "-c", probe, prepared.prompt],
                    cwd=prepared.work_dir,
                    timeout=15,
                    check=True,
                )
                self.assertEqual(result.stdout.strip(), f"2 {prepared.prompt.encode().hex()}")
                self.assertIn(r"\x00", prepared.prompt)

    def test_cosh_receives_the_rendered_prompt_after_its_options(self) -> None:
        for limit in (0, 3):
            with self.subTest(limit=limit):
                prepared = self._prepare("read\x00record", "write\x00record")
                prepared.max_turns = limit
                completed = CommandResult(args=("cosh",), returncode=0, stdout="", stderr="")
                with patch(f"{_ADAPTER}.run_command", return_value=completed) as launch:
                    self.adapter.run(prepared)

                launch.assert_called_once()
                args = launch.call_args.args[0]
                options = ["--max-session-turns", str(limit)] if limit else []
                self.assertEqual(args, ["cosh", "--yolo", *options, prepared.prompt])
                self.assertNotIn("\x00", args[-1])
                self.assertIn(r"read\x00record", args[-1])
                self.assertIn(r"write\x00record", args[-1])

    def test_manifest_distinguishes_source_bytes_from_rendered_text(self) -> None:
        for guidance in (None, "Record\x00separator"):
            with self.subTest(guidance=guidance):
                problem = "Check\x00the delimiter"
                instance = _case(problem_statement=problem)
                prepared = self._prepare(problem, guidance)
                with patch("swe_runner.run.io.input_manifest._runner_git_info", return_value={}):
                    manifest = build_input_manifest(
                        agent_name="cosh",
                        prepared=prepared,
                        manifest_path=self.root / "input_manifest.json",
                    )

                self.assertEqual(manifest["dataset"]["problem_statement"], text_record(problem))
                self.assertEqual(manifest["dataset"]["row_sha256"], dataset_row_digest(instance))
                self.assertEqual(manifest["prompt"], text_record(prepared.prompt))
                self.assertIn(r"Check\x00the delimiter", prepared.prompt)
                if guidance is not None:
                    resource = manifest["files"]["per_case_prompt"]
                    self.assertEqual(resource["sha256"], text_record(guidance)["sha256"])
                    self.assertIn(r"Record\x00separator", prepared.prompt)

    def test_failed_identity_validation_releases_prepared_workspace(self) -> None:
        for field in ("repo", "base_commit"):
            with self.subTest(field=field):
                self.docker.reset_mock()
                instance = _case(**{field: "a\x00b"})
                with self.assertRaisesRegex(ValueError, field):
                    self.adapter.prepare(instance, Settings())

                self.docker.start.assert_called_once_with()
                self.docker.cleanup.assert_called_once_with(timeout=0)
