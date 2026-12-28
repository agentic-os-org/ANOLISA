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

"""Unit tests for TraceCollectionPlan resolve and collect logic."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents.openclaw.identifiers import build_openclaw_agent_id
from swe_runner.trace_extraction.helpers import ExtractionError
from swe_runner.trace_extraction.plan import TraceCollectionPlan


class TestResolveSkip:
    """Cases where resolve returns should_collect=False."""

    def test_no_inputs_returns_skip(self):
        plan = TraceCollectionPlan.resolve()
        assert plan.should_collect is False

    def test_no_start_no_metadata_returns_skip(self):
        plan = TraceCollectionPlan.resolve(start=None, end="now", run_metadata_path=None)
        assert plan.should_collect is False

    def test_skip_plan_collect_returns_none(self):
        plan = TraceCollectionPlan.resolve()
        result = plan.collect(Path("/tmp/traces"))
        assert result is None


class TestResolveWithStart:
    """Cases where --start is provided directly."""

    def test_start_epoch_seconds(self):
        plan = TraceCollectionPlan.resolve(start="1000", end="2000")
        assert plan.should_collect is True
        assert plan.start_ns == 1000 * 1_000_000_000
        assert plan.end_ns == 2000 * 1_000_000_000

    def test_start_with_end_now(self):
        plan = TraceCollectionPlan.resolve(start="1000")
        assert plan.should_collect is True
        assert plan.start_ns == 1000 * 1_000_000_000
        assert plan.end_ns > 0

    def test_start_with_openclaw_profiles_dir(self, tmp_path):
        profiles_dir = tmp_path / "openclaw-profiles"
        plan = TraceCollectionPlan.resolve(start="1000", end="2000", openclaw_profiles_dir=profiles_dir)
        assert plan.should_collect is True
        assert plan.profiles_root == profiles_dir
        assert plan.profile_dirs is None


class TestResolveWithMetadata:
    """Cases where --run-metadata is provided."""

    def test_metadata_provides_start_and_end(self, tmp_path):
        metadata_path = tmp_path / "run_metadata.json"
        metadata_path.write_text(json.dumps({
            "started_at_ns": 100,
            "ended_at_ns": 200,
            "instance_ids": ["inst-1"],
            "session_ids": {"inst-1": "sess-1"},
        }))

        plan = TraceCollectionPlan.resolve(run_metadata_path=metadata_path)

        assert plan.should_collect is True
        assert plan.source_name == "openclaw_jsonl"
        assert plan.start_ns == 100
        assert plan.end_ns == 200 + 10_000_000_000
        assert plan.instance_ids == {"inst-1"}
        assert plan.session_ids == {"sess-1"}

    @pytest.mark.parametrize("end", ["now", "NOW", "  Now\t"])
    def test_now_uses_the_recorded_end_and_checks_window_order(self, tmp_path, end):
        path = tmp_path / "run_metadata.json"
        metadata = {"started_at_ns": 100, "ended_at_ns": 200, "session_ids": {"a": "s1"}}
        path.write_text(json.dumps(metadata), encoding="utf-8")

        plan = TraceCollectionPlan.resolve(end=end, run_metadata_path=path)
        assert plan.end_ns == 200 + 10_000_000_000

        metadata["ended_at_ns"] = 99
        path.write_text(json.dumps(metadata), encoding="utf-8")
        with pytest.raises(ExtractionError, match="Trace window end"):
            TraceCollectionPlan.resolve(end=end, run_metadata_path=path)

    def test_metadata_with_profile_dirs(self, tmp_path):
        metadata_path = tmp_path / "run_metadata.json"
        metadata_path.write_text(json.dumps({
            "started_at_ns": 100,
            "ended_at_ns": 200,
            "instance_ids": ["inst-1"],
            "session_ids": {"inst-1": "sess-1"},
            "openclaw_profile_dirs": {"inst-1": "/tmp/profiles/inst-1"},
        }))

        plan = TraceCollectionPlan.resolve(run_metadata_path=metadata_path)
        assert plan.profile_dirs == [Path("/tmp/profiles/inst-1")]

    def test_metadata_profiles_root_defaults_to_parent(self, tmp_path):
        metadata_path = tmp_path / "run_metadata.json"
        metadata_path.write_text(json.dumps({
            "started_at_ns": 100,
            "ended_at_ns": 200,
            "instance_ids": ["inst-1"],
            "session_ids": {"inst-1": "sess-1"},
        }))

        plan = TraceCollectionPlan.resolve(run_metadata_path=metadata_path)
        assert plan.profiles_root == tmp_path / "openclaw-profiles"

    @pytest.mark.parametrize("recorded", [None, 42, "   ", "profile\n", "profile\x00suffix", "profile\u0085"])
    def test_invalid_recorded_profile_dir_uses_run_local_fallback(self, tmp_path, recorded):
        metadata_path = tmp_path / "run_metadata.json"
        profile = tmp_path / "openclaw-profiles" / "case-a"
        sessions_dir = profile / "agents" / build_openclaw_agent_id("case-a") / "sessions"
        sessions_dir.mkdir(parents=True)
        rows = [
            {"type": "session", "id": "sess-new"},
            {"role": "user", "content": "Issue ID: case-a"},
            {"role": "assistant", "usage": {"input": 42, "output": 1}},
        ]
        (sessions_dir / "sess-new.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        metadata = {
            "started_at_ns": 1,
            "ended_at_ns": 2,
            "session_ids": {"case-a": "sess-new"},
            "openclaw_profile_dirs": {"case-a": recorded},
        }
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

        plan = TraceCollectionPlan.resolve(run_metadata_path=metadata_path)

        assert plan.profile_dirs is None
        files = plan.collect(tmp_path / "traces")
        assert files is not None and len(files) == 1

    def test_mixed_redo_preserves_the_sibling_path_and_uses_validated_case_ids(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        sibling = Path(" sibling profile ")
        redo = tmp_path / "openclaw-profiles" / "case-a"
        for profile, case, session in [(sibling, "case-b", "retained"), (redo, "case-a", "after")]:
            sessions = profile / "agents" / build_openclaw_agent_id(case) / "sessions"
            sessions.mkdir(parents=True)
            (sessions / f"{session}.jsonl").write_text(
                json.dumps({"message": {"role": "assistant", "content": "recorded", "usage": {"input": 5}}}) + "\n",
                encoding="utf-8",
            )
        metadata_path = tmp_path / "run_metadata.json"
        metadata = {
            "started_at_ns": 1,
            "ended_at_ns": 2,
            "instance_ids": [" case-a ", " case-b ", "invalid\ncase"],
            "session_ids": {" case-a ": " after ", " case-b ": " retained ", "invalid\ncase": "ignored"},
            "openclaw_profile_dirs": {"case-a": "invalid\x00", "case-b": str(sibling)},
        }
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

        plan = TraceCollectionPlan.resolve(run_metadata_path=metadata_path)
        assert plan.profile_dirs == [sibling, redo]
        assert plan.instance_ids == {"case-a", "case-b"}
        files = plan.collect(tmp_path / "traces")
        assert files is not None and len(files) == 2
        payloads = [json.loads(path.read_bytes()) for path in files]
        assert {payload["issue_id"]: payload["session_id"] for payload in payloads} == {
            "case-a": "after",
            "case-b": "retained",
        }

    @pytest.mark.parametrize(
        ("field", "conflicting", "message"),
        [
            ("session_ids", {"case-a": "s1", " case-a ": "s2"}, "Duplicate OpenClaw instance"),
            ("session_ids", {"case-a": "s1", "case-b": " s1 "}, "belongs to multiple instances"),
            (
                "openclaw_profile_dirs",
                {"case-a": "profile-1", " case-a ": "profile-2"},
                "Duplicate OpenClaw profile mapping",
            ),
        ],
    )
    def test_metadata_rejects_ambiguous_normalized_mappings(
        self, tmp_path: Path, field: str, conflicting: dict[str, str], message: str
    ) -> None:
        path = tmp_path / "run_metadata.json"
        metadata = {"started_at_ns": 1, "ended_at_ns": 2, "session_ids": {"case-a": "s1"}, field: conflicting}
        path.write_text(json.dumps(metadata), encoding="utf-8")

        with pytest.raises(ExtractionError, match=message):
            TraceCollectionPlan.resolve(run_metadata_path=path)

    def test_explicit_profiles_dir_accepts_string(self, tmp_path):
        profiles_dir = tmp_path / "openclaw-profiles"

        plan = TraceCollectionPlan.resolve(start="1", end="2", openclaw_profiles_dir=str(profiles_dir))

        assert plan.profiles_root == profiles_dir

    @pytest.mark.parametrize("bad_id", ["   ", "case\n", "sess\x00"])
    def test_invalid_session_metadata_is_ignored(self, tmp_path, bad_id):
        metadata_path = tmp_path / "run_metadata.json"
        metadata = {"started_at_ns": 1, "ended_at_ns": 2, "session_ids": {"case-a": bad_id}}
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

        with pytest.raises(ExtractionError, match="requires session_ids"):
            TraceCollectionPlan.resolve(run_metadata_path=metadata_path)

    def test_metadata_ids_are_trimmed(self, tmp_path):
        metadata_path = tmp_path / "run_metadata.json"
        metadata = {
            "started_at_ns": 1,
            "ended_at_ns": 2,
            "instance_ids": [" case-a "],
            "session_ids": {" case-a ": " sess-new "},
        }
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

        plan = TraceCollectionPlan.resolve(run_metadata_path=metadata_path)

        assert plan.instance_ids == {"case-a"}
        assert plan.session_ids == {"sess-new"}

    def test_explicit_profiles_dir_overrides_default(self, tmp_path):
        metadata_path = tmp_path / "run_metadata.json"
        profiles_dir = tmp_path / "custom-profiles"
        metadata_path.write_text(json.dumps({
            "started_at_ns": 100,
            "ended_at_ns": 200,
            "instance_ids": ["inst-1"],
            "session_ids": {"inst-1": "sess-1"},
        }))

        plan = TraceCollectionPlan.resolve(
            run_metadata_path=metadata_path,
            openclaw_profiles_dir=profiles_dir,
        )
        assert plan.profiles_root == profiles_dir

    def test_explicit_profiles_dir_overrides_recorded_profile_dirs(self, tmp_path):
        metadata_path = tmp_path / "run_metadata.json"
        profiles_dir = tmp_path / "relocated-profiles"
        metadata_path.write_text(json.dumps({
            "started_at_ns": 100,
            "ended_at_ns": 200,
            "instance_ids": ["inst-1"],
            "session_ids": {"inst-1": "sess-1"},
            "openclaw_profile_dirs": {"inst-1": str(tmp_path / "old-profiles" / "inst-1")},
        }))

        plan = TraceCollectionPlan.resolve(
            run_metadata_path=metadata_path,
            openclaw_profiles_dir=profiles_dir,
        )
        assert plan.profiles_root == profiles_dir
        assert plan.profile_dirs is None
        assert plan.instance_ids == {"inst-1"}
        assert plan.session_ids == {"sess-1"}


class TestResolveErrors:
    """Error cases in resolve."""

    def test_end_without_start_or_metadata_raises(self):
        with pytest.raises(ExtractionError, match="--end requires --start or --run-metadata"):
            TraceCollectionPlan.resolve(end="1000")

    def test_openclaw_profiles_dir_without_start_or_metadata_raises(self, tmp_path):
        with pytest.raises(ExtractionError, match="--openclaw-profiles-dir requires --start or --run-metadata"):
            TraceCollectionPlan.resolve(openclaw_profiles_dir=tmp_path / "openclaw-profiles")

    def test_end_less_than_start_raises(self):
        with pytest.raises(ExtractionError, match="end must be greater than or equal to start"):
            TraceCollectionPlan.resolve(start="2000", end="1000")

    def test_missing_session_ids_in_metadata_raises(self, tmp_path):
        metadata_path = tmp_path / "run_metadata.json"
        metadata_path.write_text(json.dumps({
            "started_at_ns": 100,
            "ended_at_ns": 200,
            "instance_ids": ["inst-1"],
        }))

        with pytest.raises(ExtractionError, match="requires session_ids"):
            TraceCollectionPlan.resolve(run_metadata_path=metadata_path)

    def test_invalid_metadata_json_raises(self, tmp_path):
        metadata_path = tmp_path / "run_metadata.json"
        metadata_path.write_text("not json")

        with pytest.raises(ExtractionError, match="Failed to load run metadata"):
            TraceCollectionPlan.resolve(run_metadata_path=metadata_path)

    def test_metadata_not_a_dict_raises(self, tmp_path):
        metadata_path = tmp_path / "run_metadata.json"
        metadata_path.write_text(json.dumps([1, 2, 3]))

        with pytest.raises(ExtractionError, match="must be a JSON object"):
            TraceCollectionPlan.resolve(run_metadata_path=metadata_path)

    @pytest.mark.parametrize("field", ["started_at_ns", "ended_at_ns"])
    @pytest.mark.parametrize("value", [True, False])
    def test_metadata_rejects_boolean_timestamps(self, tmp_path, field, value):
        metadata_path = tmp_path / "run_metadata.json"
        metadata = {
            "started_at_ns": 1_700_000_000_000_000_000,
            "ended_at_ns": 1_700_000_001_000_000_000,
            "session_ids": {"inst-1": "sess-1"},
        }
        metadata[field] = value
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

        with pytest.raises(ExtractionError, match=rf"{field} must be an integer nanosecond timestamp"):
            TraceCollectionPlan.resolve(run_metadata_path=metadata_path)

    def test_explicit_bounds_override_boolean_metadata(self, tmp_path):
        metadata_path = tmp_path / "run_metadata.json"
        metadata_path.write_text(
            json.dumps({"started_at_ns": True, "ended_at_ns": False, "session_ids": {"inst-1": "sess-1"}}),
            encoding="utf-8",
        )

        plan = TraceCollectionPlan.resolve(start="1000", end="2000", run_metadata_path=metadata_path)

        assert (plan.start_ns, plan.end_ns) == (1_000_000_000_000, 2_000_000_000_000)


class TestCollect:
    """Test the collect() method delegates correctly."""

    def test_metadata_keeps_instances_separate_when_agent_ids_collide(self, tmp_path):
        sessions = {"lib.v1__demo-1": "first", "lib-v1__demo-1": "second"}
        metadata = tmp_path / "run_metadata.json"
        metadata.write_text(json.dumps({"started_at_ns": 1, "ended_at_ns": 2, "session_ids": sessions}))
        for instance, session in sessions.items():
            profile = tmp_path / "openclaw-profiles" / instance
            folder = profile / "agents" / build_openclaw_agent_id(instance) / "sessions"
            folder.mkdir(parents=True)
            records = [
                {"type": "session", "id": session},
                {"role": "user", "content": "Fix the test."},
                {"role": "assistant", "usage": {"input": 12, "output": 3}},
            ]
            (folder / "session.jsonl").write_text("".join(json.dumps(row) + "\n" for row in records))

        files = TraceCollectionPlan.resolve(run_metadata_path=metadata).collect(tmp_path / "traces")
        assert files is not None and len(files) == 2
        for path in files:
            trace = json.loads(path.read_text(encoding="utf-8"))
            assert trace["issue_id"] == path.parent.name
            assert sessions[trace["issue_id"]] == trace["session_id"]

    def test_metadata_rejects_a_session_shared_by_two_instances(self, tmp_path):
        metadata = tmp_path / "run_metadata.json"
        metadata.write_text(json.dumps({"started_at_ns": 1, "session_ids": {"case-a": "same", "case-b": "same"}}))
        with pytest.raises(ExtractionError, match="multiple instances"):
            TraceCollectionPlan.resolve(run_metadata_path=metadata)

    def test_collect_calls_record_function(self, tmp_path):
        metadata_path = tmp_path / "run_metadata.json"
        metadata_path.write_text(json.dumps({
            "started_at_ns": 100,
            "ended_at_ns": 200,
            "instance_ids": ["inst-1"],
            "session_ids": {"inst-1": "sess-1"},
        }))
        plan = TraceCollectionPlan.resolve(run_metadata_path=metadata_path)

        trace_root = tmp_path / "traces"
        with patch(
            "swe_runner.trace_extraction.openclaw_source.record_openclaw_jsonl_traces_in_window",
            return_value=[trace_root / "inst-1" / "trace1.json"],
        ) as mock_record:
            result = plan.collect(trace_root)

        assert result == [trace_root / "inst-1" / "trace1.json"]
        mock_record.assert_called_once_with(
            start_ns=100,
            end_ns=200 + 10_000_000_000,
            profiles_root=(tmp_path / "openclaw-profiles").expanduser(),
            profile_dirs=None,
            trace_root=trace_root,
            instance_ids={"inst-1"},
            session_ids={"sess-1"},
            session_instances={"sess-1": "inst-1"},
        )

    def test_explicit_profiles_dir_collects_relocated_session_over_recorded_paths(self, tmp_path):
        import shutil

        from typer.testing import CliRunner

        from swe_runner.cli import app

        def write_session(root: Path, profile_name: str, session_id: str, input_tokens: int) -> Path:
            profile = root / profile_name
            folder = profile / "agents" / build_openclaw_agent_id(profile_name) / "sessions"
            folder.mkdir(parents=True)
            records = [
                {"type": "session", "id": session_id},
                {"role": "user", "content": "Fix the test."},
                {"role": "assistant", "usage": {"input": input_tokens, "output": 3}},
            ]
            (folder / f"{session_id}.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in records), encoding="utf-8"
            )
            return profile

        stale_root = tmp_path / "stale-profiles"
        relocated_root = tmp_path / "relocated-profiles"
        stale_profile = write_session(stale_root, "inst-1", "sess-1", input_tokens=10)
        write_session(relocated_root, "inst-1", "sess-1", input_tokens=42)
        write_session(relocated_root, "other-case", "unrelated-session", input_tokens=99)

        metadata = tmp_path / "run_metadata.json"
        metadata.write_text(
            json.dumps({
                "started_at_ns": 1,
                "ended_at_ns": 2,
                "instance_ids": ["inst-1"],
                "session_ids": {"inst-1": "sess-1"},
                "openclaw_profile_dirs": {"inst-1": str(stale_profile)},
            }),
            encoding="utf-8",
        )

        cli = CliRunner()
        dry = cli.invoke(
            app,
            [
                "analyze-traces",
                "--dry-run",
                "--run-metadata",
                str(metadata),
                "--openclaw-profiles-dir",
                str(relocated_root),
            ],
        )
        assert dry.exit_code == 0, dry.output
        preview = json.loads(dry.output)["collection_plan"]
        assert preview["profiles_root"] == str(relocated_root)
        assert preview["profile_dirs"] is None

        out_dir = tmp_path / "out"
        live = cli.invoke(
            app,
            [
                "analyze-traces",
                "--run-metadata",
                str(metadata),
                "--openclaw-profiles-dir",
                str(relocated_root),
                "--output",
                str(out_dir),
            ],
        )
        assert live.exit_code == 0, live.output
        detail_csv = (out_dir / "analyze-traces" / "trace_details" / "inst-1.csv").read_text(encoding="utf-8")
        assert ",42," in detail_csv
        assert ",10," not in detail_csv
        assert not (out_dir / "analyze-traces" / "trace_details" / "other-case.csv").exists()

        # When the recorded old profile path no longer exists, collection still succeeds from the override root.
        shutil.rmtree(stale_root)
        files = TraceCollectionPlan.resolve(
            run_metadata_path=metadata,
            openclaw_profiles_dir=relocated_root,
        ).collect(tmp_path / "relocated-only-traces")
        assert files is not None and len(files) == 1
        trace = json.loads(files[0].read_text(encoding="utf-8"))
        assert trace["issue_id"] == "inst-1"
        assert trace["session_id"] == "sess-1"
        assert trace["total_input_tokens"] == 42
