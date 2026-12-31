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

"""Check OpenClaw agent identity from accepted instance IDs through cleanup."""

from __future__ import annotations

import hashlib
import json
import string
import unittest
from pathlib import Path

import pytest

from swe_runner.agents.openclaw import adapter, client, sandbox
from swe_runner.agents.openclaw.artifacts import OpenClawArtifacts
from swe_runner.agents.openclaw.identifiers import build_openclaw_agent_id
from swe_runner.agents.openclaw.profile import validate_profile_instance_id
from swe_runner.common.commands import CommandResult
from swe_runner.common.models import AgentConfig, OutputConfig, Settings, SWEInstance
from swe_runner.run.prompting.prompt_resources import validate_instance_id


class TestAgentIdSpelling(unittest.TestCase):
    def assert_digested(self, raw: str, prefix: str) -> None:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        agent = build_openclaw_agent_id(raw)
        self.assertEqual(agent, f"{prefix}-{digest}")
        self.assertLessEqual(len(agent), 63)
        self.assertRegex(agent, r"^[a-z0-9][a-z0-9_-]*[a-z0-9]$")

    def test_accepted_ascii_punctuation_cannot_alias_a_literal_hyphen(self) -> None:
        for separator in string.punctuation + " ":
            if separator in "-_\\":
                continue
            raw = f"project{separator}bug"
            with self.subTest(raw=raw):
                validate_instance_id(raw)
                validate_profile_instance_id(raw)
                self.assert_digested(raw, "project-bug")
                self.assertNotEqual(build_openclaw_agent_id(raw), "project-bug")

    def test_canonical_agent_names_stay_verbatim(self) -> None:
        cases = (
            "a",
            "0",
            "a___b--c",
            "project__fix-123",
            "repo-01234567",
            "0" + "-" * 61 + "9",
            "x" * 63,
        )
        for raw in cases:
            with self.subTest(raw=raw):
                self.assertEqual(build_openclaw_agent_id(raw), raw)

    def test_documented_issue_shorthand_keeps_its_readable_name(self) -> None:
        cases = (
            ("django/django#13448", "django-django-13448"),
            ("org2/lib3#007", "org2-lib3-007"),
            ("a/b#1", "a-b-1"),
            ("a" * 59 + "/b#1", "a" * 59 + "-b-1"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(build_openclaw_agent_id(raw), expected)

    def test_issue_separators_are_significant(self) -> None:
        legacy = build_openclaw_agent_id("org/repo#42")
        for raw in ("org/repo-42", "org:repo#42", "org-repo#42", "org/repo/42", "org.repo.42"):
            with self.subTest(raw=raw):
                self.assert_digested(raw, "org-repo-42")
                self.assertNotEqual(build_openclaw_agent_id(raw), legacy)

    def test_issue_parts_must_match_the_entire_short_ascii_form(self) -> None:
        cases = (
            ("Org/repo#42", "org-repo-42"),
            ("org/repo#42a", "org-repo-42a"),
            ("org/repo#4٢", "org-repo-4"),
            ("org/repo#42\n", "org-repo-42"),
            ("org/repo#42#1", "org-repo-42-1"),
            ("org/sub/repo#42", "org-sub-repo-42"),
            ("a" * 60 + "/b#1", "a" * 54),
        )
        for raw, prefix in cases:
            with self.subTest(raw=raw):
                self.assert_digested(raw, prefix)

    def test_hyphens_inside_issue_parts_do_not_hide_the_repository_boundary(self) -> None:
        for raw in ("org-team/repo#1", "org/team-repo#1"):
            with self.subTest(raw=raw):
                self.assert_digested(raw, "org-team-repo-1")

    def test_direct_helper_never_folds_controls_into_a_plain_name(self) -> None:
        # The adapter rejects these. Direct callers still get a safe name.
        for separator in ("\x00", "\t", "\n", "\r", "\x1f", "\x7f", "\x85", "\\"):
            raw = f"lib{separator}case"
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    validate_instance_id(raw)
                self.assert_digested(raw, "lib-case")

    def test_cutting_through_separators_leaves_one_digest_delimiter(self) -> None:
        for run in ("+.", "._", "-+", "__", "/-", "++"):
            raw = "x" * 52 + run + "tail.1"
            with self.subTest(run=run):
                self.assert_digested(raw, "x" * 52)

    def test_digest_covers_changes_beyond_the_agent_name_limit(self) -> None:
        prefix = "lib/" + "x" * 60
        expected = "lib-" + "x" * 50
        names = set()
        for suffix in ("/case", "-case", ".case", "/Case", "/例"):
            raw = prefix + suffix
            with self.subTest(suffix=suffix):
                self.assert_digested(raw, expected)
                names.add(build_openclaw_agent_id(raw))
        self.assertEqual(len(names), 5)

    def test_prefix_budget_starts_after_discarded_characters(self) -> None:
        for lead in ("_", ".", "-/" * 40, "例" * 100, "!" * 4096):
            raw = lead + "a.b" + "z" * 64
            with self.subTest(lead=lead[:10]):
                self.assert_digested(raw, "a-b" + "z" * 51)

    def test_previously_digested_names_keep_the_same_prefix_and_hash(self) -> None:
        cases = (
            ("Lib/Repo", "lib-repo"),
            ("_lib.repo_", "lib-repo"),
            ("pkg/é1", "pkg--1"),
            ("pkg/K1", "pkg--1"),
            ("中/文", "agent"),
            ("", "agent"),
            ("-" * 200, "agent"),
            ("a" * 54 + "/case" * 20, "a" * 54),
        )
        for raw, prefix in cases:
            with self.subTest(raw=raw):
                self.assert_digested(raw, prefix)


def test_agent_artifacts_use_separate_roots_even_with_a_common_session_id(tmp_path: Path) -> None:
    artifacts = OpenClawArtifacts(openclaw_profile_dir=str(tmp_path))
    stores = set()
    sessions = set()
    for raw in ("lib-v2", "lib/v2", "lib.v2", "lib:v2"):
        agent = build_openclaw_agent_id(raw)
        store = artifacts.agent_sqlite_store(agent)
        session = artifacts.session_file(agent, "same-session")
        assert store is not None and session is not None
        assert store.parent.parent == session.parent.parent == tmp_path / "agents" / agent
        assert store not in stores
        assert session not in sessions
        stores.add(store)
        sessions.add(session)


def test_cleanup_leaves_the_literal_id_container_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = sandbox.OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="case")
    neighbor = "label=openclaw.sessionKey=agent:org-repo__1:main"
    removed: list[str] = []
    filters: list[str] = []

    def run(cmd: list[str], **kwargs: object) -> CommandResult:
        stdout = ""
        if cmd[:2] == ["docker", "ps"]:
            label = cmd[cmd.index("--filter") + 1]
            filters.append(label)
            if label == neighbor:
                stdout = "neighbor-container\n"
        else:
            assert cmd[:3] == ["docker", "rm", "-f"]
            removed.extend(cmd[3:])
        return CommandResult(args=tuple(cmd), returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(sandbox, "run_command", run)
    for raw in ("org/repo__1", "org.repo__1", "org:repo__1"):
        manager.remove_stale_agent_containers(build_openclaw_agent_id(raw))
    assert removed == []
    assert len(set(filters)) == 3

    manager.remove_stale_agent_containers(build_openclaw_agent_id("org-repo__1"))
    assert removed == ["neighbor-container"]


def test_config_invocation_and_cleanup_agree_on_the_agent_for_each_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_instance: SWEInstance
) -> None:
    base = tmp_path / "base.json"
    base.write_text('{"agents":{"list":[{"id":"org-repo__1","name":"original"}]}}', encoding="utf-8")
    agent = adapter.OpenClawAdapter(base_config_path=base, profile_link_root=tmp_path / "links")
    settings = Settings(agent=AgentConfig(name="openclaw"), output=OutputConfig(output_dir=tmp_path / "run"))
    workspace = tmp_path / "workspace"
    commands: list[list[str]] = []

    def checkout(*args: object, **kwargs: object) -> Path:
        repo = workspace / "repo"
        repo.mkdir(parents=True)
        return repo

    def run(cmd: list[str], **kwargs: object) -> CommandResult:
        commands.append(cmd)
        stdout = ""
        if "explain" in cmd:
            stdout = json.dumps({"sandbox": {"workspaceRoot": str(workspace / "openclaw-workspace")}})
        return CommandResult(args=tuple(cmd), returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(adapter, "default_workspace_root", lambda _: workspace)
    monkeypatch.setattr(adapter, "prepare_workspace_from_image", checkout)
    monkeypatch.setattr(adapter, "get_git_revision", lambda _: "base")
    monkeypatch.setattr(sandbox, "run_command", run)
    monkeypatch.setattr(client, "run_command", run)
    seen = set()
    for raw in ("org/repo__1", "org:repo__1", "org.repo__1"):
        commands.clear()
        instance = sample_instance.model_copy(update={"instance_id": raw, "image_name": "local:test"})
        prepared = agent.prepare(instance, settings)
        try:
            agent_id = prepared.metadata["agent_id"]
            config = json.loads(Path(prepared.metadata["openclaw_config_path"]).read_bytes())
            entries = {item["id"]: item for item in config["agents"]["list"]}
            assert entries["org-repo__1"] == {"id": "org-repo__1", "name": "original"}
            assert entries[agent_id]["sandbox"]["scope"] == "agent"
            assert agent_id not in seen
            seen.add(agent_id)

            result = agent.run(prepared)
            assert result.success
            assert result.metadata["agent_id"] == agent_id
            invocation = next(cmd for cmd in commands if "--local" in cmd)
            assert invocation[invocation.index("--agent") + 1] == agent_id
            assert invocation[invocation.index("--session-id") + 1] == prepared.metadata["session_id"]
        finally:
            prepared.cleanup()

        selected = [cmd[cmd.index("--agent") + 1] for cmd in commands if "--agent" in cmd]
        assert set(selected) == {agent_id}
        filters = [cmd[-1] for cmd in commands if cmd[:2] == ["docker", "ps"]]
        assert filters == [f"label=openclaw.sessionKey=agent:{agent_id}:main"] * 2
