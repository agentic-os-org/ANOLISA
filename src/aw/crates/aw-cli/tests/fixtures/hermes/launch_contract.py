"""Validate Hermes launch identity before registering native hooks or readiness."""

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


class LaunchTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(dir=os.environ["AW_TEST_OUTPUT"])
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "launch.json"
        self.ready = self.root / "ready.json"
        self.data = {
            "schema": "aw-hermes/v1alpha1", "binary": "/bin/true",
            "binding": str(self.root / "binding"), "profile": str(self.root),
            "cwd": str(Path.cwd()), "ready_path": str(self.ready),
            "hooks": [{"event": "tool.before", "step": "test", "on_error": "block", "timeout": 1}],
            "token": "test-token", "revision": "a" * 40,
        }
        source = Path(__file__).resolve().parents[5] / "crates/aw-adapter/native/hermes/__init__.py"
        spec = importlib.util.spec_from_file_location("aw_hermes_launch", source)
        self.plugin = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.plugin
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(self.plugin)
        self.version = SimpleNamespace(commit=None)
        shell = ModuleType("agent.shell_hooks")
        shell.ShellHookSpec = lambda **kwargs: SimpleNamespace(**kwargs)
        shell._make_callback = lambda spec: spec
        version = ModuleType("hermes_cli.version_info")
        version.get_version_info = lambda: self.version
        constants = ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: self.root
        version.__file__ = str(self.root / "checkout/hermes_cli/version_info.py")
        (self.root / "checkout/.git").mkdir(parents=True)
        cli = ModuleType("hermes_cli")
        cli.version_info = version
        modules = patch.dict(sys.modules, {"hermes_cli": cli,
            "agent.shell_hooks": shell, "hermes_cli.version_info": version,
            "hermes_constants": constants,
            "_aw_hermes_session": SimpleNamespace(launch_path=str(self.path)),
        })
        modules.start()
        self.addCleanup(modules.stop)
        self.hooks = []
        self.context = SimpleNamespace(register_hook=lambda *args: self.hooks.append(args))

    def test_report_replacement_keeps_local_faults_on_the_selected_call(self):
        hook = {"event": "tool.after", "step": "check", "replace_result": True, "on_error": "report", "timeout": 1,
                "step_tools": ["native:hermes:terminal"]}
        callback = self.plugin._replacement_callback(self.data, hook)
        replies = [OSError(), SimpleNamespace(returncode=1), SimpleNamespace(returncode=0, stdout=b"{}"),
                   SimpleNamespace(returncode=0, stdout=b'{"aw_replacement":"checked"}')]
        with patch.object(self.plugin.subprocess, "run", side_effect=replies):
            self.assertEqual(callback("terminal", result="original"), "AW result withheld")
            self.assertIsNone(callback("read_file", result="unrelated"))
            self.assertIsNone(callback("terminal", result="observed"))
            self.assertEqual(callback("terminal", result="next"), "checked")

    def test_output_only_large_input_preserves_small_output_and_optional_fallback(self):
        from aw_hermes_launch import aw_result

        args = {"content": "x" * (1024 * 1024)}
        original = "one file written"
        payload = {"tool_name": "write_file", "tool_input": args, "extra": {"result": original, "args": args}}
        for mode in ("best_effort", "enforce"):
            hook = {"event": "tool.after", "step": "check", "on_error": "report", "timeout": 1,
                    "assurance": mode, "replace_result": True, "optional_tool_input": True}
            with patch.object(aw_result.subprocess, "run", return_value=SimpleNamespace(stdout=b"{}")) as run:
                output = aw_result.evaluate({**self.data, "hooks": [hook]}, "binding", payload)
                self.assertEqual(output, original)
                frame = json.loads(run.call_args.kwargs["input"])
                self.assertEqual(frame["tool_input"], {"aw_input_omitted": True})
                self.assertEqual(frame["extra"], {"result": original})
            with patch.object(aw_result.subprocess, "run", side_effect=TimeoutError()):
                output = aw_result.evaluate({**self.data, "hooks": [hook]}, "binding", payload)
                self.assertEqual(output, original if mode == "best_effort" else aw_result.WITHHELD)
        self.assertEqual(len(payload["tool_input"]["content"]), 1024 * 1024)

    def test_before_plan_skips_unselected_large_tools_and_preserves_guards(self):
        from aw_hermes_launch import aw_result

        invoked = []
        hook = {"event": "tool.before", "step": "$aw.dispatch", "on_error": "block", "timeout": 59}
        binding = SimpleNamespace(
            before=[(hook, None)],
            before_plan={"budget_ms": 55000, "groups": [], "replacement": False, "observe": False},
            final_result=False, scope="child", launch={"binding": "root"},
            check=lambda: None,
            invoke=lambda *args: (invoked.append(args), {"returncode": 0}),
        )
        resolve = lambda _values: binding
        large_write = {"tool_name": "write_file", "args": {"content": "x" * (1024 * 1024)}}
        self.assertFalse(aw_result.guards_before(binding, "write_file"))
        self.assertIsNone(aw_result.before_binding(resolve, large_write))
        self.assertEqual(invoked, [])

        binding.before_plan = {
            "budget_ms": 55000,
            "groups": [[{
                "id": "sec-core.shell_scan.shell-scan",
                "on_error": "block",
                "result_policy": {
                    "event_tools": ["*"],
                    "step_tools": ["native:hermes:terminal"],
                    "replaces_result": False,
                },
            }]],
            "replacement": False,
            "observe": False,
        }
        self.assertFalse(aw_result.guards_before(binding, "write_file"))
        self.assertIsNone(aw_result.before_binding(resolve, large_write))
        self.assertEqual(invoked, [])
        self.assertTrue(aw_result.guards_before(binding, "terminal"))
        self.assertIs(aw_result.before_binding(resolve, {"tool_name": "terminal", "args": {"command": "ls"}}), binding)

        binding.before_plan = {
            "budget_ms": 55000,
            "groups": [[{
                "id": "sec-core.shell_scan.shell-scan",
                "on_error": "report",
                "result_policy": {
                    "event_tools": ["*"],
                    "step_tools": ["native:hermes:terminal"],
                    "replaces_result": False,
                    "best_effort": True,
                },
            }]],
            "replacement": False,
            "observe": False,
            "shadow": {
                "event_tools": ["*"],
                "step_tools": ["native:hermes:write_file"],
                "only": True,
            },
        }
        self.assertFalse(aw_result.guards_before(binding, "terminal"))
        self.assertFalse(aw_result.guards_before(binding, "write_file"))
        self.assertFalse(aw_result.binding_action(binding, "read_file"))
        self.assertEqual(aw_result.binding_action(binding, "write_file"), "report")
        self.assertIsNone(aw_result.before_binding(resolve, {"tool_name": "write_file", "args": {}}))
        self.assertEqual(len(invoked), 1)

    def test_static_before_settles_all_steps_for_a_selected_tool(self):
        self.version.commit = self.data["revision"]
        first = dict(self.data["hooks"][0], step_tools=["terminal"])
        self.data["hooks"] = [first, dict(first, step="write", step_tools=["write_file"])]
        shell = sys.modules["agent.shell_hooks"]
        shell._serialize_payload = lambda event, values: values
        calls = []
        shell._spawn = lambda spec, payload: calls.append(spec.command)
        shell._evaluate_result = lambda spec, response: None
        self.register()
        for _, callback in self.hooks:
            self.assertIsNone(callback(tool_name="read_file"))
        self.assertEqual(calls, [])
        for _, callback in self.hooks:
            self.assertIsNone(callback(tool_name="terminal"))
        self.assertEqual([cmd.split("--step ")[1].split()[0] for cmd in calls], ["test", "write"])

    def test_reloadable_before_uses_the_current_request_and_native_receipt(self):
        from aw_hermes_launch import aw_skill
        self.version.commit = self.data["revision"]
        self.data["reloadable"] = True
        self.data["hooks"][0]["step"] = "$aw.dispatch"
        shell = sys.modules["agent.shell_hooks"]
        session = sys.modules["_aw_hermes_session"]
        session.skills = aw_skill
        runtime = SimpleNamespace(before_plan={"groups": [], "observe": False})
        session.reload_runtime = runtime
        calls = []
        large = {"content": "x" * (5 * 1024 * 1024)}
        def spawn(spec, values):
            calls.append((spec.command, values))
            if values["args"] is large:
                return {"returncode": 2, "stdout": '{"action":"block"}'}
            return {"returncode": 0, "stdout": '{"aw_skill_check":null}'}
        shell._serialize_payload = lambda event, values: values
        shell._spawn = spawn
        shell._evaluate_result = lambda spec, response: ({"action": "block"}
                                                         if response["returncode"] else None)
        self.register()
        before = self.hooks[0][1]
        ids = {"session_id": "s", "tool_call_id": "c", "api_request_id": "r"}
        self.assertIsNone(before(tool_name="write_file", args=large, **ids))
        self.assertEqual(len(calls), 1)
        command, frame = calls.pop()
        self.assertIn("--close-event true", command)
        self.assertEqual(frame["args"], {})
        self.assertEqual({k: frame[k] for k in ids}, ids)
        policy = {"step_tools": ["terminal"]}
        runtime.before_plan = {"groups": [[{"result_policy": policy}]]}
        self.assertIsNone(before(tool_name="write_file", args=large))
        self.assertFalse(calls)
        self.assertIsNone(before(tool_name="terminal", args={}))
        self.assertEqual(before(tool_name="terminal", args=large), {"action": "block"})
        for plan, tool in [
            ({"observe": True, **runtime.before_plan}, "write_file"),
            ({"groups": [[{"result_policy": {**policy, "best_effort": True}}]]}, "terminal"),
            ({"groups": [[{}]], "shadow": {"only": True, "step_tools": ["terminal"]}}, "terminal"),
        ]:
            runtime.before_plan = plan
            with self.assertLogs(level="WARNING"):
                self.assertIsNone(before(tool_name=tool, args=large))
            self.assertIs(calls[-1][1]["args"], large)

    def register(self) -> None:
        self.path.write_text(json.dumps(self.data))
        self.path.chmod(0o600)
        self.plugin.register(self.context)

    def test_frozen_source_requires_checked_contents_and_permissions(self):
        from aw_hermes_launch import aw_identity

        # A private tmp directory under /tmp also works on shared checkout hosts.
        with tempfile.TemporaryDirectory(dir="/tmp") as temp:
            source = Path(temp)
            file = source / "entry.py"
            file.write_text("print(1)")
            file.chmod(0o644)
            stamp = source / ".packaged-revision"
            digest = aw_identity.source_digest(source)
            with patch.object(aw_identity, "SOURCE_DIGEST", digest):
                self.assertEqual(aw_identity.verified_revision(source), aw_identity.REVISION)
                stamp.write_text(aw_identity.REVISION + "\n")
                stamp.chmod(0o644)
                self.assertEqual(aw_identity.verified_revision(source), aw_identity.REVISION)
                duplicate = source / ".other-revision"
                duplicate.write_bytes(stamp.read_bytes())
                duplicate.chmod(0o644)
                with self.assertRaisesRegex(ValueError, "multiple Hermes packaged revision stamps"):
                    aw_identity.verified_revision(source)
                duplicate.unlink()
                file.write_text("print(2)")
                with self.assertRaises(ValueError):
                    aw_identity.verified_revision(source)
                file.write_text("print(1)")
                file.chmod(0o755)
                with self.assertRaises(ValueError):
                    aw_identity.verified_revision(source)
                file.chmod(0o666)
                with self.assertRaises(ValueError):
                    aw_identity.source_digest(source)
                file.chmod(0o644)
                stamp.write_text(aw_identity.REVISION)
                with self.assertRaisesRegex(ValueError, "invalid Hermes packaged revision stamp"):
                    aw_identity.verified_revision(source)
                stamp.write_text("a" * 40 + "\n")
                with self.assertRaisesRegex(ValueError, "Hermes packaged revision differs"):
                    aw_identity.source_digest(source)
                stamp.unlink()
                (source / "alias.py").symlink_to(file)
                with self.assertRaises(ValueError):
                    aw_identity.source_digest(source)

    def test_result_commit_keeps_withholding_across_later_steps(self):
        from aw_hermes_launch import aw_result

        payload = {"tool_name": "terminal", "extra": {"result": "original"}}
        steps = [{"event": "tool.after", "on_error": "withhold_result"},
                 {"event": "tool.after", "on_error": "report"}]
        for failed in ({}, b"", b"[]", b"invalid", b'{"aw_withheld": true}', TimeoutError()):
            def invoke(hook):
                if hook is steps[1]:
                    return b'{"aw_replacement":"later"}'
                if isinstance(failed, Exception):
                    raise failed
                return failed
            self.assertEqual(aw_result.select_result(steps, payload, invoke), aw_result.WITHHELD)
        self.assertEqual(aw_result.select_result(steps[1:], payload, lambda _: b"invalid"), "original")
        self.assertEqual(aw_result.select_result(steps, payload, lambda _: b'{"aw_replacement":"safe"}'), "safe")

    def test_final_delivery_does_not_extend_withholding_to_an_optional_tool(self) -> None:
        from aw_hermes_launch import aw_result

        hooks = [
            {"event": "tool.after", "on_error": "report", "assurance": "best_effort", "step_tools": ["read"]},
            {"event": "tool.after", "on_error": "withhold_result", "replace_result": True,
             "step_tools": ["write"], "delivery_tools": ["read", "write"]},
        ]
        payload = {"tool_name": "read", "extra": {"result": "original"}}
        self.assertFalse(aw_result.protects_result(hooks, "read"))
        self.assertTrue(aw_result.protects_result(hooks, "write"))

        def reply(hook: dict) -> bytes:
            return b'{}' if hook is hooks[0] else b'{"aw_replacement":"safe"}'

        self.assertEqual(aw_result.select_result(hooks, payload, reply), "safe")

    def test_shadow_result_opens_ordered_callbacks_without_replacement_authority(self):
        from aw_hermes_launch import aw_result

        hooks = [{"event": "tool.after", "on_error": "withhold_result", "step_tools": ["terminal"],
                  "shadow": {"step_tools": ["read_file"], "only": False}},
                 {"event": "tool.after", "on_error": "report", "step_tools": ["terminal"]}]
        calls = []

        def invoke(hook):
            calls.append(hook)
            return b'{"aw_withheld":true}'

        payload = {"tool_name": "read_file", "extra": {"result": "original"}}
        self.assertEqual(aw_result.select_result(hooks, payload, invoke), "original")
        self.assertEqual(calls, hooks)
        payload["tool_name"] = "write_file"
        self.assertEqual(aw_result.select_result(hooks, payload, invoke), "original")
        self.assertEqual(calls, hooks)

        # Managed launches delegate shadow selection to the Service.
        def report(hook):
            calls.append(hook)
            return b"{}"

        self.assertEqual(aw_result.select_result(hooks, payload, report, managed=True), "original")
        self.assertEqual(calls, hooks * 2)

    def test_shared_tool_selectors(self):
        from aw_hermes_launch import aw_result

        cases = Path(__file__).resolve().parents[5] / "tests/fixtures/tool-selectors.json"
        for case in json.loads(cases.read_text().replace("ADAPTER", "hermes")):
            self.assertEqual(aw_result.selects(case, case["name"]), case["selected"], case)
        for unknown in (None, "", "tool_call", "界" * 171):
            self.assertTrue(aw_result.selects({"event_tools": ["other"]}, unknown))

    def test_report_replacement_transport_failure_is_local_to_selected_result(self):
        from aw_hermes_launch import aw_result

        hook = {"event": "tool.after", "on_error": "report", "replace_result": True,
                "event_tools": ["native:hermes:*"], "step_tools": ["native:hermes:terminal"]}
        payload = {"tool_name": "terminal", "extra": {"result": "original"}}

        def unavailable(_):
            raise TimeoutError()

        self.assertEqual(aw_result.select_result([hook], payload, unavailable), aw_result.WITHHELD)
        self.assertEqual(aw_result.select_result([hook], payload, lambda _: b"{}"), "original")
        self.assertEqual(aw_result.select_result([hook], payload, lambda _: b'{"aw_replacement":"safe"}'), "safe")
        payload["tool_name"] = "read_file"
        self.assertEqual(aw_result.select_result([hook], payload, unavailable), "original")
        hook.update(event_tools=["terminal"], step_tools=["*"])
        self.assertEqual(aw_result.select_result([hook], payload, unavailable), "original")

    def test_missing_or_malformed_revision_never_publishes_readiness(self) -> None:
        del self.data["revision"]
        with self.assertRaisesRegex(ValueError, "full Git object ID"):
            self.register()
        for revision in (None, "", 123, [], "a" * 39, "a" * 41, "a" * 63,
                         "a" * 65, "g" * 40, "a" * 39 + "\n", "０" * 40):
            with self.subTest(revision=revision):
                self.data["revision"] = revision
                with self.assertRaisesRegex(ValueError, "full Git object ID"):
                    self.register()
        self.assertEqual(self.hooks, [])
        self.assertFalse(self.ready.exists())

    def test_changed_or_unknown_native_revision_never_publishes_readiness(self) -> None:
        for commit in (None, "b" * 40):
            with self.subTest(commit=commit):
                self.version.commit = commit
                with self.assertRaisesRegex(ValueError, "checkout changed"):
                    self.register()
        self.assertEqual(self.hooks, [])
        self.assertFalse(self.ready.exists())

    def test_matching_full_git_ids_allow_other_revisions(self) -> None:
        for revision in ("a" * 40, "b" * 64, "ABCDEF0123" * 4):
            with self.subTest(revision=revision):
                self.data["revision"] = revision
                self.version.commit = revision
                self.register()
                self.assertEqual(json.loads(self.ready.read_text())["token"], "test-token")
                self.assertEqual(len(self.hooks), 1)
                self.hooks.clear()
                self.ready.unlink()


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    raise SystemExit(0 if result.testsRun and result.wasSuccessful() and not result.skipped else 1)
