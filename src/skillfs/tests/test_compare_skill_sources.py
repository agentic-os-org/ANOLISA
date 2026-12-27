#!/usr/bin/env python3
"""Regression tests for compare_skill_sources.py.

Drives the real helper CLI against a fake ``skillfs`` executable that emits
versioned JSON reports. Covers the issue's managed-mount scenario, package
identity changes, default-listing-only changes, and failed or unverifiable
observations that must stay unknown.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "skills"
    / "skillfs-mount"
    / "scripts"
    / "compare_skill_sources.py"
)

MOUNTPOINT = "/mnt/skillfs"
TEAM = "/srv/skills/team"
LOCAL = "/srv/skills/local"
PACKAGE_ROOT = "/srv/plugins/reports"

FAKE_IMPL = """\
import json
import os
import sys
from pathlib import Path

state = Path(os.environ["FAKE_SKILLFS_STATE"])
with (state / "calls.jsonl").open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\\n")
if "--config" in sys.argv:
    key = "config"
elif "--mountpoint" in sys.argv:
    key = "runtime"
else:
    key = "other"
scenario = json.loads((state / "scenario.json").read_text(encoding="utf-8"))
response = scenario.get(key, {"exit": 64, "stdout": "", "stderr": f"unexpected {key} query"})
sys.stdout.write(response.get("stdout", ""))
sys.stderr.write(response.get("stderr", ""))
raise SystemExit(response.get("exit", 0))
"""


def copy_report(
    source: str,
    skill: str = "review",
    package_id: str | None = None,
    version: str | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "source": source,
        "path": f"{source}/{skill}/SKILL.md",
        "parse_status": "ok",
        "parse_message": None,
        "enabled": True,
    }
    if package_id is not None:
        data["package_id"] = package_id
    if version is not None:
        data["version"] = version
    return data


def config_report(
    *,
    selected: dict[str, Any] | None = None,
    effective_default: Any = True,
    selection_status: str = "discovered",
    status: str = "complete",
    mountpoint: str | None = MOUNTPOINT,
    views_status: str = "absent",
    requested_skill: str | None = "review",
    phase: str | None = None,
    blocker: str | None = None,
    skills: list[dict[str, Any]] | None = None,
    schema_version: int = 1,
    target: str = "configuration",
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "schema_version": schema_version,
        "target": target,
        "status": status,
        "config_path": "/work/mount.toml",
        "mountpoint": mountpoint,
        "sources": [LOCAL, TEAM],
        "requested_skill": requested_skill,
        "selection_status": selection_status,
        "views": {
            "path": f"{LOCAL}/skillfs-views.toml",
            "status": views_status,
            "effective_default": None,
        },
        "skills": [],
    }
    if phase is not None:
        report["phase"] = phase
    if blocker is not None:
        report["blocker"] = blocker
    if skills is not None:
        report["skills"] = skills
    elif selection_status == "discovered":
        row: dict[str, Any] = {
            "name": requested_skill or "review",
            "selected": selected if selected is not None else copy_report(TEAM),
            "shadowed": [],
            "effective_default": effective_default,
            "default_reason": "unknown",
            "configured_views": None,
            "secondary_views": None,
        }
        if isinstance(effective_default, bool):
            row["default_reason"] = (
                "no_views_configuration" if effective_default else "assigned_secondary"
            )
            row["configured_views"] = []
            row["secondary_views"] = []
        report["skills"] = [row]
    return report


def runtime_report(
    *,
    selected: dict[str, Any] | None = None,
    effective_default: Any = True,
    selection_status: str = "selected",
    status: str = "available",
    mountpoint: str = MOUNTPOINT,
    requested_skill: str = "review",
    reason: str | None = None,
    schema_version: int = 1,
    target: str = "runtime",
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "schema_version": schema_version,
        "target": target,
        "mountpoint": mountpoint,
        "instance_id": "skillfs-test-instance",
        "requested_skill": requested_skill,
        "status": status,
    }
    if status == "available":
        report.update(
            {
                "worker": {"pid": 1234, "start_ticks": 5678, "mount_id": 42},
                "selection_status": selection_status,
                "selected": None,
                "shadowed": [],
                "effective_default": effective_default,
            }
        )
        if selection_status == "selected":
            report["selected"] = selected if selected is not None else copy_report(TEAM)
        elif selection_status == "virtual":
            report["shadowed"] = [copy_report(TEAM)]
    else:
        report["reason"] = reason or "no active managed instance at this mountpoint"
    return report


def response(
    report: dict[str, Any] | None = None,
    *,
    exit_code: int = 0,
    stdout: str | None = None,
    stderr: str = "",
) -> dict[str, Any]:
    if stdout is None:
        stdout = (
            json.dumps(report, indent=2, ensure_ascii=False) + "\n"
            if report is not None
            else ""
        )
    return {"exit": exit_code, "stdout": stdout, "stderr": stderr}


@unittest.skipIf(os.name == "nt", "fake skillfs is a POSIX executable wrapper")
class CompareSkillSourcesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_path = self.root / "mount.toml"
        self.config_path.write_text(
            f'mountpoint = "{MOUNTPOINT}"\nsources = ["{TEAM}", "{LOCAL}"]\n',
            encoding="utf-8",
        )
        self.state = self.root / "state"
        self.state.mkdir()
        impl = self.root / "fake_impl.py"
        impl.write_text(FAKE_IMPL, encoding="utf-8")
        self.fake = self.root / "fake_skillfs"
        self.fake.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{impl}" "$@"\n',
            encoding="utf-8",
        )
        self.fake.chmod(0o755)

    def set_responses(
        self,
        config: dict[str, Any] | None = None,
        runtime: dict[str, Any] | None = None,
    ) -> None:
        scenario: dict[str, Any] = {}
        if config is not None:
            scenario["config"] = config
        if runtime is not None:
            scenario["runtime"] = runtime
        (self.state / "scenario.json").write_text(
            json.dumps(scenario), encoding="utf-8"
        )

    def calls(self) -> list[list[str]]:
        path = self.state / "calls.jsonl"
        if not path.exists():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line
        ]

    def reset_calls(self) -> None:
        (self.state / "calls.jsonl").unlink(missing_ok=True)

    def run_raw(self, *args: str, env: dict[str, str] | None = None):
        full_env = {**os.environ, "FAKE_SKILLFS_STATE": str(self.state)}
        if env:
            full_env.update(env)
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            timeout=60,
            env=full_env,
        )

    def run_helper(
        self,
        *extra: str,
        skill: str = "review",
        skillfs: str | None = None,
    ):
        return self.run_raw(
            "--config",
            str(self.config_path),
            "--skill",
            skill,
            "--skillfs",
            skillfs if skillfs is not None else str(self.fake),
            *extra,
        )

    def run_json(
        self,
        *extra: str,
        skill: str = "review",
        skillfs: str | None = None,
    ):
        proc = self.run_helper("--format", "json", *extra, skill=skill, skillfs=skillfs)
        self.assertEqual(proc.stderr, "")
        return proc, json.loads(proc.stdout)

    def assert_queries(
        self,
        *,
        mountpoint: str = MOUNTPOINT,
        skill: str = "review",
        include_runtime: bool = True,
    ) -> None:
        expected = [
            [
                "explain",
                "--config",
                str(self.config_path),
                "--skill",
                skill,
                "--format",
                "json",
            ]
        ]
        if include_runtime:
            expected.append(
                [
                    "explain",
                    "--mountpoint",
                    mountpoint,
                    "--skill",
                    skill,
                    "--format",
                    "json",
                ]
            )
        self.assertEqual(self.calls(), expected)


class TestMatchesAndChanges(CompareSkillSourcesTestCase):
    def test_initial_mount_matches_and_uses_reported_mountpoint(self) -> None:
        reported = "/tmp/reported-mount"
        self.set_responses(
            response(config_report(selected=copy_report(TEAM), mountpoint=reported)),
            response(runtime_report(selected=copy_report(TEAM), mountpoint=reported)),
        )
        proc = self.run_helper()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertIn("Verdict: match", out)
        self.assertIn("selection: same", out)
        self.assertIn("default listing: same", out)
        self.assertIn("selected: /srv/skills/team/review/SKILL.md", out)
        self.assertIn("source: /srv/skills/team", out)
        self.assertIn("listed in default: true", out)
        self.assertIn(
            "A matching selection says nothing about file contents or whether "
            "an agent loaded the skill.",
            out,
        )
        self.assertIn("Next steps:", out)
        self.assert_queries(mountpoint=reported)

    def test_issue_steps_source_order_edit_then_remount(self) -> None:
        self.set_responses(
            response(config_report(selected=copy_report(TEAM))),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        initial = self.run_helper()
        self.assertEqual(initial.returncode, 0)
        self.assertIn("Verdict: match", initial.stdout)

        self.set_responses(
            response(config_report(selected=copy_report(LOCAL))),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        edited = self.run_helper()
        self.assertEqual(edited.returncode, 0, edited.stderr)
        self.assertIn("Verdict: selection_changed", edited.stdout)
        self.assertIn("selection: differs", edited.stdout)
        self.assertIn("default listing: same", edited.stdout)
        self.assertIn("selected: /srv/skills/local/review/SKILL.md", edited.stdout)
        self.assertIn("selected: /srv/skills/team/review/SKILL.md", edited.stdout)
        self.assertIn("stop the managed mount", edited.stdout)
        self.assertIn("does not restart or modify anything", edited.stdout)

        self.set_responses(
            response(config_report(selected=copy_report(LOCAL))),
            response(runtime_report(selected=copy_report(LOCAL))),
        )
        remounted = self.run_helper()
        self.assertEqual(remounted.returncode, 0)
        self.assertIn("Verdict: match", remounted.stdout)
        self.assertIn("selected: /srv/skills/local/review/SKILL.md", remounted.stdout)

    def test_default_listing_only_change_is_visibility_only(self) -> None:
        self.set_responses(
            response(config_report(selected=copy_report(TEAM), effective_default=True)),
            response(
                runtime_report(selected=copy_report(TEAM), effective_default=False)
            ),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(data["verdict"], "visibility_only")
        self.assertTrue(data["selection_matches"])
        self.assertFalse(data["default_listing_matches"])
        self.assertTrue(data["configured"]["comparable"])
        self.assertTrue(data["runtime"]["comparable"])
        self.assertTrue(data["configured"]["listed_in_default"])
        self.assertFalse(data["runtime"]["listed_in_default"])

        text = self.run_helper().stdout
        self.assertIn("Verdict: visibility_only", text)
        self.assertIn("only default listing visibility differs", text)
        self.assertIn("skillfs-views.toml", text)

    def test_package_version_change_is_selection_changed(self) -> None:
        self.set_responses(
            response(
                config_report(
                    selected=copy_report(
                        PACKAGE_ROOT, package_id="reports", version="1.3"
                    ),
                    effective_default=True,
                )
            ),
            response(
                runtime_report(
                    selected=copy_report(
                        PACKAGE_ROOT, package_id="reports", version="1.2"
                    ),
                    effective_default=True,
                )
            ),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(data["verdict"], "selection_changed")
        self.assertFalse(data["selection_matches"])
        self.assertTrue(data["default_listing_matches"])
        self.assertEqual(
            data["configured"]["selected"],
            {
                "source": PACKAGE_ROOT,
                "package_id": "reports",
                "version": "1.3",
                "path": f"{PACKAGE_ROOT}/review/SKILL.md",
            },
        )
        self.assertEqual(data["runtime"]["selected"]["version"], "1.2")

        text = self.run_helper().stdout
        self.assertIn("Verdict: selection_changed", text)
        self.assertIn("package_id: reports", text)
        self.assertIn("version: 1.3", text)
        self.assertIn("version: 1.2", text)

    def test_package_id_change_is_selection_changed(self) -> None:
        self.set_responses(
            response(
                config_report(
                    selected=copy_report(
                        PACKAGE_ROOT, package_id="reports-a", version="1.0"
                    )
                )
            ),
            response(
                runtime_report(
                    selected=copy_report(
                        PACKAGE_ROOT, package_id="reports-b", version="1.0"
                    )
                )
            ),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(data["verdict"], "selection_changed")
        self.assertEqual(data["configured"]["selected"]["package_id"], "reports-a")
        self.assertEqual(data["runtime"]["selected"]["package_id"], "reports-b")

    def test_missing_version_on_one_side_is_selection_changed(self) -> None:
        self.set_responses(
            response(
                config_report(
                    selected=copy_report(
                        PACKAGE_ROOT, package_id="reports", version="1.2"
                    )
                )
            ),
            response(
                runtime_report(selected=copy_report(PACKAGE_ROOT, package_id="reports"))
            ),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(data["verdict"], "selection_changed")
        self.assertEqual(data["configured"]["selected"]["version"], "1.2")
        self.assertNotIn("version", data["runtime"]["selected"])

    def test_both_not_discovered_matches(self) -> None:
        self.set_responses(
            response(config_report(selection_status="not_discovered")),
            response(
                runtime_report(
                    selection_status="not_discovered",
                    effective_default=False,
                )
            ),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(data["verdict"], "match")
        self.assertTrue(data["selection_matches"])
        self.assertTrue(data["default_listing_matches"])
        self.assertIsNone(data["configured"]["selected"])
        self.assertFalse(data["configured"]["listed_in_default"])
        self.assertIsNone(data["runtime"]["selected"])
        self.assertFalse(data["runtime"]["listed_in_default"])

        text = self.run_helper().stdout
        self.assertIn("Verdict: match", text)
        self.assertIn("selected: none (not discovered)", text)

    def test_config_absent_runtime_still_selected_is_selection_changed(self) -> None:
        self.set_responses(
            response(config_report(selection_status="not_discovered")),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(data["verdict"], "selection_changed")
        self.assertIsNone(data["configured"]["selected"])
        self.assertEqual(data["runtime"]["selected"]["source"], TEAM)
        self.assertFalse(data["default_listing_matches"])
        text = self.run_helper().stdout
        self.assertIn("Verdict: selection_changed", text)
        self.assertIn("Default listing visibility also differs", text)

    def test_runtime_not_discovered_after_config_selected_is_selection_changed(
        self,
    ) -> None:
        self.set_responses(
            response(config_report(selected=copy_report(LOCAL))),
            response(
                runtime_report(
                    selection_status="not_discovered",
                    effective_default=False,
                )
            ),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(data["verdict"], "selection_changed")
        self.assertEqual(data["configured"]["selected"]["source"], LOCAL)
        self.assertIsNone(data["runtime"]["selected"])


class TestUnknownObservations(CompareSkillSourcesTestCase):
    def test_incomplete_config_views_failure_is_unknown(self) -> None:
        self.set_responses(
            response(
                config_report(
                    selected=copy_report(TEAM),
                    effective_default="unknown",
                    status="incomplete",
                    views_status="invalid_or_unreadable",
                    phase="views_loading",
                    blocker="failed to parse skillfs-views.toml: invalid TOML",
                ),
                exit_code=1,
            ),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(data["verdict"], "unknown")
        self.assertIsNone(data["selection_matches"])
        self.assertIsNone(data["default_listing_matches"])
        configured = data["configured"]
        self.assertFalse(configured["comparable"])
        self.assertEqual(configured["status"], "incomplete")
        self.assertEqual(configured["selection_status"], "discovered")
        self.assertEqual(configured["selected"]["source"], TEAM)
        self.assertIsNone(configured["listed_in_default"])
        self.assertTrue(
            any(
                "incomplete" in issue and "views_loading" in issue
                for issue in configured["issues"]
            )
        )
        self.assertTrue(data["runtime"]["comparable"])
        self.assertEqual(data["runtime"]["selected"]["source"], TEAM)
        # The runtime query still runs using the reported mountpoint.
        self.assertEqual(len(self.calls()), 2)

        text = self.run_helper().stdout
        self.assertIn("Verdict: unknown", text)
        self.assertNotIn("Verdict: match", text)
        self.assertNotIn("Verdict: selection_changed", text)
        self.assertNotIn("Verdict: visibility_only", text)
        self.assertIn("no match or mismatch verdict", text)
        self.assertIn("views_loading", text)
        self.assertIn("selected (observed; not used for verdict)", text)

    def test_config_incomplete_with_exit_zero_is_unknown(self) -> None:
        self.set_responses(
            response(
                config_report(
                    selected=copy_report(TEAM),
                    effective_default="unknown",
                    status="incomplete",
                    views_status="invalid_or_unreadable",
                    phase="views_loading",
                    blocker="views unreadable",
                ),
                exit_code=0,
            ),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertFalse(data["configured"]["comparable"])
        self.assertTrue(
            any(
                "exit code 0 does not match status 'incomplete'" in issue
                for issue in data["configured"]["issues"]
            )
        )

    def test_config_complete_with_nonzero_exit_is_unknown(self) -> None:
        self.set_responses(
            response(
                config_report(selected=copy_report(TEAM)),
                exit_code=1,
            ),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertFalse(data["configured"]["comparable"])
        self.assertTrue(
            any(
                "exit code 1 does not match status 'complete'" in issue
                for issue in data["configured"]["issues"]
            )
        )

    def test_runtime_available_with_nonzero_exit_is_unknown(self) -> None:
        self.set_responses(
            response(config_report(selected=copy_report(TEAM))),
            response(runtime_report(selected=copy_report(TEAM)), exit_code=1),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertFalse(data["runtime"]["comparable"])
        self.assertTrue(
            any(
                "exit code 1 does not match status 'available'" in issue
                for issue in data["runtime"]["issues"]
            )
        )

    def test_runtime_unavailable_is_unknown(self) -> None:
        reason = "no active managed instance at this mountpoint"
        self.set_responses(
            response(config_report(selected=copy_report(LOCAL))),
            response(
                runtime_report(status="unavailable", reason=reason),
                exit_code=1,
            ),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(data["verdict"], "unknown")
        self.assertIsNone(data["selection_matches"])
        self.assertTrue(data["configured"]["comparable"])
        runtime = data["runtime"]
        self.assertFalse(runtime["comparable"])
        self.assertTrue(runtime["queried"])
        self.assertEqual(runtime["status"], "unavailable")
        self.assertEqual(runtime["reason"], reason)
        self.assertIsNone(runtime["listed_in_default"])
        self.assertTrue(
            any(
                "unavailable" in issue and reason in issue
                for issue in runtime["issues"]
            )
        )

        text = self.run_helper().stdout
        self.assertIn("Verdict: unknown", text)
        self.assertIn("runtime report is unavailable", text)
        self.assertIn(reason, text)
        self.assertIn("retry after a worker transition", text)
        self.assertIn("No match or mismatch verdict", text)

    def test_runtime_virtual_entry_is_unknown(self) -> None:
        self.set_responses(
            response(
                config_report(
                    requested_skill="skill-discover",
                    selection_status="not_discovered",
                )
            ),
            response(
                runtime_report(
                    requested_skill="skill-discover",
                    selection_status="virtual",
                    effective_default=True,
                )
            ),
        )
        proc, data = self.run_json(skill="skill-discover")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(data["verdict"], "unknown")
        self.assertFalse(data["runtime"]["comparable"])
        self.assertEqual(data["runtime"]["selection_status"], "virtual")
        self.assertTrue(data["runtime"]["listed_in_default"])
        self.assertIsNone(data["runtime"]["selected"])
        self.assertTrue(any("virtual" in issue for issue in data["runtime"]["issues"]))
        self.reset_calls()
        text = self.run_helper(skill="skill-discover").stdout
        self.assertIn("Verdict: unknown", text)
        self.assertIn("generated virtual entry", text)
        self.assertIn("Query an exact real skill directory name", text)
        self.assertNotIn("Verdict: selection_changed", text)
        self.assert_queries(skill="skill-discover")

    def test_runtime_refused_query_is_unknown(self) -> None:
        self.set_responses(
            response(config_report(selected=copy_report(TEAM))),
            response(
                runtime_report(
                    status="unavailable",
                    reason="cannot verify the current mount and worker generation",
                ),
                exit_code=1,
            ),
        )
        proc = self.run_helper()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Verdict: unknown", proc.stdout)
        self.assertNotIn("Verdict: match", proc.stdout)

    def test_missing_mountpoint_skips_runtime_query(self) -> None:
        self.set_responses(
            response(config_report(selected=copy_report(TEAM), mountpoint=None)),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(data["verdict"], "unknown")
        self.assertIsNone(data["mountpoint"])
        self.assertTrue(data["configured"]["comparable"])
        runtime = data["runtime"]
        self.assertFalse(runtime["queried"])
        self.assertFalse(runtime["comparable"])
        self.assertIsNone(runtime["exit_code"])
        self.assertIsNone(runtime["status"])
        self.assertTrue(
            any("runtime query skipped" in issue for issue in runtime["issues"])
        )
        self.assert_queries(include_runtime=False)

    def test_config_invalid_json_skips_runtime_query(self) -> None:
        self.set_responses(
            response(
                exit_code=1,
                stdout="not json\n",
                stderr="unexpected failure\n",
            ),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertFalse(data["runtime"]["queried"])
        self.assertTrue(
            any("invalid JSON" in issue for issue in data["configured"]["issues"])
        )
        self.assertTrue(
            any("unexpected failure" in issue for issue in data["configured"]["issues"])
        )
        self.assert_queries(include_runtime=False)

    def test_runtime_invalid_json_is_unknown(self) -> None:
        self.set_responses(
            response(config_report(selected=copy_report(TEAM))),
            response(exit_code=0, stdout="{broken\n", stderr=""),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertFalse(data["runtime"]["comparable"])
        self.assertTrue(
            any("invalid JSON" in issue for issue in data["runtime"]["issues"])
        )

    def test_unsupported_config_schema_skips_runtime_query(self) -> None:
        self.set_responses(
            response(config_report(selected=copy_report(TEAM), schema_version=2)),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertFalse(data["runtime"]["queried"])
        self.assertTrue(
            any(
                "unsupported configuration report schema_version 2" in issue
                for issue in data["configured"]["issues"]
            )
        )
        self.assert_queries(include_runtime=False)

    def test_unsupported_runtime_schema_is_unknown(self) -> None:
        self.set_responses(
            response(config_report(selected=copy_report(TEAM))),
            response(runtime_report(selected=copy_report(TEAM), schema_version=2)),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertTrue(
            any(
                "unsupported runtime report schema_version 2" in issue
                for issue in data["runtime"]["issues"]
            )
        )

    def test_requested_skill_mismatch_is_unknown(self) -> None:
        self.set_responses(
            response(config_report(selected=copy_report(TEAM))),
            response(
                runtime_report(selected=copy_report(TEAM), requested_skill="other")
            ),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertTrue(
            any(
                "requested_skill" in issue and "does not match" in issue
                for issue in data["runtime"]["issues"]
            )
        )

    def test_config_discovered_without_confirmed_row_is_unknown(self) -> None:
        self.set_responses(
            response(config_report(selected=copy_report(TEAM), skills=[])),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertFalse(data["configured"]["comparable"])
        self.assertTrue(
            any("0 confirmed row(s)" in issue for issue in data["configured"]["issues"])
        )

    def test_runtime_selected_without_copy_is_unknown(self) -> None:
        runtime = runtime_report(selected=copy_report(TEAM))
        runtime["selected"] = None
        self.set_responses(
            response(config_report(selected=copy_report(TEAM))),
            response(runtime),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertFalse(data["runtime"]["comparable"])

    def test_unknown_effective_default_is_unknown(self) -> None:
        self.set_responses(
            response(
                config_report(selected=copy_report(TEAM), effective_default="unknown")
            ),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertFalse(data["configured"]["comparable"])
        self.assertTrue(
            any(
                "effective_default" in issue and "not a boolean" in issue
                for issue in data["configured"]["issues"]
            )
        )

    def test_missing_skillfs_executable_is_unknown(self) -> None:
        proc, data = self.run_json(skillfs=str(self.root / "does-not-exist"))
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertTrue(
            any("could not execute" in issue for issue in data["configured"]["issues"])
        )
        self.assertFalse(data["runtime"]["queried"])
        self.assertNotIn("Traceback", proc.stderr)


class TestOutputContract(CompareSkillSourcesTestCase):
    def test_unicode_config_path_on_ascii_and_utf8_stdout(self) -> None:
        self.set_responses(response(config_report()), response(runtime_report()))
        path = "café-配置-\U0001f30d.toml"
        escaped = r"caf\xe9-\u914d\u7f6e-\U0001f30d.toml"
        args = ("--config", path, "--skill", "review", "--skillfs", str(self.fake))
        for encoding in ("ascii", "utf-8"):
            env = {"PYTHONIOENCODING": encoding}
            with self.subTest(encoding=encoding, output="json"):
                proc = self.run_raw(*args, "--format", "json", env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                data = json.loads(proc.stdout)
                self.assertEqual(data["config"], path)
                self.assertEqual(data["verdict"], "match")
                if encoding == "utf-8":
                    self.assertIn(path, proc.stdout)
            with self.subTest(encoding=encoding, output="text"):
                proc = self.run_raw(*args, env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                expected = path if encoding == "utf-8" else escaped
                self.assertIn(f"Configuration: {expected}", proc.stdout)
                self.assertIn("Verdict: match", proc.stdout)

    def test_ascii_stdout_preserves_unknown_json_for_missing_cli(self) -> None:
        proc = self.run_raw(
            "--config",
            "配置.toml",
            "--skill",
            "review",
            "--skillfs",
            str(self.root / "missing"),
            "--format",
            "json",
            env={"PYTHONIOENCODING": "ascii"},
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr, "")
        data = json.loads(proc.stdout)
        self.assertEqual(data["verdict"], "unknown")
        self.assertEqual(data["config"], "配置.toml")

    def test_json_output_contract(self) -> None:
        self.set_responses(
            response(config_report(selected=copy_report(TEAM))),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["skill"], "review")
        self.assertEqual(data["config"], str(self.config_path))
        self.assertEqual(data["mountpoint"], MOUNTPOINT)
        self.assertEqual(data["verdict"], "match")
        self.assertEqual(
            set(data),
            {
                "schema_version",
                "skill",
                "config",
                "mountpoint",
                "verdict",
                "selection_matches",
                "default_listing_matches",
                "configured",
                "runtime",
                "limitations",
                "next_steps",
            },
        )
        self.assertEqual(
            data["configured"]["selected"],
            {
                "source": TEAM,
                "path": f"{TEAM}/review/SKILL.md",
            },
        )
        self.assertEqual(data["runtime"]["worker"]["pid"], 1234)
        self.assertIn(
            "A matching selection says nothing about file contents or whether "
            "an agent loaded the skill.",
            data["limitations"],
        )
        self.assertTrue(data["next_steps"])

    def test_unknown_json_has_null_comparison_flags(self) -> None:
        self.set_responses(
            response(
                config_report(
                    selected=copy_report(TEAM),
                    effective_default="unknown",
                    status="incomplete",
                    views_status="invalid_or_unreadable",
                    phase="views_loading",
                    blocker="bad views",
                ),
                exit_code=1,
            ),
            response(runtime_report(selected=copy_report(TEAM))),
        )
        proc, data = self.run_json()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["verdict"], "unknown")
        self.assertIsNone(data["selection_matches"])
        self.assertIsNone(data["default_listing_matches"])
        self.assertEqual(
            data["next_steps"][-1],
            "No match or mismatch verdict was produced for an incomplete or "
            "unverifiable observation.",
        )

    def test_usage_errors_exit_two(self) -> None:
        for args in (
            (),
            ("--skill", "review"),
            ("--config", str(self.config_path)),
            ("--config", "", "--skill", "review"),
            (
                "--config",
                str(self.config_path),
                "--skill",
                "   ",
            ),
            (
                "--config",
                str(self.config_path),
                "--skill",
                "review",
                "--skillfs",
                "",
            ),
        ):
            with self.subTest(args=args):
                proc = self.run_raw(*args)
                self.assertEqual(proc.returncode, 2, proc.stderr)


if __name__ == "__main__":
    unittest.main()
