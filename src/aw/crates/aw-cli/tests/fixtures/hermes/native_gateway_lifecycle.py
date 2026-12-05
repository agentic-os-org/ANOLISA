"""Exercise Gateway admission settlement and session retirement boundaries."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from native_gateway import GatewayTests
from native_support import NativeFixture


class GatewayLifecycleTests(NativeFixture):
    bind_gateway = GatewayTests.bind_gateway

    def test_summary_observes_only_the_bound_attempt_before_native_dispatch(self):
        from agent import conversation_compression as compression

        hooks, _ = self.bind_gateway([("compact.before", "observe")])
        seed = {"session_id": "other", "attempt_id": "attempt", "trigger_source": "overflow"}
        agent = SimpleNamespace(context_compressor=SimpleNamespace(_compression_telemetry_seed=seed))

        def summarize(messages, **kwargs):
            if seed["session_id"] in ("session", "rotated"):
                rows = self.trace.read_text().splitlines()
                self.assertEqual(len(rows), 2 if seed["session_id"] == "rotated" else 1)
                report = json.loads(rows[-1])["payload"]
                self.assertEqual(report["session_id"], seed["session_id"])
                self.assertEqual(report["compaction"], {"id": "attempt", "trigger": "automatic"})
                self.assertNotIn("private", json.dumps(report))
            return messages

        for session in ("missing", "other", "session", "rotated"):
            if session == "rotated":
                hooks["post_compaction"](old_session_id="session", session_id=session)
            agent.session_id = session
            agent.context_compressor._compression_telemetry_seed = None if session == "missing" else seed
            seed["session_id"] = session
            result = compression._run_summary_dispatch(
                agent, ["private"], summarize, {}, commit_fence=None,
                attempt_generation=1, hard_cancel_event=None,
            )
            self.assertEqual(result, ["private"])
            if session == "other":
                self.assertFalse(self.trace.exists())

    def test_gateway_prime_rejects_zero_native_hooks(self):
        self.bind_gateway([("tool.before", "block"), ("tool.after", "observe")],
                          prime_only=True, missing_hook="*")

    def test_gateway_prime_rejects_missing_native_hook(self):
        self.bind_gateway([("tool.before", "block"), ("tool.after", "observe")],
                          prime_only=True, missing_hook="pre_tool_call")

    def test_lifecycle_uses_owned_session_and_preserves_native_boundaries(self):
        hooks, _ = self.bind_gateway([(event, "observe") for event in
                                      ("session.start", "turn.stop", "session.end")])
        hooks["on_session_start"](session_id="other")
        hooks["on_session_start"](session_id="session")
        hooks["on_session_start"](session_id="session")
        hooks["on_session_end"](session_id="session", reason="shutdown")
        hooks["on_session_end"](session_id="session", turn_id="turn", turn_exit_reason="completed")
        hooks["on_session_finalize"](session_id="session", reason="cli_close")
        hooks["on_session_finalize"](session_id="session", reason="cli_close")
        rows = [json.loads(line)["payload"] for line in self.trace.read_text().splitlines()]
        self.assertEqual([r["hook_event_name"] for r in rows],
                         ["on_session_start", "on_session_end", "on_session_finalize"])
        self.assertEqual([r["session_id"] for r in rows], ["session"] * 3)
        self.assertEqual((rows[1]["turn_id"], rows[2]["reason"]), ("turn", "cli_close"))

    def check_end_only(self, **turn):
        hooks, _ = self.bind_gateway([("session.end", "observe")])
        hooks["on_session_start"](session_id="session")
        hooks["on_session_end"](session_id="session", **turn)
        for _ in range(2):
            hooks["on_session_finalize"](session_id="session", reason="closed")
        events = [json.loads(line)["payload"] for line in self.trace.read_text().splitlines()]
        self.assertEqual(events, [{"hook_event_name": "on_session_finalize", "session_id": "session",
                                   "cwd": str(Path.cwd()), "reason": "closed"}])

    def test_end_only_after_interrupted_first_turn(self):
        self.check_end_only(interrupted=True)

    def test_end_only_after_completed_turn(self):
        self.check_end_only(turn_id="first", turn_exit_reason="completed")

    def test_timeout_identity_only_qualifies_the_installed_start_observer(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from hermes_cli import plugins_dispatch
        hooks, _ = self.bind_gateway([("session.start", "observe")])
        manager = self.gateway_manager
        callback = hooks["on_session_start"]
        release, entered = Event(), Event()
        second = Event()

        def dispatch(fn, values):
            if values["session_id"] == "one":
                entered.set()
                release.wait(3)
            else:
                second.set()

        def overlap(fn):
            release.clear()
            entered.clear()
            second.clear()
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(manager._run_hook_callback_bounded, "on_session_start",
                                    fn, {"session_id": "one"}, 5)
                try:
                    self.assertTrue(entered.wait(2))
                    result = manager._run_hook_callback_bounded("on_session_start", fn, {"session_id": "two"}, 5)
                    return second.is_set(), result
                finally:
                    release.set()
                    first.result(timeout=5)

        with patch.object(manager, "_invoke_hook_callback", side_effect=dispatch):
            self.assertEqual(overlap(callback), (True, None))
            self.assertEqual(overlap(lambda **_: None), (False, plugins_dispatch._HOOK_SKIPPED))

    def test_empty_policy_still_registers_gateway_bridge(self):
        hooks, _ = self.bind_gateway([], prime_only=True)
        self.assertEqual(self.gateway_receipt["hooks"], 0)
        self.assertIn(hooks["pre_tool_call"], self.gateway_manager._hooks["pre_tool_call"])

    def setUp(self):
        super().setUp()
        from hermes_logging import _reset_queued_handlers
        self.addCleanup(_reset_queued_handlers)

    def test_settled_unknown_releases_before_next_queued_claim(self):
        observed = []

        async def run(_authority, _ref, _live, row):
            observed.append(row["request_id"])
            return (None, "settled_unknown") if len(observed) == 1 else ("done", "completed")

        self.bind_gateway([("tool.before", "observe")], turn_run=run, prime_only=True)
        from gateway.session_authority import SessionAuthority

        for request in ("first", "next"):
            asyncio.run(SessionAuthority._execute_claimed(
                SimpleNamespace(), SimpleNamespace(session_id="session"), None,
                {"request_id": request, "admission_id": request}))
        self.assertEqual(observed, ["first", "next"])

    def test_resolved_unknown_allows_next_claim(self):
        observed = []

        async def run(_authority, _ref, _live, row):
            observed.append(row["request_id"])
            if row["request_id"] == "unknown":
                raise RuntimeError("native outcome unknown")
            return "done", "completed"

        self.bind_gateway([("tool.before", "observe")], turn_run=run, prime_only=True)
        from gateway.session_authority import SessionAuthority
        authority = SimpleNamespace(db=object())
        ref = SimpleNamespace(session_id="session")
        with self.assertRaisesRegex(RuntimeError, "native outcome unknown"):
            asyncio.run(SessionAuthority._execute_claimed(
                authority, ref, None, {"request_id": "unknown", "admission_id": "old"}))
        with patch("hermes_state_runtime.get_session_admission", return_value={
                "target_session_id": "session", "status": "terminal"}):
            self.assertEqual(asyncio.run(SessionAuthority._execute_claimed(
                authority, ref, None, {"request_id": "next", "admission_id": "new"})),
                ("done", "completed"))
        self.assertEqual(observed, ["unknown", "next"])

    def test_resolved_unknown_allows_retire_and_unload(self):
        async def run(_authority, _ref, _live, _row):
            raise RuntimeError("native outcome unknown")

        self.bind_gateway([("tool.before", "observe")], turn_run=run, prime_only=True)
        from gateway.session_authority import SessionAuthority
        with self.assertRaisesRegex(RuntimeError, "native outcome unknown"):
            asyncio.run(SessionAuthority._execute_claimed(
                SimpleNamespace(), SimpleNamespace(session_id="session"), None,
                {"request_id": "unknown", "admission_id": "old"}))
        launch = __import__("os").environ["AW_HERMES_LAUNCH"]
        params = {"target_session_id": "session", "launch_path": launch,
                  "token": "fixture-token"}
        authority = SimpleNamespace(db=SimpleNamespace(
            get_session=lambda _session: {"ended_at": "closed"}))
        with (patch("gateway.run_api._ACTIVE_RUNNER", object()),
              patch("gateway.session_authorities.active_authority", return_value=authority),
              patch("hermes_state_runtime.get_session_admission", return_value={
                  "target_session_id": "session", "status": "terminal"}),
              patch("hermes_state_runtime.list_session_admissions", return_value=[])):
            self.assertEqual(self.gateway_rpc["retire"](params), {"retired": True})
        self.gateway_manager.unload()

    def test_retirement_waits_for_pending_and_running_end_observation(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        hooks, _ = self.bind_gateway([("session.end", "observe")])
        from aw_hermes_gateway_fixture import aw_gateway, aw_gateway_lifecycle

        hooks["on_session_start"](session_id="session")
        launch = __import__("os").environ["AW_HERMES_LAUNCH"]
        params = {"target_session_id": "session", "launch_path": launch, "token": "fixture-token"}
        retire = self.gateway_rpc["retire"]
        entered, proceed = Event(), Event()
        original = aw_gateway.observe_command

        def observe(*args):
            entered.set()
            self.assertTrue(proceed.wait(5))
            original(*args)

        authority = SimpleNamespace(db=SimpleNamespace(get_session=lambda _: {"ended_at": "closed"}))
        with (patch.object(aw_gateway_lifecycle, "_authority", return_value=authority),
              patch("hermes_state_runtime.get_session_admission",
                    return_value={"target_session_id": "session", "status": "terminal"}),
              patch("hermes_state_runtime.list_session_admissions", return_value=[]),
              patch.object(aw_gateway, "observe_command", side_effect=observe),
              ThreadPoolExecutor(max_workers=1) as pool):
            self.assertEqual(retire(params), {"retired": False})
            finalizer = pool.submit(hooks["on_session_finalize"], session_id="session")
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(retire(params), {"retired": False})
                hooks["on_session_finalize"](session_id="session")
            finally:
                proceed.set()
            finalizer.result(timeout=5)
            self.assertEqual(retire(params), {"retired": True})
            self.assertEqual(retire(params), {"retired": True})
        self.assertEqual(len(self.trace.read_text().splitlines()), 1)

    def test_changed_launch_snapshot_keeps_active_registration(self):
        async def run(_authority, _ref, _live, _row):
            raise RuntimeError("native outcome unknown")

        self.bind_gateway([("tool.before", "observe")], turn_run=run, prime_only=True)
        from gateway.session_authority import SessionAuthority

        with self.assertRaisesRegex(RuntimeError, "native outcome unknown"):
            asyncio.run(SessionAuthority._execute_claimed(
                SimpleNamespace(), SimpleNamespace(session_id="session"), None,
                {"request_id": "unknown", "admission_id": "unknown"}))
        launch = Path(__import__("os").environ["AW_HERMES_LAUNCH"])
        config = json.loads(launch.read_text())
        config["hooks"][0]["timeout"] += 1
        launch.write_text(json.dumps(config))
        with self.assertRaisesRegex(ValueError, "launch snapshot differs"):
            self.gateway_rpc["retire"]({
                "target_session_id": "session", "launch_path": str(launch),
                "token": "fixture-token"})
        with self.assertRaisesRegex(RuntimeError, "active turn"):
            self.gateway_manager.unload()

    def test_changed_launch_snapshot_keeps_pending_registration(self):
        self.bind_gateway([("tool.before", "observe")], prime_only=True)
        launch = Path(__import__("os").environ["AW_HERMES_LAUNCH"])
        config = json.loads(launch.read_text())
        config["hooks"][0]["timeout"] += 1
        launch.write_text(json.dumps(config))
        authority = SimpleNamespace(db=SimpleNamespace(
            get_session=lambda _session: {"ended_at": "closed"}))
        with (patch("gateway.run_api._ACTIVE_RUNNER", object()),
              patch("gateway.session_authorities.active_authority", return_value=authority),
              patch("hermes_state_runtime.list_session_admissions",
                    return_value=[{"status": "queued"}])):
            with self.assertRaisesRegex(ValueError, "launch snapshot differs"):
                self.gateway_rpc["retire"]({
                    "target_session_id": "session", "launch_path": str(launch),
                    "token": "fixture-token"})
        with self.assertRaisesRegex(RuntimeError, "registered session"):
            self.gateway_manager.unload()
