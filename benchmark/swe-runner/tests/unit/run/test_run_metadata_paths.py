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

"""Check instance ownership from persisted run metadata through trace collection."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from swe_runner.run.io.output_store import RunOutputStore, load_run_metadata
from swe_runner.run.io.run_metadata import RunMetadataSnapshot
from swe_runner.trace_extraction import ExtractionError, TraceCollectionPlan


def _session(profile: Path, session_id: str) -> None:
    folder = profile / "agents" / "local" / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    message = {"role": "assistant", "content": "recorded", "usage": {"input": 7}}
    (folder / f"{session_id}.jsonl").write_text(json.dumps(message) + "\n", encoding="utf-8")


def _write(store: RunOutputStore, ids: list[str], **mappings: dict[str, str]) -> Path:
    return store.write_run_metadata(
        RunMetadataSnapshot(
            started_at_ns=30,
            ended_at_ns=40,
            agent_name="openclaw",
            workers=1,
            instance_ids=ids,
            succeeded=len(ids),
            metadata_mappings=mappings,
        )
    )


def _exported(path: Path) -> list[tuple[str, str]]:
    files = TraceCollectionPlan.resolve(run_metadata_path=path).collect(path.parent / "analysis")
    assert files is not None
    records = [json.loads(file.read_bytes()) for file in files]
    return sorted((record["issue_id"], record["session_id"]) for record in records)


class TestRunMetadataPaths(TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_resume_does_not_export_sessions_outside_saved_instance_ids(self) -> None:
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                store = RunOutputStore(self.root / str(explicit))
                profiles = store.output_dir / "openclaw-profiles"
                sessions = {"kept": "s1", "outside": "s2"}
                for owner, session in sessions.items():
                    _session(profiles / owner, session)
                saved = {
                    "started_at_ns": 10,
                    "ended_at_ns": 20,
                    "instance_ids": ["kept"],
                    "session_ids": sessions,
                }
                if explicit:
                    saved["openclaw_profile_dirs"] = {case: str(profiles / case) for case in sessions}
                store.run_metadata_path.write_text(json.dumps(saved), encoding="utf-8")

                path = _write(store, ["new"])

                self.assertEqual(_exported(path), [("kept", "s1")])
                self.assertEqual(load_run_metadata(path)["instance_ids"], ["kept", "new"])

    def test_first_write_preserves_literal_profile_paths_and_case_ids(self) -> None:
        for index, (owner, other) in enumerate((("org/case", "org-case"), ("lib+v1", "lib_v1"), ("项目", "other"))):
            with self.subTest(owner=owner):
                store = RunOutputStore(self.root / str(index))
                profile = store.output_dir / "profiles with spaces" / "case one"
                _session(profile, "recorded")
                path = _write(
                    store,
                    [owner],
                    session_ids={owner: "recorded", other: "unrelated"},
                    openclaw_profile_dirs={owner: str(profile), other: "unused"},
                )

                payload = load_run_metadata(path)
                self.assertEqual(payload["openclaw_profile_dirs"], {owner: str(profile)})
                self.assertEqual(payload["session_ids"], {owner: "recorded"})
                self.assertEqual(_exported(path), [(owner, "recorded")])

    def test_unlisted_profile_cannot_block_resolution_of_a_valid_session(self) -> None:
        file = self.root / "regular-file"
        file.write_text("not a directory", encoding="utf-8")
        for index, invalid in enumerate((str(file), str(file / "child"), "invalid\npath")):
            with self.subTest(invalid=invalid):
                store = RunOutputStore(self.root / str(index))
                _session(store.output_dir / "openclaw-profiles" / "a", "bound")
                path = _write(store, ["a"], session_ids={"a": "bound"}, openclaw_profile_dirs={"other": invalid})

                self.assertEqual(_exported(path), [("a", "bound")])
                self.assertNotIn("openclaw_profile_dirs", load_run_metadata(path))

    def test_owned_invalid_profile_still_reaches_path_validation(self) -> None:
        store = RunOutputStore(self.root)
        for invalid in ("bad\npath", "bad\tpath"):
            with self.subTest(invalid=invalid):
                path = _write(store, ["a"], session_ids={"a": "bound"}, openclaw_profile_dirs={"a": invalid})

                self.assertEqual(load_run_metadata(path)["openclaw_profile_dirs"], {"a": invalid})
                with self.assertRaisesRegex(ExtractionError, "openclaw_profile_dirs"):
                    TraceCollectionPlan.resolve(run_metadata_path=path)

    def test_redo_cannot_redirect_an_unattempted_siblings_profile(self) -> None:
        store = RunOutputStore(self.root)
        original = self.root / "original"
        unrelated = self.root / "other"
        _session(original, "valid")
        _session(unrelated, "wrong")
        _write(store, ["a"], session_ids={"a": "valid"}, openclaw_profile_dirs={"a": str(original)})

        path = _write(store, ["b"], session_ids={"a": "wrong"}, openclaw_profile_dirs={"a": str(unrelated)})

        self.assertEqual(_exported(path), [("a", "valid")])
        self.assertEqual(load_run_metadata(path)["openclaw_profile_dirs"], {"a": str(original)})

    def test_unlisted_alias_cannot_create_a_duplicate_session_error(self) -> None:
        for owner in ("first", "last"):
            with self.subTest(owner=owner):
                store = RunOutputStore(self.root / owner)
                _session(store.output_dir / "openclaw-profiles" / owner, "shared")
                path = _write(store, [owner], session_ids={"first": "shared", "last": "shared"})

                self.assertEqual(_exported(path), [(owner, "shared")])

    def test_conflict_between_two_listed_owners_is_still_reported(self) -> None:
        store = RunOutputStore(self.root)
        for ids in (["a", "b"], ["b", "a"]):
            with self.subTest(ids=ids):
                path = _write(store, ids, session_ids={"a": "shared", "b": "shared"})

                with self.assertRaisesRegex(ExtractionError, "belongs to multiple instances"):
                    TraceCollectionPlan.resolve(run_metadata_path=path)

    def test_failed_redo_cannot_fall_back_to_an_unlisted_session(self) -> None:
        for extra in ("old", "other"):
            with self.subTest(extra=extra):
                store = RunOutputStore(self.root / extra)
                _write(store, ["a"], session_ids={"a": "old"})
                failed = RunMetadataSnapshot(50, 60, "openclaw", 1, ["a"], 0, {"session_ids": {"b": extra}})

                path = store.write_run_metadata(failed)

                with self.assertRaisesRegex(ExtractionError, "requires session_ids"):
                    TraceCollectionPlan.resolve(run_metadata_path=path)
                payload = load_run_metadata(path)
                self.assertNotIn("session_ids", payload)
                self.assertEqual((payload["attempt_count"], payload["failed"]), (2, 1))

    def test_legacy_profile_survives_two_writes_then_expires_on_retry(self) -> None:
        store = RunOutputStore(self.root)
        profile = self.root / "legacy location"
        _session(profile, "old")
        legacy = {"session_ids": {"a": "old"}, "openclaw_profile_dirs": {"a": str(profile)}}
        store.run_metadata_path.write_text(json.dumps(legacy), encoding="utf-8-sig")

        for case in ("b", "c"):
            path = _write(store, [case])
            self.assertEqual(_exported(path), [("a", "old")])
            self.assertIn("a", load_run_metadata(path)["instance_ids"])

        _session(store.output_dir / "openclaw-profiles" / "a", "fresh")
        path = _write(store, ["a"], session_ids={"a": "fresh"})

        self.assertNotIn("openclaw_profile_dirs", load_run_metadata(path))
        self.assertEqual(_exported(path), [("a", "fresh")])
