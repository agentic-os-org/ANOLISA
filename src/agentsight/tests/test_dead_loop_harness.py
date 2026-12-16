"""Offline regression tests for the AgentSight DeadLoop integration harness."""

import contextlib
import importlib.util
import io
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = (
    pathlib.Path(__file__).resolve().parents[1]
    / "integration-tests/interruption/test_dead_loop.py"
)


def load_harness():
    spec = importlib.util.spec_from_file_location("test_dead_loop_harness_target", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def init_dbs(genai_path: pathlib.Path, int_path: pathlib.Path) -> None:
    with contextlib.closing(sqlite3.connect(genai_path)) as db:
        db.execute(
            "CREATE TABLE genai_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "trace_id TEXT, "
            "conversation_id TEXT)"
        )
        db.commit()
    with contextlib.closing(sqlite3.connect(int_path)) as db:
        db.execute(
            "CREATE TABLE interruption_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "interruption_id TEXT NOT NULL UNIQUE, "
            "conversation_id TEXT, "
            "agent_name TEXT, "
            "interruption_type TEXT NOT NULL, "
            "severity TEXT NOT NULL, "
            "detail TEXT)"
        )
        db.commit()


class DeadLoopHarnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        self.db_genai = root / "genai_events.db"
        self.db_int = root / "interruption_events.db"
        init_dbs(self.db_genai, self.db_int)
        self.mod = load_harness()
        self.mod.DB_GENAI = str(self.db_genai)
        self.mod.DB_INT = str(self.db_int)

    def _insert_genai(self, trace_id: str, conversation_id: str) -> None:
        with contextlib.closing(sqlite3.connect(self.db_genai)) as db:
            db.execute(
                "INSERT INTO genai_events (trace_id, conversation_id) VALUES (?, ?)",
                (trace_id, conversation_id),
            )
            db.commit()

    def _insert_int(
        self,
        int_id: str,
        conversation_id: str,
        int_type: str = "dead_loop",
        severity: str = "critical",
        detail: str = "repeated tool call",
        agent_name: str = "TestAgent",
    ) -> None:
        with contextlib.closing(sqlite3.connect(self.db_int)) as db:
            db.execute(
                "INSERT INTO interruption_events "
                "(interruption_id, conversation_id, agent_name, interruption_type, severity, detail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (int_id, conversation_id, agent_name, int_type, severity, detail),
            )
            db.commit()

    def test_defaults_point_to_genai_events_db(self):
        self.assertTrue(load_harness().DB_GENAI.endswith("/genai_events.db"))

    def test_stale_other_conversation_and_other_type_cannot_pass(self):
        cid = "conv-current"
        self._insert_int("old-1", cid, int_type="dead_loop", detail="stale")
        prompts = []

        def fake_send(_key, _url, msg, **_kwargs):
            prompts.append(msg)
            rid = f"resp-{len(prompts)}"
            self._insert_genai(rid, cid)
            if len(prompts) == 1:
                self._insert_int("new-other-conv", "conv-other", int_type="dead_loop")
                self._insert_int("new-other-type", cid, int_type="auth_error")
            return 200, json.dumps({"id": rid, "choices": [{"message": {"content": "ok"}}]})

        with mock.patch.object(self.mod, "send_request", side_effect=fake_send), mock.patch.object(
            self.mod.time, "sleep", return_value=None
        ):
            _, result = self.mod.run_dead_loop_test("k", "https://unused.invalid/", rounds=2, interval=0)

        self.assertEqual(len(set(prompts)), 1)
        self.assertFalse(result["passed"])
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["conversation_events"], [])

    def test_new_matching_dead_loop_passes_and_second_run_is_independent(self):
        seen_prompts = []

        def make_sender(cid: str, emit_dead_loop: bool):
            def fake_send(_key, _url, msg, **_kwargs):
                seen_prompts.append(msg)
                rid = f"resp-{len(seen_prompts)}"
                self._insert_genai(rid, cid)
                if emit_dead_loop and len(seen_prompts) == 2:
                    self._insert_int("int-run1", cid, int_type="dead_loop")
                return 200, json.dumps({"id": rid, "choices": [{"message": {"content": "ok"}}]})

            return fake_send

        with mock.patch.object(self.mod, "send_request", side_effect=make_sender("conv-run1", True)), mock.patch.object(
            self.mod.time, "sleep", return_value=None
        ):
            _, res1 = self.mod.run_dead_loop_test("k", "https://unused.invalid/", rounds=2, interval=0)

        self.assertTrue(res1["passed"])
        self.assertEqual(res1["status"], "passed")
        self.assertEqual(res1["new_dead_loops"], 1)
        self.assertEqual(len(res1["conversation_events"]), 1)

        with mock.patch.object(self.mod, "send_request", side_effect=make_sender("conv-run2", False)), mock.patch.object(
            self.mod.time, "sleep", return_value=None
        ):
            _, res2 = self.mod.run_dead_loop_test("k", "https://unused.invalid/", rounds=2, interval=0)

        self.assertEqual(len(set(seen_prompts)), 2)
        self.assertFalse(res2["passed"])
        self.assertEqual(res2["status"], "inconclusive")
        self.assertEqual(res2["new_dead_loops"], 0)
        self.assertEqual(res2["conversation_events"], [])

    def test_delayed_match_returns_final_poll_result(self):
        cid = "conv-delayed"
        calls = 0

        def fake_send(_key, _url, _msg, **_kwargs):
            nonlocal calls
            calls += 1
            rid = f"resp-delayed-{calls}"
            self._insert_genai(rid, cid)
            return 200, json.dumps({"id": rid, "choices": [{"message": {"content": "ok"}}]})

        wait_polls = 0

        def fake_sleep(secs):
            nonlocal wait_polls
            if secs > 0:
                wait_polls += 1
                if wait_polls == 2:
                    self._insert_int("int-delayed", cid, int_type="dead_loop")

        buf = io.StringIO()
        with mock.patch.object(self.mod, "send_request", side_effect=fake_send), mock.patch.object(
            self.mod.time, "sleep", side_effect=fake_sleep
        ), contextlib.redirect_stdout(buf):
            _, result = self.mod.run_dead_loop_test("k", "https://unused.invalid/", rounds=2, interval=0)

        self.assertIn("TEST PASSED (delayed)", buf.getvalue())
        self.assertTrue(result["passed"])
        self.assertEqual(result["status"], "passed")
        self.assertEqual(len(result["conversation_events"]), 1)

    def test_missing_baseline_unresolved_and_ambiguous_identity_are_inconclusive(self):
        missing_int = self.db_int.parent / "missing_int.db"
        self.mod.DB_INT = str(missing_int)
        _, res_missing = self.mod.run_dead_loop_test("k", "https://unused.invalid/", rounds=1, interval=0)
        self.assertFalse(missing_int.exists())
        self.assertFalse(res_missing["passed"])
        self.assertEqual(res_missing["status"], "inconclusive")

        self.mod.DB_INT = str(self.db_int)
        self._insert_int("existing", "conv-a", int_type="dead_loop")

        # Unresolved identity (no matching genai_events)
        def send_no_genai(_key, _url, _msg, **_kwargs):
            return 200, json.dumps({"id": "resp-untracked", "choices": [{"message": {"content": "ok"}}]})

        with mock.patch.object(self.mod, "send_request", side_effect=send_no_genai), mock.patch.object(
            self.mod.time, "sleep", return_value=None
        ):
            _, res_unres = self.mod.run_dead_loop_test("k", "https://unused.invalid/", rounds=1, interval=0)
        self.assertFalse(res_unres["passed"])
        self.assertEqual(res_unres["status"], "inconclusive")

        # Ambiguous identity (two response_ids map to two different conversation_ids)
        round_idx = 0

        def send_ambiguous(_key, _url, _msg, **_kwargs):
            nonlocal round_idx
            round_idx += 1
            rid = f"resp-ambig-{round_idx}"
            cid = f"conv-{round_idx}"
            self._insert_genai(rid, cid)
            self._insert_int(f"int-{round_idx}", cid, int_type="dead_loop")
            return 200, json.dumps({"id": rid, "choices": [{"message": {"content": "ok"}}]})

        with mock.patch.object(self.mod, "send_request", side_effect=send_ambiguous), mock.patch.object(
            self.mod.time, "sleep", return_value=None
        ):
            _, res_ambig = self.mod.run_dead_loop_test("k", "https://unused.invalid/", rounds=2, interval=0)
        self.assertFalse(res_ambig["passed"])
        self.assertEqual(res_ambig["status"], "inconclusive")
        self.assertIn("ambiguous", res_ambig["error"])

    def _send_ids(self, mapping, calls=None):
        """Build a fake send_request returning response ids rid-1..rid-N.

        mapping: {rid: conversation_id or None}; None leaves the id not ingested.
        """
        counter = {"n": 0}
        ids = list(mapping)

        def fake_send(_key, _url, _msg, **_kwargs):
            rid = ids[counter["n"]]
            counter["n"] += 1
            if calls is not None:
                calls.append(rid)
            return 200, json.dumps({"id": rid, "choices": [{"message": {"content": "ok"}}]})

        return fake_send

    def test_resolver_requires_full_response_id_coverage(self):
        self._insert_genai("r1", "conv-a")
        self._insert_genai("r2", "conv-a")

        cid, error, retryable = self.mod.resolve_conversation_id(["r1", "r2", "r3"])
        self.assertIsNone(cid)
        self.assertIn("partial", error)
        self.assertIn("2/3", error)
        self.assertTrue(retryable)

        self._insert_genai("r3", "conv-a")
        self.assertEqual(
            self.mod.resolve_conversation_id(["r1", "r2", "r3"]), ("conv-a", None, False)
        )

        # Duplicate IDs count once.
        self.assertEqual(
            self.mod.resolve_conversation_id(["r1", "r1", "r2", "r3"]), ("conv-a", None, False)
        )

        # IDs split across conversations are final, not retryable.
        self._insert_genai("r4", "conv-b")
        cid, error, retryable = self.mod.resolve_conversation_id(["r1", "r4"])
        self.assertIsNone(cid)
        self.assertIn("ambiguous", error)
        self.assertFalse(retryable)

        cid, error, retryable = self.mod.resolve_conversation_id(["never-seen"])
        self.assertIsNone(cid)
        self.assertTrue(retryable)

    def test_first_poll_partial_coverage_does_not_pass_early(self):
        """Only 1 of 5 IDs is stored in A (with a new DeadLoop); the rest land in B."""
        ids = ["p1", "p2", "p3", "p4", "p5"]
        fake_send = self._send_ids({rid: None for rid in ids})
        wait_polls = 0

        def fake_sleep(secs):
            nonlocal wait_polls
            if secs <= 0:
                return
            wait_polls += 1
            if wait_polls == 1:
                self._insert_genai("p1", "conv-a")
                self._insert_int("int-a", "conv-a", int_type="dead_loop")
            elif wait_polls == 2:
                for rid in ids[1:]:
                    self._insert_genai(rid, "conv-b")

        buf = io.StringIO()
        with mock.patch.object(self.mod, "send_request", side_effect=fake_send), mock.patch.object(
            self.mod.time, "sleep", side_effect=fake_sleep
        ), contextlib.redirect_stdout(buf):
            _, result = self.mod.run_dead_loop_test("k", "https://unused.invalid/", rounds=5, interval=0)

        self.assertNotIn("TEST PASSED", buf.getvalue())
        self.assertFalse(result["passed"])
        self.assertEqual(result["status"], "inconclusive")
        self.assertIn("ambiguous", result["error"])
        self.assertEqual(result["conversation_events"], [])

    def test_partial_coverage_uses_bounded_retry_and_can_pass_delayed(self):
        """4 of 5 IDs visible in A, alert not yet there; retry sees the 5th row and the alert."""
        ids = ["q1", "q2", "q3", "q4", "q5"]
        fake_send = self._send_ids({rid: None for rid in ids})
        wait_polls = 0

        def fake_sleep(secs):
            nonlocal wait_polls
            if secs <= 0:
                return
            wait_polls += 1
            if wait_polls == 1:
                for rid in ids[:4]:
                    self._insert_genai(rid, "conv-a")
            elif wait_polls == 2:
                self._insert_genai("q5", "conv-a")
                self._insert_int("int-late", "conv-a", int_type="dead_loop")

        buf = io.StringIO()
        with mock.patch.object(self.mod, "send_request", side_effect=fake_send), mock.patch.object(
            self.mod.time, "sleep", side_effect=fake_sleep
        ), contextlib.redirect_stdout(buf):
            _, result = self.mod.run_dead_loop_test("k", "https://unused.invalid/", rounds=5, interval=0)

        self.assertEqual(wait_polls, 2)
        self.assertIn("TEST PASSED (delayed)", buf.getvalue())
        self.assertTrue(result["passed"])
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["conversation_id"], "conv-a")

    def test_partial_coverage_never_arriving_is_inconclusive_after_one_retry(self):
        ids = ["s1", "s2", "s3", "s4", "s5"]
        fake_send = self._send_ids({rid: None for rid in ids})
        for rid in ids[:4]:
            self._insert_genai(rid, "conv-a")
        sleeps = []

        with mock.patch.object(self.mod, "send_request", side_effect=fake_send), mock.patch.object(
            self.mod.time, "sleep", side_effect=sleeps.append
        ), contextlib.redirect_stdout(io.StringIO()):
            _, result = self.mod.run_dead_loop_test("k", "https://unused.invalid/", rounds=5, interval=0)

        self.assertEqual([s for s in sleeps if s > 0], [15, 15])
        self.assertFalse(result["passed"])
        self.assertEqual(result["status"], "inconclusive")
        self.assertIn("partial", result["error"])

    def test_full_coverage_without_alert_still_retries_once(self):
        """Fully covered conversation with no alert yet gets the same bounded retry."""
        ids = ["t1", "t2", "t3"]
        fake_send = self._send_ids({rid: None for rid in ids})
        for rid in ids:
            self._insert_genai(rid, "conv-a")
        sleeps = []

        with mock.patch.object(self.mod, "send_request", side_effect=fake_send), mock.patch.object(
            self.mod.time, "sleep", side_effect=sleeps.append
        ), contextlib.redirect_stdout(io.StringIO()):
            _, result = self.mod.run_dead_loop_test("k", "https://unused.invalid/", rounds=3, interval=0)

        self.assertEqual([s for s in sleeps if s > 0], [15, 15])
        self.assertEqual(result["status"], "inconclusive")

    def test_replaced_interruption_db_is_inconclusive(self):
        """Same path, new file: an old matching row above the old MAX(id) must not pass."""
        self._insert_int("orig-1", "conv-x", int_type="auth_error")  # MAX(id)=1
        calls = []
        fake_send = self._send_ids({"u1": None, "u2": None}, calls)
        replaced = False

        def fake_sleep(secs):
            nonlocal replaced
            if secs <= 0 or replaced:
                return
            replaced = True
            self._insert_genai("u1", "conv-a")
            self._insert_genai("u2", "conv-a")
            root = self.db_int.parent
            new_db = root / "replacement.db"
            with contextlib.closing(sqlite3.connect(new_db)) as db:
                db.execute(
                    "CREATE TABLE interruption_events ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "interruption_id TEXT NOT NULL UNIQUE, "
                    "conversation_id TEXT, agent_name TEXT, "
                    "interruption_type TEXT NOT NULL, severity TEXT NOT NULL, detail TEXT)"
                )
                db.execute(
                    "INSERT INTO interruption_events "
                    "(interruption_id, conversation_id, agent_name, interruption_type, severity, detail) "
                    "VALUES ('pre-existing-1', 'conv-z', 'A', 'auth_error', 'low', 'd')"
                )
                db.execute(
                    "INSERT INTO interruption_events "
                    "(interruption_id, conversation_id, agent_name, interruption_type, severity, detail) "
                    "VALUES ('pre-existing-2', 'conv-a', 'A', 'dead_loop', 'critical', 'old row')"
                )
                db.commit()
            new_db.replace(self.db_int)

        buf = io.StringIO()
        with mock.patch.object(self.mod, "send_request", side_effect=fake_send), mock.patch.object(
            self.mod.time, "sleep", side_effect=fake_sleep
        ), contextlib.redirect_stdout(buf):
            _, result = self.mod.run_dead_loop_test("k", "https://unused.invalid/", rounds=2, interval=0)

        self.assertNotIn("TEST PASSED", buf.getvalue())
        self.assertFalse(result["passed"])
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["conversation_events"], [])
        self.assertIn("instance changed", result["error"])

    def test_replaced_interruption_db_with_same_anchor_row_is_still_rejected_by_identity(self):
        """Identity alone (st_dev, st_ino) must reject a replacement that copies the anchor row."""
        self._insert_int("orig-1", "conv-x", int_type="auth_error")
        baseline = self.mod.get_interruption_baseline()
        self.assertTrue(baseline["ok"])
        self.assertIsNotNone(baseline["db_identity"])
        self.assertEqual(baseline["anchor_id"], "orig-1")

        # Replace by a byte-for-byte copy, then add a matching row at id 2.
        copy = self.db_int.parent / "copy.db"
        copy.write_bytes(self.db_int.read_bytes())
        # Park the original so its inode stays allocated and the copy gets a new one.
        self.db_int.replace(self.db_int.parent / "original.db")
        copy.replace(self.db_int)
        self._insert_int("new-copy-2", "conv-a", int_type="dead_loop")

        result = self.mod.check_dead_loop_detected(baseline, "conv-a", wait=0)
        self.assertFalse(result["passed"])
        self.assertFalse(result["ok"])
        self.assertIn("instance changed", result["error"])
        self.assertFalse(result["retryable"])

    def test_same_instance_with_wal_sidecars_is_not_flagged(self):
        """Normal writes (including WAL mode sidecars) keep the file identity."""
        with contextlib.closing(sqlite3.connect(self.db_int)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        self._insert_int("orig-1", "conv-x", int_type="auth_error")
        baseline = self.mod.get_interruption_baseline()
        self._insert_int("new-1", "conv-a", int_type="dead_loop")

        result = self.mod.check_dead_loop_detected(baseline, "conv-a", wait=0)
        self.assertTrue(result["passed"])
        self.assertEqual(len(result["conversation_events"]), 1)

    def test_baseline_without_identity_is_inconclusive(self):
        legacy = {"ok": True, "error": None, "max_id": 0, "total": 0, "dead_loops": 0}
        result = self.mod.check_dead_loop_detected(legacy, "conv-a", wait=0)
        self.assertFalse(result["passed"])
        self.assertFalse(result["ok"])

    def test_cli_exit_code_is_zero_when_inconclusive(self):
        """Pre-#11370 convention: a valid run exits 0 whatever the verdict (verdict is printed)."""
        self.mod.DB_INT = str(self.db_int.parent / "missing.db")
        buf = io.StringIO()
        with mock.patch.object(
            sys, "argv", ["test_dead_loop.py", "--api-key", "k", "--rounds", "1", "--interval", "0"]
        ), contextlib.redirect_stdout(buf):
            self.mod.main()  # must return normally, no SystemExit
        self.assertIn("TEST INCONCLUSIVE", buf.getvalue())

    def test_cli_usage_error_exits_two(self):
        with mock.patch.object(sys, "argv", ["test_dead_loop.py"]), mock.patch.dict(
            self.mod.os.environ, {"DASHSCOPE_API_KEY": ""}
        ), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            self.mod.main()
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
