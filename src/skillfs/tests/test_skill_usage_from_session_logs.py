#!/usr/bin/env python3
"""Regression tests for skill_usage_from_session_logs.py (#6121, #6126).

Drives the real CLI over a temporary openclaw-format log tree.

Baseline on unchanged main:
- ``test_later_valid_call_is_still_counted`` fails: a ``command`` that is a
  list/number/object reaches ``re.search``, the file-level handler stops the
  session, and the later ``/skills/bar/`` call is silently dropped (foo: 1,
  no bar).
- ``test_total_is_reported_in_date_and_session_modes`` fails because
  ``--mode date`` / ``--mode session`` printed ``Total skill calls: 0`` while
  the report body listed real calls.
- ``test_prefixed_skill_path_is_not_misattributed`` and
  ``test_pipeline_attributes_each_call_to_the_referenced_skill`` fail:
  ``find_skill_in_command`` matched by raw substring, so a call to
  ``web-search`` was attributed to ``web`` whenever the dict iterated the
  shorter path first.
- ``test_cli_attributes_prefixed_skills_end_to_end`` fails on any host whose
  readdir lists the shorter name first (the common case) and pins the fixed
  attribution everywhere.
- ``test_shell_operator_boundaries_still_count`` and
  ``test_cli_counts_subshell_and_redirection_references`` pass on unchanged
  main (the substring match counted these forms); they pin that the boundary
  check keeps counting references that sit directly against a grouping or
  redirection operator.
"""

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "skills"
    / "skillfs-mount"
    / "scripts"
    / "skill_usage_from_session_logs.py"
)

TS = "2026-01-01T00:00:00Z"


def tool_call(command, timestamp=TS):
    return json.dumps(
        {
            "timestamp": timestamp,
            "message": {"content": [{"type": "toolCall", "arguments": {"command": command}}]},
        },
        ensure_ascii=False,
    )


class SessionLogsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs_dir = Path(self.tmp.name)
        sessions = self.logs_dir / "agents" / "agent-1" / "sessions"
        sessions.mkdir(parents=True)
        self.log = sessions / "s1.jsonl"

    def write_log(self, lines):
        self.log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run_cli(self, *args, timeout=60):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--logs-dir", str(self.logs_dir), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )


class TestSessionReportOutput(SessionLogsTestCase):
    def test_failed_write_does_not_publish_a_partial_report(self):
        import runpy

        self.write_log([tool_call("cat skills/editor/SKILL.md")])
        output = self.logs_dir / "report.json"
        args = [str(SCRIPT), "--logs-dir", str(self.logs_dir), "--output", str(output)]

        def fail_after_prefix(obj, stream, **kwargs):
            stream.write('{"workspaces": ')
            stream.flush()
            raise OSError("simulated write failure")

        for previous in (None, b'{"previous": true}'):
            with self.subTest(previous=previous):
                if previous is not None:
                    output.write_bytes(previous)
                before = set(self.logs_dir.iterdir())
                with mock.patch.object(sys, "argv", args), mock.patch.object(
                    json, "dump", side_effect=fail_after_prefix
                ), mock.patch("builtins.print"), self.assertRaisesRegex(OSError, "simulated"):
                    runpy.run_path(str(SCRIPT), run_name="__main__")
                self.assertEqual(set(self.logs_dir.iterdir()), before)
                if previous is not None:
                    self.assertEqual(output.read_bytes(), previous)

    def test_directory_suffix_does_not_overwrite_a_regular_report(self):
        output = self.logs_dir / "report.json"
        output.write_bytes(b"{}")
        result = self.run_cli("--output", str(output) + os.sep)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(output.read_bytes(), b"{}")

    @unittest.skipUnless(os.name == "posix", "POSIX permissions and links")
    def test_refresh_through_symlink_keeps_link_and_target_mode(self):
        self.write_log([tool_call("cat skills/editor/SKILL.md")])
        target = self.logs_dir / "report.json"
        target.write_bytes(b"{}")
        target.chmod(0o640)
        alias = self.logs_dir / "latest.json"
        alias.symlink_to(target.name)
        result = self.run_cli("--output", str(alias))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(alias.is_symlink())
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        report = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(report["by_agent"], {"agent-1": {"editor": 1}})


class TestSessionExportInputs(SessionLogsTestCase):
    def export_after_rotation(self, report: Path, *, replace: bool) -> None:
        # Rotate between the read and the export without racing a subprocess.
        spec = importlib.util.spec_from_file_location("skill_usage_session", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        analyze = mod.analyze_all_sessions

        def rotate(*args: object, **kwargs: object) -> dict:
            results = analyze(*args, **kwargs)
            self.log.rename(self.log.with_suffix(".jsonl.old"))
            if replace:
                self.write_log(['{"type": "session"}'])
            return results

        argv = [str(SCRIPT), "--logs-dir", str(self.logs_dir), "--output", str(report)]
        with (
            mock.patch.object(mod, "analyze_all_sessions", side_effect=rotate),
            mock.patch.object(sys, "argv", argv),
            mock.patch("sys.stdout", new_callable=io.StringIO),
            mock.patch("sys.stderr", new_callable=io.StringIO),
        ):
            mod.main()

    def test_rotated_session_hard_link_is_still_protected(self) -> None:
        self.write_log([tool_call("cat /tmp/skills/web/SKILL.md")])
        original = self.log.read_bytes()
        report = self.logs_dir / "report.json"
        os.link(self.log, report)
        with self.assertRaises(SystemExit) as error:
            self.export_after_rotation(report, replace=True)
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.log.with_suffix(".jsonl.old").read_bytes(), original)

    def test_moved_session_allows_unrelated_export(self) -> None:
        self.write_log([tool_call("cat /tmp/skills/web/SKILL.md")])
        report = self.logs_dir / "report.json"
        report.write_text("stale report", encoding="utf-8")
        self.export_after_rotation(report, replace=False)
        data = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(data["by_agent"]["agent-1"], {"web": 1})

    def test_replacement_at_original_path_is_also_protected(self) -> None:
        self.write_log([tool_call("cat /tmp/skills/web/SKILL.md")])
        with self.assertRaises(SystemExit) as error:
            self.export_after_rotation(self.log, replace=True)
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.log.read_text(encoding="utf-8"), '{"type": "session"}\n')

    def assert_preserved(self, source: Path, destination: Path) -> None:
        original = source.read_bytes()
        result = self.run_cli("--output", str(destination))
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--output", result.stderr)
        self.assertNotIn("Report saved", result.stdout)

    def test_cannot_replace_config_or_session_with_no_calls(self) -> None:
        config = self.logs_dir / "openclaw.json"
        config.write_text('{"agents": {"list": []}}', encoding="utf-8")
        self.write_log(['{"type": "session"}'])
        for source in (config, self.log):
            with self.subTest(source=source):
                self.assert_preserved(source, source)

    def test_cannot_replace_session_through_hard_link(self) -> None:
        self.write_log([tool_call("cat /tmp/skills/web/SKILL.md")])
        alias = self.logs_dir / "report.json"
        os.link(self.log, alias)
        self.assert_preserved(self.log, alias)

    def test_existing_unrelated_hard_link_updates_both_names(self) -> None:
        self.write_log([tool_call("cat /tmp/skills/web/SKILL.md")])
        original = self.log.read_bytes()
        report = self.logs_dir / "report.json"
        previous = b"previous" * 500
        report.write_bytes(previous)
        alias = self.logs_dir / "latest.json"
        os.link(report, alias)
        result = self.run_cli("--output", str(alias))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report.samefile(alias))
        updated = report.read_bytes()
        self.assertEqual(alias.read_bytes(), updated)
        self.assertLess(len(updated), len(previous))
        self.assertNotIn(b"previous", updated)
        self.assertEqual(json.loads(updated)["by_agent"]["agent-1"], {"web": 1})
        self.assertEqual(self.log.read_bytes(), original)

    def test_existing_unrelated_output_is_replaced(self) -> None:
        self.write_log([tool_call("cat /tmp/skills/web/SKILL.md")])
        report = self.logs_dir / "report.json"
        report.write_text("previous" * 500, encoding="utf-8")
        result = self.run_cli("--output", str(report))
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(data["by_agent"]["agent-1"], {"web": 1})


class TestNativeSkillReads(SessionLogsTestCase):
    @staticmethod
    def event(*calls):
        content = [
            {"type": "toolCall", "name": name, "arguments": args}
            for name, args in calls
        ]
        message = {"role": "assistant", "content": content}
        return json.dumps({"timestamp": TS, "message": message})

    def test_read_and_shell_requests_share_the_same_totals(self):
        self.write_log([
            self.event(
                ("read", {"path": "/work space/skills/web-search/SKILL.md"}),
                ("read", {"path": "skills/笔记 1/SKILL.md"}),
            ),
            tool_call("cat skills/web-search/SKILL.md"),
        ])
        output = self.logs_dir / "usage.json"
        proc = self.run_cli("--mode", "all", "--output", str(output))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Total skill calls: 3", proc.stdout)
        report = json.loads(output.read_text(encoding="utf-8"))
        expected = {"web-search": 2, "笔记 1": 1}
        self.assertEqual(report["by_agent"], {"agent-1": expected})
        self.assertEqual(report["by_date"], {"2026-01-01": expected})
        session, = report["by_session"]
        self.assertEqual(session["skills"], expected)
        self.assertEqual(session["dates"], report["by_date"])
        self.assertEqual(session["calls"], 3)

    def test_only_read_requests_for_skill_entries_count(self):
        path = "skills/web/SKILL.md"
        invalid = [
            None, 5, {}, [], "", "docs/soft-skills/web/SKILL.md", "docs/SKILL.md",
            "skills/web/README.md", "skills/web/docs/SKILL.md", "skills//SKILL.md",
            "skills/../SKILL.md", "skills/./SKILL.md", "skills/*/SKILL.md",
            "skills/web/SKILL.md.bak", "skills/w\0eb/SKILL.md",
        ]
        self.write_log([
            self.event(*[("read", {"path": value}) for value in invalid]),
            self.event(
                ("write", {"path": path}), ("edit", {"path": path}),
                ("read", {"command": "cat skills/other/SKILL.md"}),
            ),
            self.event(
                ("read", {"file_path": path}),
                ("read", {"path": path, "file_path": "skills/other/SKILL.md"}),
            ),
        ])
        output = self.logs_dir / "usage.json"
        proc = self.run_cli("--mode", "all", "--output", str(output))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["by_agent"], {"agent-1": {"web": 2}})

    def make_grouped_workspace(self):
        ws = self.logs_dir / "workspace with spaces"
        for name in ("office/calendar", "office/mail", "triage", "triage/docs"):
            folder = ws / "skills" / name
            folder.mkdir(parents=True)
            (folder / "SKILL.md").touch()
        return ws

    def test_grouped_entries_share_native_and_shell_counts(self):
        ws = self.make_grouped_workspace()
        entry = ws / "skills" / "office" / "calendar" / "SKILL.md"
        self.write_log([
            json.dumps({"cwd": str(ws)}),
            self.event(
                ("read", {"path": str(entry)}),
                ("read", {"file_path": "skills/office/mail/SKILL.md"}),
                ("exec", {"command": f'cat "{entry}"'}),
                ("exec", {"command": "cat skills/office/mail/SKILL.md"}),
            ),
        ])
        output = self.logs_dir / "usage.json"
        proc = self.run_cli("--mode", "all", "--output", str(output))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(output.read_text(encoding="utf-8"))
        expected = {"calendar": 2, "mail": 2}
        self.assertEqual(report["by_agent"], {"agent-1": expected})
        self.assertEqual(report["by_date"], {"2026-01-01": expected})
        (session,) = report["by_session"]
        self.assertEqual(session["skills"], expected)
        self.assertEqual(session["calls"], 4)

    def assert_grouped_usage(self, ws, entries, expected):
        calls = []
        for entry in entries:
            path = f"skills/{entry}/SKILL.md"
            calls.extend([
                ("read", {"path": path}),
                ("exec", {"command": f"cat {path}"}),
                ("exec", {"command": f'cat "{ws / path}"'}),
            ])
        self.write_log([json.dumps({"cwd": str(ws)}), self.event(*calls)])
        output = self.logs_dir / "usage.json"
        proc = self.run_cli("--output", str(output))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["by_agent"], {"agent-1": expected})

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks required")
    def test_grouped_manifests_must_be_regular_files(self):
        ws = self.make_grouped_workspace()
        office = ws / "skills" / "office"
        (office / "SKILL.md").symlink_to("mail/SKILL.md")
        (office / "alias").mkdir()
        (office / "alias" / "SKILL.md").symlink_to("../mail/SKILL.md")
        self.assert_grouped_usage(ws, ["office/mail", "office/alias"], {"mail": 3})

    def test_grouped_reads_skip_hidden_categories_and_children(self):
        ws = self.make_grouped_workspace()
        for entry in (".office/mail", "office/.hidden"):
            directory = ws / "skills" / entry
            directory.mkdir(parents=True)
            (directory / "SKILL.md").touch()
        self.assert_grouped_usage(
            ws, [".office/mail", "office/.hidden", "office/calendar"], {"calendar": 3}
        )

    def test_grouped_reads_require_evidence_in_the_session_workspace(self):
        ws = self.make_grouped_workspace()
        paths = [
            "skills/triage/docs/SKILL.md", "skills/office/missing/SKILL.md",
            "skills/office/../SKILL.md", "skills/office/*/SKILL.md",
            "/other/skills/office/mail/SKILL.md", "skills/office/mail/SKILL.md",
        ]
        event = self.event(*[("read", {"path": path}) for path in paths])
        output = self.logs_dir / "usage.json"
        for cwd, expected in ((None, {}), (str(ws), {"agent-1": {"mail": 1}})):
            with self.subTest(cwd=cwd):
                self.write_log([json.dumps({"cwd": cwd}), event])
                proc = self.run_cli("--output", str(output))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                report = json.loads(output.read_text(encoding="utf-8"))
                self.assertEqual(report["by_agent"], expected)

    def test_grouped_shell_reads_refine_only_the_selected_entry(self):
        ws = self.make_grouped_workspace()
        self.write_log([
            json.dumps({"cwd": str(ws)}),
            tool_call("cat skills/triage/docs/SKILL.md"),
            tool_call("cat skills/office/mail/SKILL.md.bak"),
            tool_call("cat /other/skills/office/mail/SKILL.md"),
            tool_call("cat skills/office/mail/SKILL.md && echo done"),
            tool_call(f'cat skills/office/mail/SKILL.md && cat "{ws}/skills/triage/SKILL.md"'),
        ])
        output = self.logs_dir / "usage.json"
        proc = self.run_cli("--output", str(output))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["by_agent"], {"agent-1": {"triage": 2, "office": 2, "mail": 1}})


class TestWorkspaceFallback(SessionLogsTestCase):
    def test_config_is_agent_specific_and_cwd_wins(self) -> None:
        ws = self.logs_dir / "configured"
        (ws / "skills/web").mkdir(parents=True)
        (ws / "skills/LICENSE").touch()
        other = self.logs_dir / "empty"
        (other / "skills").mkdir(parents=True)
        agents = [
            {"id": "agent-1", "workspace": str(ws)},
            {"id": "agent-2", "workspace": str(other)},
        ]
        config = self.logs_dir / "openclaw.json"
        config.write_text(json.dumps({"agents": {"list": agents}}), encoding="utf-8")
        calls = [tool_call("ls /skills/web"), tool_call("cat /skills/LICENSE")]
        self.write_log(["{}", *calls])
        self.log.with_name("override.jsonl").write_text(
            "\n".join([json.dumps({"cwd": str(other)}), *calls]), encoding="utf-8"
        )
        second = self.logs_dir / "agents/agent-2/sessions/s2.jsonl"
        second.parent.mkdir(parents=True)
        second.write_bytes(self.log.read_bytes())
        output = self.logs_dir / "out.json"
        proc = self.run_cli("--output", str(output))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["by_agent"], {"agent-1": {"web": 1}})
        self.assertEqual(report["by_date"], {"2026-01-01": {"web": 1}})
        (session,) = report["by_session"]
        self.assertEqual(session["workspace"], str(ws))
        self.assertEqual(session["calls"], 1)
        self.assertEqual(session["skills"], {"web": 1})

    def test_missing_config_never_borrows_another_session_cwd(self) -> None:
        (self.logs_dir / "skills").mkdir()
        self.write_log([json.dumps({"cwd": str(self.logs_dir)})])
        self.log.with_name("later.jsonl").write_text(
            tool_call("ls /skills/web"), encoding="utf-8"
        )
        for invalid_config in (False, True):
            if invalid_config:
                (self.logs_dir / "openclaw.json").mkdir()
            proc = self.run_cli()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("web: 1", proc.stdout)


class TestSessionLogDiscovery(SessionLogsTestCase):
    def test_non_regular_entries_are_skipped(self):
        self.write_log([tool_call("cat /skills/web/SKILL.md")])
        os.mkfifo(self.log.with_name("pipe.jsonl"))
        self.log.with_name("directory.jsonl").mkdir()

        proc = self.run_cli("--mode", "date", timeout=5)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Analyzing agent 'agent-1': 1 session files", proc.stdout)
        self.assertIn("web: 1", proc.stdout)
        self.assertIn("Total skill calls: 1", proc.stdout)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX FIFO required")
    def test_fifo_openclaw_config_is_ignored_without_blocking(self):
        os.mkfifo(self.logs_dir / "openclaw.json")
        self.write_log([tool_call("cat /skills/web/SKILL.md")])

        proc = self.run_cli("--mode", "summary", timeout=5)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Warning: Ignoring non-regular config", proc.stdout)
        self.assertIn("web: 1", proc.stdout)
        self.assertIn("Total skill calls: 1", proc.stdout)

    def test_non_directory_agents_and_sessions_do_not_crash(self):
        # Case 1: sessions is a regular file for one agent while another agent is valid.
        broken_agent = self.logs_dir / "agents" / "agent-bad"
        broken_agent.mkdir(parents=True)
        (broken_agent / "sessions").write_text("not a dir", encoding="utf-8")
        self.write_log([tool_call("cat /skills/web/SKILL.md")])

        proc = self.run_cli("--mode", "summary", timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("web: 1", proc.stdout)
        self.assertIn("Total skill calls: 1", proc.stdout)

        # Case 2: agents itself is a regular file.
        import shutil

        agents_path = self.logs_dir / "agents"
        shutil.rmtree(agents_path)
        agents_path.write_text("not a dir", encoding="utf-8")

        proc = self.run_cli("--mode", "summary", timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Agents directory not found:", proc.stdout)
        self.assertIn("Total skill calls: 0", proc.stdout)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX FIFO required")
    def test_direct_fifo_session_calls_do_not_block(self):
        fifo = self.logs_dir / "direct.jsonl"
        os.mkfifo(fifo)
        cases = (
            ("get_workspace_from_session", "None"),
            ("analyze_session_file", "('unknown', {}, {})"),
        )
        for reader, expected_repr in cases:
            with self.subTest(reader=reader):
                code = (
                    "import importlib.util, sys\n"
                    "from pathlib import Path\n"
                    "spec = importlib.util.spec_from_file_location('skill_usage_fifo', sys.argv[1])\n"
                    "mod = importlib.util.module_from_spec(spec)\n"
                    "spec.loader.exec_module(mod)\n"
                    f"print(repr(mod.{reader}(Path(sys.argv[2]))))\n"
                )
                try:
                    proc = subprocess.run(
                        [sys.executable, "-c", code, str(SCRIPT), str(fifo)],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                except subprocess.TimeoutExpired:
                    self.fail(f"{reader}() blocked on FIFO session path")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), expected_repr)

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks required")
    def test_symlinks_to_regular_config_and_session_files_still_work(self):
        workspace = self.logs_dir / "ws-real"
        (workspace / "skills" / "web").mkdir(parents=True)
        real_config = self.logs_dir / "real-openclaw.json"
        real_config.write_text(
            json.dumps({"agents": {"list": [{"id": "agent-1", "workspace": str(workspace)}]}}),
            encoding="utf-8",
        )
        (self.logs_dir / "openclaw.json").symlink_to(real_config)

        real_session = self.logs_dir / "real-session.jsonl"
        real_session.write_text(
            tool_call(f"python {workspace}/skills/web/run.py") + "\n",
            encoding="utf-8",
        )
        self.log.symlink_to(real_session)

        output = self.logs_dir / "report.json"
        proc = self.run_cli("--mode", "summary", "--output", str(output), timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["workspaces"], {"agent-1": str(workspace)})
        self.assertEqual(report["by_agent"], {"agent-1": {"web": 1}})


class TestDateBuckets(SessionLogsTestCase):
    def test_report_dates_for_numeric_and_text_timestamps(self):
        midnight = 1767225600000  # 2026-01-01T00:00:00Z in milliseconds
        output = self.logs_dir / "usage.json"
        command = "cat /skills/web/SKILL.md"
        cases = (
            ("UTC midnight on a western host", "PST8", (TS, midnight), "2026-01-01"),
            ("UTC day end on an eastern host", "JST-9", (midnight - 1,), "2025-12-31"),
            ("UTC host", "UTC0", (TS, midnight), "2026-01-01"),
            ("fractional milliseconds", "PST8", (midnight + 0.5,), "2026-01-01"),
            ("UTC midday", "PST8", (midnight + 43200000,), "2026-01-01"),
            ("ISO offset date", "UTC0", ("2026-01-01T00:30:00+09:00",), "2026-01-01"),
            ("naive ISO date", "PST8", ("2026-01-01T00:30:00",), "2026-01-01"),
            ("invalid date", "UTC0", ("invalid",), "unknown"),
            ("missing event date", "PST8", (midnight, None), "2026-01-01"),
            ("negative epoch", "JST-9", (-1,), "1969-12-31"),
        )
        for label, zone, timestamps, date in cases:
            with self.subTest(case=label), mock.patch.dict("os.environ", {"TZ": zone}):
                self.write_log([tool_call(command, ts) for ts in timestamps])
                proc = self.run_cli("--mode", "date", "--output", str(output))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stderr, "")
                report = json.loads(output.read_text(encoding="utf-8"))
                expected = {date: {"web": len(timestamps)}}
                self.assertEqual(report["by_date"], expected)
                self.assertEqual(report["by_session"][0]["dates"], expected)
                self.assertIn(f"Total skill calls: {len(timestamps)}", proc.stdout)

    def test_mixed_dates_and_zero_are_stable_across_time_zones(self):
        command = "cat /skills/web/SKILL.md"
        self.write_log([
            tool_call(command, 1767225600000),
            tool_call(command, "2026-01-01T00:30:00+09:00"),
            tool_call(command, 0),
        ])
        second = self.log.with_name("s2.jsonl")
        second.write_text(
            tool_call(command, "2025-12-31T23:30:00-08:00") + "\n",
            encoding="utf-8",
        )
        output = self.logs_dir / "usage.json"
        expected_by_session = [
            {"1970-01-01": {"web": 1}, "2026-01-01": {"web": 2}},
            {"2025-12-31": {"web": 1}},
        ]
        expected_by_date = {
            day: counts for dates in expected_by_session for day, counts in dates.items()
        }
        for zone in ("UTC0", "PST8", "JST-9"):
            with self.subTest(zone=zone), mock.patch.dict("os.environ", {"TZ": zone}):
                proc = self.run_cli("--mode", "date", "--output", str(output))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("Total skill calls: 4", proc.stdout)
                report = json.loads(output.read_text(encoding="utf-8"))
                self.assertEqual(report["by_date"], expected_by_date)
                self.assertCountEqual(
                    [(session["calls"], session["dates"]) for session in report["by_session"]],
                    list(zip((3, 1), expected_by_session)),
                )

    def test_boolean_timestamps_are_rejected_and_ignored(self):
        spec = importlib.util.spec_from_file_location("skill_usage_session", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.parse_timestamp(True), "unknown")
        self.assertEqual(mod.parse_timestamp(False), "unknown")
        self.assertEqual(mod.parse_timestamp(0), "1970-01-01")
        self.assertEqual(mod.parse_timestamp(0.0), "1970-01-01")

        command = "cat /skills/web/SKILL.md"
        output = self.logs_dir / "usage.json"
        midnight = 1767225600000
        cli_cases = (
            ("boolean true standalone", (True,), "unknown"),
            ("boolean false standalone", (False,), "unknown"),
            ("boolean timestamps after valid date", (midnight, True, False), "2026-01-01"),
        )
        for label, timestamps, expected_date in cli_cases:
            with self.subTest(case=label), mock.patch.dict("os.environ", {"TZ": "UTC0"}):
                self.write_log([tool_call(command, ts) for ts in timestamps])
                proc = self.run_cli("--mode", "date", "--output", str(output))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stderr, "")
                report = json.loads(output.read_text(encoding="utf-8"))
                expected = {expected_date: {"web": len(timestamps)}}
                self.assertEqual(report["by_date"], expected)
                self.assertEqual(report["by_session"][0]["dates"], expected)


class TestLogDecoding(SessionLogsTestCase):
    @mock.patch.dict("os.environ", PYTHONINTMAXSTRDIGITS="4300")
    def test_json_decoder_limits_do_not_hide_valid_calls(self) -> None:
        cases = {
            "integer": '{"n":' + "9" * 4301 + "}",
            "nesting": "[" * 2000 + "]" * 2000,
        }
        for case, line in cases.items():
            with self.subTest(case=case):
                output = self.logs_dir / f"usage-{case}.json"
                self.write_log(
                    [
                        tool_call("cat /skills/alpha/SKILL.md"),
                        line,
                        tool_call("cat /skills/beta/SKILL.md"),
                    ]
                )
                proc = self.run_cli("--mode", "all", "--output", str(output))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stderr, "")
                self.assertIn("Total skill calls: 2", proc.stdout)
                report = json.loads(output.read_text(encoding="utf-8"))
                counts = {"alpha": 1, "beta": 1}
                self.assertEqual(report["by_agent"], {"agent-1": counts})
                self.assertEqual(report["by_date"], {"2026-01-01": counts})
                self.assertEqual(len(report["by_session"]), 1)
                self.assertEqual(report["by_session"][0]["skills"], counts)

    def test_non_utf8_records_are_skipped(self):
        workspace = self.logs_dir / "workspace-é"
        (workspace / "skills" / "web").mkdir(parents=True)
        header = json.dumps({"cwd": str(workspace)}, ensure_ascii=False).encode("utf-8")
        call = tool_call(f"cat {workspace}/skills/web/SKILL.md").encode("utf-8")
        corrupt = call.replace(b"cat", b"cat\xff")
        output = self.logs_dir / "usage.json"
        for bad_line in (b"\xff\xfe", corrupt, b"\xe2\x82"):
            for position in range(3):
                with self.subTest(bad_line=bad_line, position=position):
                    lines = [call, call]
                    lines.insert(position, bad_line)
                    self.log.write_bytes(b"\n".join([header, *lines]))
                    proc = self.run_cli("--mode", "all", "--output", str(output))
                    self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
                    self.assertEqual(proc.stderr, "")
                    self.assertNotIn("Error reading", proc.stdout)
                    self.assertIn("Total skill calls: 2", proc.stdout)
                    report = json.loads(output.read_text(encoding="utf-8"))
                    self.assertEqual(report["workspaces"], {"agent-1": str(workspace)})
                    self.assertEqual(report["by_agent"], {"agent-1": {"web": 2}})
                    self.assertEqual(report["by_date"], {"2026-01-01": {"web": 2}})
                    self.assertEqual(len(report["by_session"]), 1)
                    self.assertEqual(report["by_session"][0]["skills"], {"web": 2})
                    self.assertEqual(report["by_session"][0]["calls"], 2)

    def test_non_utf8_header_keeps_later_calls(self):
        call = tool_call("cat /skills/web/SKILL.md").encode("utf-8")
        self.log.write_bytes(b'{"cwd":"/bad\xff"}\n' + call + b"\n" + call)
        proc = self.run_cli("--mode", "all")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertNotIn("Error reading", proc.stdout)
        self.assertIn("web: 2", proc.stdout)
        self.assertIn("Total skill calls: 2", proc.stdout)


class TestNonStringCommand(SessionLogsTestCase):
    def test_skill_path_discovery_failure_does_not_abort(self):
        self.write_log(
            [
                json.dumps({"cwd": "/stale/workspace"}),
                tool_call("python /skills/foo/run.py"),
                tool_call("python /skills/bar/run.py"),
            ]
        )

        sys.path.insert(0, str(SCRIPT.parent))
        try:
            import skill_usage_from_session_logs as skill_usage

            with mock.patch.object(
                skill_usage, "get_skill_paths", side_effect=RuntimeError("stale workspace")
            ):
                workspace, by_skill, _ = skill_usage.analyze_session_file(self.log)
        finally:
            sys.path.pop(0)
            sys.modules.pop("skill_usage_from_session_logs", None)

        self.assertEqual(workspace, "/stale/workspace")
        self.assertEqual(by_skill, {"foo": 1, "bar": 1})

    def test_string_header_workspace_is_retained(self) -> None:
        workspace = self.logs_dir / "workspace with spaces"
        (workspace / "skills" / "foo").mkdir(parents=True)
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                tool_call(f"python {workspace}/skills/foo/run.py"),
            ]
        )
        proc = self.run_cli("--mode", "summary")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn(str(workspace), proc.stdout)
        self.assertIn("foo: 1", proc.stdout)
        self.assertIn("Total skill calls: 1", proc.stdout)

    def test_non_string_header_workspace_does_not_abort(self) -> None:
        for cwd in (["bad"], {"path": "bad"}, 7):
            with self.subTest(cwd=cwd):
                self.write_log(
                    [
                        json.dumps({"cwd": cwd}),
                        tool_call("python /skills/foo/run.py"),
                        tool_call("python /skills/bar/run.py"),
                    ]
                )
                proc = self.run_cli("--mode", "summary")
                self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
                self.assertIn("foo: 1", proc.stdout)
                self.assertIn("bar: 1", proc.stdout)
                self.assertIn("Total skill calls: 2", proc.stdout)

    def test_later_valid_call_is_still_counted(self):
        self.write_log(
            [
                tool_call("python /skills/foo/run.py"),
                tool_call(["bad"]),
                tool_call({"nested": "bad"}),
                tool_call(7),
                tool_call("python /skills/bar/run.py"),
            ]
        )
        proc = self.run_cli("--mode", "summary")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("foo: 1", proc.stdout)
        self.assertIn("bar: 1", proc.stdout)
        self.assertIn("Total skill calls: 2", proc.stdout)

    def test_inaccessible_workspace_does_not_abort(self):
        workspace = self.logs_dir / "workspace"
        skills_dir = workspace / "skills"
        skills_dir.mkdir(parents=True)
        skills_dir.chmod(0)
        self.addCleanup(lambda: skills_dir.chmod(0o755))
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                tool_call("python /skills/foo/run.py"),
                tool_call("python /skills/bar/run.py"),
            ]
        )

        proc = self.run_cli("--mode", "summary")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("foo: 1", proc.stdout)
        self.assertIn("bar: 1", proc.stdout)
        self.assertIn("Total skill calls: 2", proc.stdout)


class TestFooterTotal(SessionLogsTestCase):
    def test_total_is_reported_in_date_and_session_modes(self):
        self.write_log(
            [
                tool_call("python /skills/foo/run.py"),
                tool_call("python /skills/bar/run.py"),
            ]
        )
        for mode in ("date", "session"):
            proc = self.run_cli("--mode", mode)
            self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
            self.assertIn("Total skill calls: 2", proc.stdout, mode)


class TestPrefixedSkillAttribution(SessionLogsTestCase):
    """A skill whose path is a prefix of another skill's path must not
    swallow that skill's calls.

    ``find_skill_in_command`` matched ``skill_path in command``, so
    ``/ws/skills/web`` matched inside ``/ws/skills/web-search/run.py`` and
    the call went to whichever skill the dict happened to iterate first.
    """

    def import_script(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import skill_usage_from_session_logs as skill_usage

        return skill_usage

    def release_script(self):
        sys.path.pop(0)
        sys.modules.pop("skill_usage_from_session_logs", None)

    def test_prefixed_skill_path_is_not_misattributed(self):
        skill_usage = self.import_script()
        try:
            paths = {"web": "/ws/skills/web", "web-search": "/ws/skills/web-search"}
            # The shorter skill first: the dict order that misattributed on
            # unchanged main. Dict insertion order is guaranteed, so this
            # red is deterministic.
            self.assertEqual(
                skill_usage.find_skill_in_command(
                    "python /ws/skills/web-search/run.py", paths
                ),
                "web-search",
            )
            # And readdir order must not decide the attribution either way.
            flipped = {
                "web-search": "/ws/skills/web-search",
                "web": "/ws/skills/web",
            }
            self.assertEqual(
                skill_usage.find_skill_in_command(
                    "python /ws/skills/web-search/run.py", flipped
                ),
                "web-search",
            )
        finally:
            self.release_script()

    def test_prefix_skill_still_counts_its_own_references(self):
        skill_usage = self.import_script()
        try:
            paths = {"web": "/ws/skills/web", "web-search": "/ws/skills/web-search"}
            # The boundary check must not over-narrow: every reference shape
            # the substring loop accepted still counts - a file inside, a
            # trailing slash, the command ending on the bare directory, and
            # a shell-quoted directory.
            for command in (
                "python /ws/skills/web/run.py",
                "ls /ws/skills/web/",
                "ls /ws/skills/web",
                'rm -rf "/ws/skills/web"',
            ):
                with self.subTest(command=command):
                    self.assertEqual(
                        skill_usage.find_skill_in_command(command, paths),
                        "web",
                    )
        finally:
            self.release_script()

    def test_pipeline_attributes_each_call_to_the_referenced_skill(self):
        workspace = self.logs_dir / "ws"
        (workspace / "skills" / "web").mkdir(parents=True)
        (workspace / "skills" / "web-search").mkdir(parents=True)
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                tool_call(f"python {workspace}/skills/web-search/run.py"),
                tool_call(f"python {workspace}/skills/web/run.py"),
            ]
        )
        skill_usage = self.import_script()
        try:
            # The shorter skill first: the readdir order that misattributed
            # on unchanged main. Each call must land on the skill the
            # command actually references.
            ordered = {
                "web": str(workspace / "skills" / "web"),
                "web-search": str(workspace / "skills" / "web-search"),
            }
            with mock.patch.object(
                skill_usage, "get_skill_paths", return_value=ordered
            ):
                _, by_skill, _ = skill_usage.analyze_session_file(self.log)
        finally:
            self.release_script()
        self.assertEqual(by_skill, {"web": 1, "web-search": 1})

    def test_cli_attributes_prefixed_skills_end_to_end(self):
        workspace = self.logs_dir / "ws"
        (workspace / "skills" / "web").mkdir(parents=True)
        (workspace / "skills" / "web-search").mkdir(parents=True)
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                tool_call(f"python {workspace}/skills/web-search/run.py"),
            ]
        )
        proc = self.run_cli("--mode", "summary")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("web-search: 1", proc.stdout)
        self.assertNotIn("web: 1", proc.stdout)

    def test_shell_operator_boundaries_still_count(self):
        skill_usage = self.import_script()
        try:
            paths = {"web": "/ws/skills/web", "web-search": "/ws/skills/web-search"}
            # Grouping and redirection operators are shell syntax, not name
            # content: unchanged main counted these references, so the
            # boundary check must keep counting them.
            for command in (
                "(cd /ws/skills/web)",            # subshell, no trailing slash
                "ls /ws/skills/web>listing.txt",  # redirection, no space
                "run</ws/skills/web/input.txt",   # input redirect, no space
                "(/ws/skills/web/run.py)",        # path right after the paren
            ):
                with self.subTest(command=command):
                    self.assertEqual(
                        skill_usage.find_skill_in_command(command, paths),
                        "web",
                    )
        finally:
            self.release_script()

    def test_cli_counts_subshell_and_redirection_references(self):
        workspace = self.logs_dir / "ws"
        (workspace / "skills" / "web").mkdir(parents=True)
        (workspace / "skills" / "web-search").mkdir(parents=True)
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                tool_call(f"(cd {workspace}/skills/web)"),
                tool_call(f"ls {workspace}/skills/web>listing.txt"),
            ]
        )
        proc = self.run_cli("--mode", "summary")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("web: 2", proc.stdout)
        self.assertIn("Total skill calls: 2", proc.stdout)
        # Operator-adjacent references belong to the skill actually named,
        # never to its longer neighbour.
        self.assertNotIn("web-search:", proc.stdout)

    def test_fallback_ignores_metadata_globs_and_navigation(self):
        skill_usage = self.import_script()
        try:
            # Discovery found nothing, so every one of these goes through the
            # text fallback -- which is where main counted them as skills.
            for command in (
                "cat /ws/skills/skillfs-views.toml",
                "ls /ws/skills/*",
                "ls /ws/skills/..",
                "ls /ws/skills/.",
                "grep -r web /ws/skills/[a-z]*",
            ):
                with self.subTest(command=command):
                    self.assertIsNone(skill_usage.find_skill_in_command(command, None))
                    self.assertIsNone(
                        skill_usage.extract_skill_from_command_direct(command)
                    )
        finally:
            self.release_script()

    def test_fallback_still_counts_a_bare_skill_directory(self):
        skill_usage = self.import_script()
        try:
            # The case this branch exists for: no trailing slash, nothing after
            # the directory name.
            for command in ("ls /ws/skills/web", "cd /ws/skills/web"):
                with self.subTest(command=command):
                    self.assertEqual(
                        skill_usage.find_skill_in_command(command, None), "web"
                    )
                    self.assertEqual(
                        skill_usage.extract_skill_from_command_direct(command), "web"
                    )
        finally:
            self.release_script()

    def test_fallback_keeps_scanning_past_a_rejected_component(self):
        skill_usage = self.import_script()
        try:
            # Rejecting a component must not abandon the rest of the command: the
            # first match here is a glob, the real skill is behind it.
            self.assertEqual(
                skill_usage.find_skill_in_command(
                    "cat /ws/skills/*.toml && ls /ws/skills/web", None
                ),
                "web",
            )
        finally:
            self.release_script()

    def test_cli_does_not_invent_skills_for_inspection_commands(self):
        workspace = self.logs_dir / "ws"
        (workspace / "skills" / "web").mkdir(parents=True)
        (workspace / "skills" / "skillfs-views.toml").write_text("{}", encoding="utf-8")
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                tool_call(f"cat {workspace}/skills/skillfs-views.toml"),
                tool_call(f"ls {workspace}/skills/*"),
                tool_call(f"ls {workspace}/skills/.."),
                tool_call(f"python {workspace}/skills/web/run.py"),
            ]
        )
        proc = self.run_cli("--mode", "summary")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("web: 1", proc.stdout)
        self.assertIn("Total skill calls: 1", proc.stdout)
        self.assertNotIn("skillfs-views", proc.stdout)

    def test_relative_skill_root_is_not_a_directory_suffix(self) -> None:
        document = "docs/soft-skills/communication/README.md"
        self.write_log(
            [
                tool_call(f"cat {document}"),
                tool_call("cat docs/tags=skills/notes/index.md"),
                tool_call(f"cat {document} 'skills/triage/SKILL.md'"),
                tool_call("grep --file=skills/triage/patterns.txt notes.txt"),
                tool_call("skills/triage/run.sh"),
            ]
        )
        output = self.logs_dir / "report.json"
        proc = self.run_cli("--output", str(output))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["by_agent"], {"agent-1": {"triage": 3}})

    def test_fallback_does_not_count_extensionless_files(self):
        workspace = self.logs_dir / "ws"
        (workspace / "skills" / "web").mkdir(parents=True)
        (workspace / "skills" / "LICENSE").write_text("x", encoding="utf-8")
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                tool_call(f"cat {workspace}/skills/LICENSE"),
                tool_call(f"python {workspace}/skills/web/run.py"),
            ]
        )
        proc = self.run_cli("--mode", "summary")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("web: 1", proc.stdout)
        self.assertIn("Total skill calls: 1", proc.stdout)
        self.assertNotIn("LICENSE", proc.stdout)

    def test_fallback_keeps_dotted_skill_directories(self):
        # A relative reference never matches the absolute path discovery
        # returns, so it always reaches the fallback -- and a dot is not proof
        # that the component is a file.
        workspace = self.logs_dir / "ws"
        (workspace / "skills" / "web.v2").mkdir(parents=True)
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                tool_call("python skills/web.v2/run.py"),
            ]
        )
        proc = self.run_cli("--mode", "summary")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("web.v2: 1", proc.stdout)

        skill_usage = self.import_script()
        try:
            paths = {"web.v2": str(workspace / "skills" / "web.v2")}
            # The absolute form still counts with discovery ...
            self.assertEqual(
                skill_usage.find_skill_in_command(
                    "python /ws/skills/web.v2/run.py", paths
                ),
                "web.v2",
            )
            # ... and with the workspace gone, when discovery returns nothing.
            self.assertEqual(
                skill_usage.extract_skill_from_command_direct(
                    "python /ws/skills/web.v2/run.py"
                ),
                "web.v2",
            )
        finally:
            self.release_script()

    def test_directory_reference_wins_over_a_bare_file_reference(self):
        skill_usage = self.import_script()
        try:
            # Discovery unavailable: the trailing slash is the only signal left,
            # and the base extractor attributed this command to web.
            self.assertEqual(
                skill_usage.find_skill_in_command(
                    "cat /ws/skills/LICENSE && python /ws/skills/web/run.py", None
                ),
                "web",
            )
            # With discovery the bare file is recognised as a file.
            self.assertIsNone(
                skill_usage.find_skill_in_command(
                    "cat /ws/skills/LICENSE", {"web": "/ws/skills/web"}
                )
            )
        finally:
            self.release_script()
    def test_files_only_workspace_does_not_invent_a_skill(self):
        # Discovery answers, and the answer is "no skill directories".  That is
        # not the same as "discovery failed": the degraded shape test must not
        # run, or every ordinary file read under a skills/ tree becomes a call.
        workspace = self.logs_dir / "ws"
        (workspace / "skills").mkdir(parents=True)
        (workspace / "skills" / "LICENSE").write_text("x", encoding="utf-8")
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                tool_call(f"cat {workspace}/skills/LICENSE"),
            ]
        )
        proc = self.run_cli("--mode", "summary")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("Total skill calls: 0", proc.stdout)
        self.assertNotIn("LICENSE", proc.stdout)

        skill_usage = self.import_script()
        try:
            # Answered-and-empty rejects the bare name ...
            self.assertIsNone(
                skill_usage.find_skill_in_command("cat /ws/skills/LICENSE", {})
            )
            # ... while an unusable workspace still gets the bare-directory
            # support this branch exists for.
            self.assertEqual(
                skill_usage.find_skill_in_command("ls /ws/skills/web", None), "web"
            )
        finally:
            self.release_script()

    def test_cli_counts_bare_references_when_discovery_is_unavailable(self) -> None:
        workspace = self.logs_dir / "ws"
        commands = (
            f"ls {workspace}/skills/web",
            f"cd {workspace}/skills/web",
            f"(cd {workspace}/skills/web)",
            f"ls {workspace}/skills/web>listing.txt",
        )
        self.write_log([json.dumps({"cwd": str(workspace)}), *(tool_call(cmd) for cmd in commands)])
        output = self.logs_dir / "report.json"
        for state in ("missing workspace", "missing skills", "skills is a file"):
            with self.subTest(state=state):
                if state == "missing skills":
                    workspace.mkdir()
                elif state == "skills is a file":
                    (workspace / "skills").write_text("not a directory", encoding="utf-8")
                proc = self.run_cli("--mode", "all", "--output", str(output))
                self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
                self.assertIn("web: 4", proc.stdout)
                self.assertIn("Total skill calls: 4", proc.stdout)
                report = json.loads(output.read_text(encoding="utf-8"))
                self.assertEqual(report["by_agent"], {"agent-1": {"web": 4}})
                self.assertEqual(report["by_date"], {"2026-01-01": {"web": 4}})
                self.assertEqual(report["by_session"][0]["skills"], {"web": 4})

    def test_discovery_errors_preserve_bare_references(self) -> None:
        workspace = self.logs_dir / "ws"
        (workspace / "skills" / "web").mkdir(parents=True)
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                tool_call(f"ls {workspace}/skills/web"),
                tool_call(f"cd {workspace}/skills/web"),
                tool_call(f"(cd {workspace}/skills/web)"),
                tool_call(f"ls {workspace}/skills/web>listing.txt"),
            ]
        )
        skill_usage = self.import_script()
        try:
            # Mock the filesystem operation, not discovery's return value, so
            # the real discovery-to-parser contract is exercised even as root.
            for operation in ("scandir", "is_dir"):
                with self.subTest(operation=operation), mock.patch.object(
                    os, "scandir"
                ) as scan:
                    error = PermissionError("unreadable skills")
                    if operation == "scandir":
                        scan.side_effect = error
                    else:
                        entry = mock.Mock()
                        entry.is_symlink.return_value = False
                        entry.is_dir.side_effect = error
                        scan.return_value.__enter__.return_value = [entry]
                    self.assertIsNone(skill_usage.get_skill_paths(str(workspace)))
                    found_workspace, by_skill, by_date = skill_usage.analyze_session_file(self.log)
                    self.assertEqual(found_workspace, str(workspace))
                    self.assertEqual(by_skill, {"web": 4})
                    self.assertEqual(by_date, {"2026-01-01": {"web": 4}})
        finally:
            self.release_script()

    def test_readable_empty_skills_directory_rejects_bare_references(self) -> None:
        workspace = self.logs_dir / "ws"
        (workspace / "skills").mkdir(parents=True)
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                tool_call(f"ls {workspace}/skills/web"),
            ]
        )
        skill_usage = self.import_script()
        try:
            self.assertEqual(skill_usage.get_skill_paths(str(workspace)), {})
        finally:
            self.release_script()
        proc = self.run_cli("--mode", "summary")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("Total skill calls: 0", proc.stdout)
        self.assertNotIn("web:", proc.stdout)


class TestCatalogScanAvoidance(SessionLogsTestCase):
    """Ordinary shell commands must not scan every installed skill."""

    def import_script(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import skill_usage_from_session_logs as skill_usage

        return skill_usage

    def release_script(self):
        sys.path.pop(0)
        sys.modules.pop("skill_usage_from_session_logs", None)

    def make_workspace(self):
        workspace = self.logs_dir / "ws"
        (workspace / "skills" / "web").mkdir(parents=True)
        (workspace / "skills" / "web-search").mkdir(parents=True)
        return workspace

    def test_unrelated_commands_make_no_reference_scans(self):
        workspace = self.make_workspace()
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                *[
                    tool_call(command)
                    for command in (
                        "git status",
                        "pwd",
                        "python -V",
                        "ls docs",
                        "cat docs/skill-notes.md",
                    )
                ],
            ]
        )
        skill_usage = self.import_script()
        try:
            with mock.patch.object(
                skill_usage, "_references_path", wraps=skill_usage._references_path
            ) as references_path:
                _, by_skill, _ = skill_usage.analyze_session_file(self.log)
            self.assertEqual(by_skill, {})
            self.assertEqual(references_path.call_count, 0)
        finally:
            self.release_script()

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks required")
    def test_discovery_keeps_link_names_and_ignores_unusable_links(self):
        workspace = self.make_workspace()
        root = workspace / "skills"
        (root / "alias").symlink_to("web")
        (root / "missing").symlink_to("absent")
        (root / "loop").symlink_to("loop")
        (root / "LICENSE").write_text("notice", encoding="utf-8")
        usage = self.import_script()
        try:
            self.assertEqual(
                usage.get_skill_paths(str(workspace)),
                {name: str(root / name) for name in ("web", "web-search", "alias")},
            )
        finally:
            self.release_script()

    def test_plain_commands_and_native_reads_skip_directory_discovery(self):
        workspace = self.make_workspace()
        native = {
            "type": "toolCall",
            "name": "read",
            "arguments": {"path": "skills/web/SKILL.md"},
        }
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                tool_call("pwd"),
                json.dumps({"timestamp": TS, "message": {"content": [native]}}),
                tool_call("git status"),
            ]
        )
        usage = self.import_script()
        try:
            with mock.patch.object(
                usage, "get_skill_paths", wraps=usage.get_skill_paths
            ) as discover, mock.patch.object(
                usage, "_sorted_skill_paths", wraps=usage._sorted_skill_paths
            ) as order:
                cwd, counts, dates = usage.analyze_session_file(self.log)
            self.assertEqual(cwd, str(workspace))
            self.assertEqual(counts, {"web": 1})
            self.assertEqual(dates, {"2026-01-01": {"web": 1}})
            discover.assert_not_called()
            order.assert_not_called()
        finally:
            self.release_script()

    def test_catalog_is_loaded_once_per_session_even_if_unavailable(self):
        workspace = self.make_workspace()
        self.write_log(
            [
                tool_call("pwd"),
                tool_call("ls skills/web"),
                tool_call("cd skills/web"),
            ]
        )
        usage = self.import_script()
        try:
            # An empty directory and unavailable discovery have different
            # bare-name semantics. Neither result may leak to the next run.
            with mock.patch.object(
                usage, "get_skill_paths", side_effect=[{}, None, RuntimeError("stale")]
            ) as discover:
                for expected in ({}, {"web": 2}, {"web": 2}):
                    _, counts, _ = usage.analyze_session_file(self.log, str(workspace))
                    self.assertEqual(counts, expected)
            self.assertEqual(discover.call_args_list, [mock.call(str(workspace))] * 3)
        finally:
            self.release_script()

    def test_skill_commands_check_only_named_paths(self) -> None:
        paths = {f"topic-{i:04}": f"/ws/skills/topic-{i:04}" for i in range(200)}
        self.write_log(
            [
                tool_call("cat skills/topic-0199/SKILL.md"),
                tool_call("cat /ws/skills/topic-0198/SKILL.md"),
                tool_call("cat skills/uninstalled/SKILL.md"),
            ]
        )
        usage = self.import_script()
        try:
            with (
                mock.patch.object(usage, "get_skill_paths", return_value=paths),
                mock.patch.object(
                    usage, "_references_path", wraps=usage._references_path
                ) as check,
            ):
                _, counts, _ = usage.analyze_session_file(self.log, "/ws")
            self.assertEqual(
                counts, {"topic-0199": 1, "topic-0198": 1, "uninstalled": 1}
            )
            self.assertLessEqual(check.call_count, 2)
        finally:
            self.release_script()

    def test_candidate_paths_preserve_full_path_priority(self) -> None:
        paths = {
            "web": "/ws/skills/web",
            "web tools": "/ws/skills/web tools",
            "foo": "/ws/skills/foo",
            "bar": "/ws/skills/bar",
            "other": r"C:\ws\skills\other",
        }
        self.write_log(
            [
                tool_call('cat skills/first/run "/ws/skills/web tools/run"'),
                tool_call("ls /ws/skills/foo && ls /ws/skills/bar"),
                tool_call(r"cat skills/first/run && cd C:\ws\skills\other"),
                tool_call("cat skills/first/run && ls /ws/skills/website"),
            ]
        )
        usage = self.import_script()
        try:
            with mock.patch.object(usage, "get_skill_paths", return_value=paths):
                _, counts, _ = usage.analyze_session_file(self.log, "/ws")
            self.assertEqual(counts, {"web tools": 1, "bar": 1, "other": 1, "first": 1})
        finally:
            self.release_script()

    def test_mixed_session_sorts_only_competing_paths(self):
        workspace = self.make_workspace()
        skill_root = workspace / "skills"
        web = (skill_root / "web" / "run.py").as_posix()
        web_search = (skill_root / "web-search" / "run.py").as_posix()
        web_dir = (skill_root / "web").as_posix()
        self.write_log(
            [
                json.dumps({"cwd": str(workspace)}),
                *[
                    tool_call(command)
                    for command in ("git status", "pwd", "python -V", "ls docs")
                ]
                * 5,
                tool_call(f"python {web}"),
                tool_call(f"python {web_search}"),
                # Both paths are named; the most specific skill must still win.
                tool_call(f"python {web_search} && cd {web_dir}"),
            ]
        )
        skill_usage = self.import_script()
        try:
            paths = {
                "web": (skill_root / "web").as_posix(),
                "web-search": (skill_root / "web-search").as_posix(),
            }
            with mock.patch.object(
                skill_usage, "get_skill_paths", return_value=paths
            ), mock.patch.object(
                skill_usage,
                "_sorted_skill_paths",
                wraps=skill_usage._sorted_skill_paths,
            ) as sorted_paths, mock.patch.object(
                skill_usage, "_references_path", wraps=skill_usage._references_path
            ) as references_path:
                _, by_skill, _ = skill_usage.analyze_session_file(self.log)
            self.assertEqual(by_skill, {"web": 1, "web-search": 2})
            self.assertEqual(sorted_paths.call_count, 1)
            # Each command checks its best candidate first. The unrelated
            # commands never touch the catalog.
            self.assertEqual(references_path.call_count, 3)
        finally:
            self.release_script()


class TestConfigWorkspaces(SessionLogsTestCase):
    def test_invalid_agent_records_do_not_hide_valid_workspaces(self):
        config = self.logs_dir / "openclaw.json"
        output = self.logs_dir / "usage.json"
        agents = [
            {"id": "first", "workspace": "/work/first"},
            {"id": "agent-1", "workspace": ["not a path"]},
            None,
            {"id": ["not an id"], "workspace": "/ignored"},
            {"id": "last", "workspace": "/work/last"},
        ]
        config.write_text(json.dumps({"agents": {"list": agents}}), encoding="utf-8")
        self.write_log([json.dumps({"cwd": "/from-session"})])

        proc = self.run_cli("--output", str(output))

        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(
            report["workspaces"],
            {"first": "/work/first", "agent-1": "/from-session", "last": "/work/last"},
        )


class TestUtf8JsonBoundaries(SessionLogsTestCase):
    """JSON config and report files must be UTF-8 regardless of locale."""

    def run_cli_bounded(self, *args, timeout=60):
        environment = {
            **os.environ,
            "PYTHONUTF8": "0",
            "PYTHONIOENCODING": "utf-8",
            "LC_ALL": "C",
            "PYTHONCOERCECLOCALE": "0",
        }
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--logs-dir", str(self.logs_dir), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=environment,
            timeout=timeout,
        )

    def test_utf8_config_workspace_is_preserved(self):
        workspace = "/fixtures/workspace-\u20ac"
        config = self.logs_dir / "openclaw.json"
        config.write_text(
            json.dumps(
                {"agents": {"list": [{"id": "agent-1", "workspace": workspace}]}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.write_log([tool_call("python /skills/web/run.py")])
        output = self.logs_dir / "report.json"

        proc = self.run_cli_bounded("--mode", "summary", "--output", str(output))

        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["workspaces"], {"agent-1": workspace})
        self.assertIn(workspace.encode("utf-8"), output.read_bytes())

    def test_utf8_session_workspace_writes_a_complete_report(self):
        workspace = "/fixtures/workspace-\U0001f9ea"
        self.write_log([json.dumps({"cwd": workspace}, ensure_ascii=False)])
        output = self.logs_dir / "report.json"

        proc = self.run_cli_bounded("--mode", "summary", "--output", str(output))

        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["workspaces"], {"agent-1": workspace})
        self.assertIn(workspace.encode("utf-8"), output.read_bytes())


if __name__ == "__main__":
    unittest.main(verbosity=2)
