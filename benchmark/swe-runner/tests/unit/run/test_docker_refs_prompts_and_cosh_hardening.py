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

"""Regression tests for Docker ref classification, prompt resource safety, and CoshAdapter (#12160)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from swe_runner.agents import AgentNotFoundError
from swe_runner.agents.cosh.adapter import CoshAdapter
from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.common.commands import CommandResult
from swe_runner.common.models import AgentConfig, Settings, SWEInstance
from swe_runner.run.prompting.prompt_resources import (
    builtin_skill_available,
    load_builtin_skill_text,
    load_custom_prompt,
    load_optional_builtin_skill_text,
    load_required_custom_prompt,
    resolve_custom_prompt_path,
)
from swe_runner.run.prompting.prompts import build_prompt
from swe_runner.run.workspace.docker_refs import (
    build_pull_image_name,
    get_docker_image_name,
    image_has_registry,
    safe_docker_name,
)


def _make_instance(**overrides: object) -> SWEInstance:
    values = {
        "instance_id": "django__django-1234",
        "repo": "django/django",
        "version": "3.2",
        "base_commit": "abc123",
        "problem_statement": "Fix ORM regression",
        "patch": "",
        "test_patch": "",
    }
    values.update(overrides)
    return SWEInstance(**values)


class DockerRefsHardeningTests(unittest.TestCase):
    def test_slashless_and_malformed_image_refs_are_not_registries(self) -> None:
        for ref in (
            "python:3.12",
            "ubuntu@sha256:0123456789abcdef",
            "my.image",
            "localhost",
            "example.com/",
            ":5000/repo",
            "registry:abc/repo",
            "registry:99999/repo",
            "./repo",
            "../repo",
            "swebench/repo:tag",
        ):
            with self.subTest(ref=ref):
                self.assertFalse(image_has_registry(ref))

        for valid_ref in (
            "localhost/repo:tag",
            "localhost:5000/repo:tag",
            "example.com/repo:tag",
            "mirror.example.com:8443/ns/repo:1.0",
            "[::1]:5000/repo:tag",
        ):
            with self.subTest(valid_ref=valid_ref):
                self.assertTrue(image_has_registry(valid_ref))

    def test_build_pull_image_name_handles_blank_and_prefixed_mirrors(self) -> None:
        self.assertEqual(
            build_pull_image_name("swebench/repo:tag", "///"),
            "swebench/repo:tag",
        )
        self.assertEqual(
            build_pull_image_name("swebench/repo:tag", "   "),
            "swebench/repo:tag",
        )
        self.assertEqual(
            build_pull_image_name(
                "mirror.local/cache/swebench/repo:tag",
                "mirror.local/cache/",
            ),
            "mirror.local/cache/swebench/repo:tag",
        )
        self.assertEqual(
            build_pull_image_name(
                "upstream.io/cache/swebench/repo:tag",
                "mirror.local/cache/",
            ),
            "mirror.local/cache/swebench/repo:tag",
        )

    def test_whitespace_explicit_image_fields_fall_back_and_empty_docker_name_is_safe(
        self,
    ) -> None:
        inst = _make_instance(image_name="   ", docker_image="\t\n")
        self.assertEqual(
            get_docker_image_name(inst),
            "swebench/sweb.eval.x86_64.django_1776_django-1234:latest",
        )
        self.assertEqual(safe_docker_name(""), "s")


class PromptResourcesAndBuilderHardeningTests(unittest.TestCase):
    def test_resolve_custom_prompt_path_rejects_traversal_and_escaping_symlinks(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prompts_dir = Path(tmp) / "prompts"
            prompts_dir.mkdir()
            for bad_id in (
                "",
                "   ",
                ".",
                "..",
                "../secret",
                "/etc/passwd",
                "a/b",
                "a\\b",
                "bad\x00id",
            ):
                with self.subTest(bad_id=bad_id):
                    with self.assertRaises(ValueError):
                        resolve_custom_prompt_path(bad_id, prompts_dir)

            outside = Path(tmp) / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            escaped = prompts_dir / "escaped_case"
            try:
                escaped.symlink_to(outside)
            except OSError:
                pass
            else:
                with self.assertRaises(ValueError):
                    resolve_custom_prompt_path("escaped_case", prompts_dir)

    def test_invalid_utf8_and_bom_only_prompts_and_skills_are_handled_safely(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prompts_dir = root / "prompts"
            prompts_dir.mkdir()

            corrupt_prompt = prompts_dir / "case_corrupt"
            corrupt_prompt.write_bytes(b"\xff\xfe\x80")
            self.assertIsNone(load_custom_prompt("case_corrupt", prompts_dir=prompts_dir))
            with self.assertRaises(RuntimeError):
                load_required_custom_prompt("case_corrupt", prompts_dir=prompts_dir)

            bom_only_prompt = prompts_dir / "case_bom"
            bom_only_prompt.write_bytes(b"\xef\xbb\xbf   \n")
            self.assertIsNone(load_custom_prompt("case_bom", prompts_dir=prompts_dir))
            with self.assertRaises(RuntimeError):
                load_required_custom_prompt("case_bom", prompts_dir=prompts_dir)

            skills_dir = root / "skills"
            skill_file = skills_dir / "swe-bench-patch-generation" / "SKILL.md"
            skill_file.parent.mkdir(parents=True)

            skill_file.write_bytes(b"")
            self.assertFalse(builtin_skill_available(skills_dir=skills_dir))

            skill_file.write_bytes(b"\xef\xbb\xbf\n")
            self.assertFalse(builtin_skill_available(skills_dir=skills_dir))

            skill_file.write_bytes(b"\xff\xfe\x80")
            self.assertFalse(builtin_skill_available(skills_dir=skills_dir))
            self.assertIsNone(load_optional_builtin_skill_text(skills_dir=skills_dir))
            with self.assertRaises(RuntimeError):
                load_builtin_skill_text(skills_dir=skills_dir)

    def test_build_prompt_validates_flags_container_name_and_work_dir(self) -> None:
        inst = _make_instance()
        with self.assertRaises(ValueError):
            build_prompt(
                inst,
                Path("/testbed"),
                "swe-container",
                use_skill=True,
                use_per_case_prompt=True,
            )

        for bad_container in ("", "   ", "bad name", "bad\nname", "-leading"):
            with self.subTest(bad_container=bad_container):
                with self.assertRaises(ValueError):
                    build_prompt(inst, Path("/testbed"), bad_container)

        for bad_workdir in (Path("relative/dir"), Path("/bad\ndir"), Path("/bad'dir")):
            with self.subTest(bad_workdir=str(bad_workdir)):
                with self.assertRaises(ValueError):
                    build_prompt(inst, bad_workdir, "swe-container")


class CoshAdapterHardeningTests(unittest.TestCase):
    def test_prepare_extends_container_timeout_beyond_agent_timeout(self) -> None:
        inst = _make_instance()
        settings = Settings(agent=AgentConfig(name="cosh", timeout=10800, step_limit=5))
        docker = MagicMock()
        docker.container_name = "swe-django__django-1234"
        docker.start.return_value = Path("/testbed")

        with (
            patch(
                "swe_runner.agents.cosh.adapter.DockerManager", return_value=docker
            ) as mock_dm,
            patch(
                "swe_runner.agents.cosh.adapter.get_git_revision", return_value="abc123"
            ),
        ):
            CoshAdapter().prepare(inst, settings)

        passed_timeout = mock_dm.call_args.kwargs["container_timeout"]
        self.assertTrue(passed_timeout.endswith("s"))
        self.assertGreater(int(passed_timeout[:-1]), 10800)

    def test_run_places_max_session_turns_before_prompt_and_diagnoses_missing_workdir(
        self,
    ) -> None:
        inst = _make_instance()
        settings = Settings(agent=AgentConfig(name="cosh", timeout=60, step_limit=10))
        prepared = PreparedAgentRun(
            instance=inst,
            settings=settings,
            work_dir=Path("/tmp/nonexistent_swe_workdir"),
            prompt="Fix the bug now",
            timeout=60,
            max_turns=10,
        )

        with patch("swe_runner.agents.cosh.adapter.run_command") as mock_run:
            mock_run.return_value = CommandResult(
                args=("cosh",), returncode=0, stdout="ok", stderr=""
            )
            CoshAdapter().run(prepared)
            cmd = mock_run.call_args.args[0]
            self.assertEqual(
                cmd,
                ["cosh", "--yolo", "--max-session-turns", "10", "Fix the bug now"],
            )

        with tempfile.TemporaryDirectory() as tmp:
            fake_cosh = Path(tmp) / "fake_cosh"
            fake_cosh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            missing_workdir = Path(tmp) / "missing_workdir"
            prepared_missing = PreparedAgentRun(
                instance=inst,
                settings=settings,
                work_dir=missing_workdir,
                prompt="Fix the bug now",
                timeout=60,
                max_turns=0,
            )
            err = FileNotFoundError(2, "No such file or directory", str(missing_workdir))
            with patch("swe_runner.agents.cosh.adapter.run_command", side_effect=err):
                with self.assertRaises(FileNotFoundError) as ctx:
                    CoshAdapter(cosh_path=str(fake_cosh)).run(prepared_missing)
                self.assertNotIsInstance(ctx.exception, AgentNotFoundError)
                self.assertIn("working directory", str(ctx.exception).lower())

    def test_run_maps_not_a_directory_and_avoids_path_permission_probe(self) -> None:
        inst = _make_instance()
        settings = Settings(agent=AgentConfig(name="cosh", timeout=60, step_limit=0))
        prepared = PreparedAgentRun(
            instance=inst, settings=settings, work_dir=Path("/tmp/workdir"), prompt="Fix the bug now", timeout=60, max_turns=0,
        )
        with (
            patch(
                "swe_runner.agents.cosh.adapter.run_command",
                side_effect=NotADirectoryError(20, "Not a directory", None),
            ),
            patch("os.path.isfile", return_value=True),
            patch("os.path.isdir", return_value=False),
            self.assertRaises(FileNotFoundError) as ctx,
        ):
            CoshAdapter().run(prepared)
        self.assertEqual(str(ctx.exception), f"Agent working directory does not exist: {prepared.work_dir}")

        with (
            patch(
                "swe_runner.agents.cosh.adapter.run_command",
                side_effect=PermissionError(13, "Permission denied", "/tmp/workdir/cosh"),
            ),
            patch("os.path.isfile", return_value=False),
            patch("shutil.which", return_value=None),
            patch("pathlib.Path.is_file", side_effect=PermissionError(13, "Permission denied")),
            self.assertRaises(AgentNotFoundError),
        ):
            CoshAdapter().run(prepared)


if __name__ == "__main__":
    unittest.main()
