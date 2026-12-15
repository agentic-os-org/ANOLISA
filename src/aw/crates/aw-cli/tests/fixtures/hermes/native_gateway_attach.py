"""Exercise the pinned Gateway's native plugin loader and deferred turn seams."""

import asyncio
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import shutil
import sys
from threading import Event, RLock
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from native_support import NativeFixture


class GatewayAttachTests(NativeFixture):
    def setUp(self):
        super().setUp()
        from hermes_logging import _reset_queued_handlers

        self.addCleanup(_reset_queued_handlers)
        from aw_hermes_plugin import aw_gateway_attach
        self.attach = aw_gateway_attach

    def test_native_parser_and_bad_options_leave_tools_guarded(self):
        from gateway import run_runtime, session_finite, session_runtime_workers

        for module, name in ((run_runtime, "publish_gateway_runtime_ready"),
                             (run_runtime, "settle_gateway_runtime"),
                             (session_finite, "execute_finite_admission"),
                             (session_runtime_workers, "start_turn_worker")):
            self.addCleanup(setattr, module, name, getattr(module, name))
        shutil.copytree(self.plugin_path, self.home / "plugins/aw-native-hooks")
        (self.home / "config.yaml").write_text("plugins: {enabled: [aw-native-hooks]}\n")
        manager = self.manager()
        with (patch.object(sys, "argv", ["hermes", "gateway", "--accept-hooks", "run"]),
              patch.dict(os.environ, {"AW_HERMES_GATEWAY_CONFIG": str(self.root / "aw.json"),
                                      "AW_HERMES_GATEWAY_WAIT_MS": "invalid"})):
            manager.discover_and_load()
        callback, = manager._hooks["pre_tool_call"]
        gateway = sys.modules[callback.__module__]
        attachment = gateway._attachment
        self.assertIsNotNone(attachment)
        with self.assertLogs(level="ERROR"):
            attachment.prepare()
        self.assertTrue(attachment.settled.is_set())
        self.assertIsNone(attachment.launch)
        self.assertEqual(callback(session_id="missing")["action"], "block")
        gateway_run = sys.modules[gateway.__package__]._gateway_run
        for argv in (["--accept-hooks", "gateway", "run"], ["gateway", "run", "--accept-hooks"],
                     ["gateway", "--accept-hooks"], ["gateway"]):
            self.assertTrue(gateway_run(argv), argv)
        self.assertFalse(gateway_run(["gateway", "--accept-hooks", "status"]))
        self.assertFalse(gateway_run(["chat", "--query", "gateway run"]))

    def test_only_a_failed_spawn_allows_another_registration(self):
        owner = self.attach.Attachment("/config", None, Mock(), Mock())
        child = Mock(returncode=1)
        child.communicate.return_value = b"", b"private fixture"
        with (patch.object(self.attach.subprocess, "Popen", side_effect=[FileNotFoundError(), child]) as spawn,
              patch("aw_hermes_plugin.aw_identity.runtime_revision", return_value="pinned"),
              self.assertLogs(level="ERROR") as logs):
            for _ in range(3):
                owner.start()
                self.assertTrue(owner.settled.wait(3))
                owner.thread.join(timeout=3)
        self.assertEqual(spawn.call_count, 2)
        self.assertNotIn("private fixture", str(logs.output))

    def test_native_registration_reserves_the_lifecycle_budget_before_ready(self):
        owner = self.attach.Attachment("/config", None, Mock(), Mock())
        owner.wait_ms = 60000
        owner.lifecycle, owner.release = Mock(), Mock()
        launch = {"cwd": str(self.root), "profile": str(self.home), "binary": owner.binary,
                  "binding": "/binding", "revision": "pinned", "submissions": []}
        owner.load.return_value = launch
        child = Mock(returncode=0)
        child.communicate.return_value = (json.dumps({"binding": "/binding", "environment": {
            "AW_HERMES_LAUNCH": "/launch"}}).encode(), b"")
        with (patch.object(self.attach.subprocess, "Popen", return_value=child),
              patch("aw_hermes_plugin.aw_identity.runtime_revision", return_value="pinned"),
              patch("hermes_cli.plugins._resolve_hook_callback_timeout") as timeout):
            for events, seconds, accepted in [
                (["session.start"], 60, False), (["turn.stop"], 119.9, False),
                (["session.start"], 120, True), (["turn.stop"], 0, True),
                (["session.end"], 60, True), ([], 60, True),
            ]:
                with self.subTest(events=events, seconds=seconds):
                    launch["workspace_lifecycle"] = events
                    timeout.return_value = seconds
                    owner.lifecycle.reset_mock()
                    owner.release.reset_mock()
                    if accepted:
                        self.assertEqual(owner.register(self.root, 1), ("/launch", launch))
                        owner.lifecycle.assert_called_once_with("/binding", "ready")
                    else:
                        with self.assertRaisesRegex(ValueError, "attach wait"):
                            owner.register(self.root, 1)
                        owner.lifecycle.assert_not_called()
                        owner.release.assert_called_once_with("/binding")

    def test_first_tool_uses_workspace_binding_and_releases_it(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        owner = self.attach.Attachment(str(self.root / "aw.json"),
                                       SimpleNamespace(session_cwd=lambda: str(workspace)), None, None)
        owner.settled.set()
        root = self.root / "binding.json"
        owner.launch = "root-launch", {"cwd": str(self.root), "binding": str(root)}
        owner.workspace = Mock(return_value=b"receipt")
        turn = self.attach.Turn(owner, "session", "request", "admission")
        binding = turn.resolve(lambda path, launch, *_, workspace, scope: SimpleNamespace(
            path=path, launch=launch, workspace=workspace, scope=Path(scope), check=lambda: None))
        self.assertEqual(binding.path, "root-launch")
        self.assertEqual(binding.workspace, workspace)
        self.assertEqual(binding.scope.read_bytes(), b"receipt")
        self.assertEqual(owner.workspace.call_args_list[0].args[3], str(workspace))
        turn.finish()
        self.assertFalse(binding.scope.exists())
        self.assertEqual([call.args[:2] for call in owner.workspace.call_args_list],
                         [("open", str(root)), ("activate", str(binding.scope)),
                          ("close", str(binding.scope))])

    def test_reloadable_turn_forwards_before_and_result_plans(self):
        workspace = self.root / "workspace-reload"
        workspace.mkdir()
        owner = self.attach.Attachment(str(self.root / "aw.json"),
                                       SimpleNamespace(session_cwd=lambda: str(workspace)), None, None)
        owner.settled.set()
        root = self.root / "binding.json"
        owner.launch = "root-launch", {"cwd": str(self.root), "binding": str(root), "reloadable": True}
        before_plan = {"budget_ms": 55000, "groups": [], "replacement": False, "observe": False}
        result_plan = {"budget_ms": 55000, "groups": [], "replacement": False, "observe": False}
        activate_reply = json.dumps({
            "binding": {"scope": "updated"},
            "hooks": [],
            "before_plan": before_plan,
            "result_plan": result_plan,
        }).encode()
        owner.workspace = Mock(side_effect=[b"receipt", activate_reply, b""])
        turn = self.attach.Turn(owner, "session", "request", "admission")
        binding = turn.resolve(lambda path, launch, *_, **kw: SimpleNamespace(
            path=path, launch=launch, check=lambda: None, **kw))
        self.assertEqual(binding.before_plan, before_plan)
        self.assertEqual(binding.result_plan, result_plan)
        self.assertEqual(json.loads(Path(binding.scope).read_bytes()), {"scope": "updated"})
        turn.finish()
        self.assertEqual([call.args[:2] for call in owner.workspace.call_args_list],
                         [("open", str(root)), ("activate-lifecycle", str(binding.scope)),
                          ("close", str(binding.scope))])

    def test_failed_private_release_does_not_fence_the_next_turn(self):
        owner = self.attach.Attachment(str(self.root / "aw.json"),
                                       SimpleNamespace(session_cwd=lambda: str(self.root)), None, None)
        owner.launch = "launch", {"binding": str(self.root / "root.json")}
        owner.settled.set()
        owner.workspace = Mock(side_effect=[b"first", b"", OSError("private fixture"),
                                            b"second", b"", b"", b""])

        def open_turn(request):
            turn = self.attach.Turn(owner, "session", request, request)
            binding = turn.resolve(lambda *_, **kw: SimpleNamespace(check=lambda: None, **kw))
            return turn, Path(binding.scope)

        first, retired = open_turn("one")
        with self.assertLogs(level="WARNING") as logs:
            first.finish()
        self.assertNotIn("private fixture", str(logs.output))
        second, current = open_turn("two")
        self.assertNotEqual(retired, current)
        self.assertEqual(current.read_bytes(), b"second")
        self.assertEqual(retired.read_bytes(), b"first")
        second.finish()
        self.assertEqual(owner.workspace.call_args.args[:2], ("close", str(retired)))
        self.assertFalse(retired.exists())
        self.assertFalse(current.exists())

    def test_managed_rejection_passes_through_native_claim_settlement(self):
        from gateway import session_managed_worker
        from gateway.session_authority import SessionAuthority

        ref = SimpleNamespace(session_id="session")
        live = SimpleNamespace(review=None, event_stream=SimpleNamespace(lock=RLock()))
        authority = SimpleNamespace(executing={ref.session_id: "admission"})
        owner = self.attach.Attachment(str(self.root / "aw.json"), None, None, None)
        with (patch.object(session_managed_worker, "managed_policy", return_value=object()),
              patch("gateway.session_open.settled", new_callable=AsyncMock),
              self.install(owner)):
            result = asyncio.run(SessionAuthority._execute_claimed(
                authority, ref, live, {"admission_id": "admission"}))
        self.assertEqual(result[1], "failed")
        self.assertNotIn(ref.session_id, authority.executing)

    @contextmanager
    def install(self, owner, turns=None):
        from gateway import run_runtime, session_finite, session_runtime_workers

        with ExitStack() as stack:
            for module, name in ((run_runtime, "publish_gateway_runtime_ready"),
                                 (run_runtime, "settle_gateway_runtime"),
                                 (session_finite, "execute_finite_admission"),
                                 (session_runtime_workers, "start_turn_worker")):
                stack.enter_context(patch.object(module, name, getattr(module, name)))
            turns = {} if turns is None else turns
            owner.install(lambda: None, lambda turn: turns.update({turn.session: turn}),
                          lambda turn: turns.pop(turn.session), lambda: not turns)
            yield

    def test_cancellation_releases_only_after_native_worker_exits(self):
        from gateway import session_finite, session_runtime_workers

        turns = {}
        worker = SimpleNamespace(worker_done=Event())
        started = asyncio.Event()
        owner = self.attach.Attachment(str(self.root / "aw.json"),
                                       SimpleNamespace(session_cwd=lambda: str(self.root)), None, None)
        owner.launch = "launch", {"cwd": str(self.root), "binding": str(self.root / "binding.json")}
        owner.workspace = Mock(return_value=b"receipt")
        owner.settled.set()

        async def execute(authority, ref, row):
            session_runtime_workers.start_turn_worker(None, worker, None, None)
            turns[ref.session_id].resolve(lambda *_, **_kwargs: SimpleNamespace(check=lambda: None))
            started.set()
            await asyncio.Event().wait()

        async def run():
            task = asyncio.create_task(session_finite.execute_finite_admission(
                SimpleNamespace(), SimpleNamespace(session_id="session"), {"admission_id":"admission"}))
            await started.wait()
            task.cancel()
            await asyncio.sleep(0)
            self.assertIn("session", turns)
            self.assertEqual(owner.workspace.call_count, 2)
            worker.worker_done.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(owner.workspace.call_args.args[0], "close")
            self.assertEqual(turns, {})

        with (patch.object(session_finite, "execute_finite_admission", execute),
              patch.object(session_runtime_workers, "start_turn_worker"),
              patch("gateway.session_managed_worker.managed_policy", return_value=None),
              self.install(owner, turns)):
            asyncio.run(run())

    def test_native_shutdown_releases_ready_binding(self):
        from gateway import run_runtime

        owner = self.attach.Attachment(str(self.root / "aw.json"), None, None, None)
        owner.launch = "launch", {"binding": "root-binding"}
        owner.release = Mock()
        owner.settled.set()

        async def settled(*_):
            owner.release.assert_not_called()

        with (patch.object(run_runtime, "settle_gateway_runtime", settled), self.install(owner)):
            asyncio.run(run_runtime.settle_gateway_runtime(object()))
        owner.release.assert_called_once_with("root-binding")
