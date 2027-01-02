"""Validate raw OpenClaw metadata paths and identifiers before trimming."""

import json
from pathlib import Path

import pytest

from swe_runner.agents.openclaw.identifiers import build_openclaw_agent_id
from swe_runner.trace_extraction.helpers import ExtractionError
from swe_runner.trace_extraction.plan import TraceCollectionPlan


def _profile(root: Path, case: str, session: str, tokens: int = 42) -> Path:
    profile = root / case
    folder = profile / "agents" / build_openclaw_agent_id(case) / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    rows = [{"type": "session", "id": session}, {"role": "user", "content": f"Issue ID: {case}"}, {"role": "assistant", "usage": {"input": tokens, "output": 1}}]
    (folder / f"{session}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return profile


def _meta(tmp_path: Path, payload: dict[str, object]) -> Path:
    path = tmp_path / "run_metadata.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _payload(sessions: dict[str, str], **extra: object) -> dict[str, object]:
    return {"started_at_ns": 1, "ended_at_ns": 2, "session_ids": sessions, **extra}


def _collect(tmp_path: Path, meta: Path) -> list[Path]:
    return TraceCollectionPlan.resolve(run_metadata_path=meta).collect(tmp_path / "traces") or []


def test_recorded_profile_dir_nul_only_falls_back(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs={"case-a": "\x00"}))
    assert TraceCollectionPlan.resolve(run_metadata_path=meta).profile_dirs is None
    assert len(_collect(tmp_path, meta)) == 1


def test_recorded_profile_dir_c1_control_falls_back(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs={"case-a": "\u0085"}))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.profile_dirs is None and len(_collect(tmp_path, meta)) == 1


def test_recorded_profile_dir_del_control_falls_back(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs={"case-a": "\x7f"}))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.profile_dirs is None and len(_collect(tmp_path, meta)) == 1


def test_recorded_profile_dir_leading_newline_ignored_not_trimmed(tmp_path: Path) -> None:
    profile = _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    recorded = {"case-a": f"\n{profile}"}
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs=recorded))
    assert TraceCollectionPlan.resolve(run_metadata_path=meta).profile_dirs is None
    assert len(_collect(tmp_path, meta)) == 1


def test_recorded_profile_dir_trailing_newline_ignored_not_trimmed(tmp_path: Path) -> None:
    profile = _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    recorded = {"case-a": f"{profile}\n"}
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs=recorded))
    assert TraceCollectionPlan.resolve(run_metadata_path=meta).profile_dirs is None


def test_recorded_profile_dir_trailing_nul_ignored_not_trimmed(tmp_path: Path) -> None:
    profile = _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    recorded = {"case-a": f"{profile}\x00"}
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs=recorded))
    assert TraceCollectionPlan.resolve(run_metadata_path=meta).profile_dirs is None


def test_recorded_profile_dir_surrounding_spaces_trimmed_and_collected(tmp_path: Path) -> None:
    profile = _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    recorded = {"case-a": f" {profile} "}
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs=recorded))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.profile_dirs == [profile] and len(_collect(tmp_path, meta)) == 1


def test_recorded_profile_dir_tabs_ignored_not_trimmed(tmp_path: Path) -> None:
    profile = _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    recorded = {"case-a": f"\t{profile}\t"}
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs=recorded))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.profile_dirs is None and len(_collect(tmp_path, meta)) == 1


def test_session_id_with_trailing_space_trimmed_in_trace(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    meta = _meta(tmp_path, _payload({"case-a": " sess-new "}))
    files = _collect(tmp_path, meta)
    assert len(files) == 1 and json.loads(files[0].read_text(encoding="utf-8"))["session_id"] == "sess-new"


def test_instance_key_with_spaces_trimmed_in_trace(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    meta = _meta(tmp_path, _payload({"  case-a  ": "sess-new"}))
    files = _collect(tmp_path, meta)
    assert len(files) == 1 and json.loads(files[0].read_text(encoding="utf-8"))["issue_id"] == "case-a"


def test_duplicate_cleaned_session_keys_deduped(tmp_path: Path) -> None:
    sessions = {"case-a": " sess-new ", " case-a ": "sess-new"}
    plan = TraceCollectionPlan.resolve(run_metadata_path=_meta(tmp_path, _payload(sessions)))
    assert plan.session_ids == {"sess-new"} and plan.source_plan.session_instances == {"sess-new": "case-a"}


def test_duplicate_cleaned_session_values_rejected(tmp_path: Path) -> None:
    sessions = {"case-a": "sess-new", " case-b ": " sess-new "}
    with pytest.raises(ExtractionError, match="multiple instances"):
        TraceCollectionPlan.resolve(run_metadata_path=_meta(tmp_path, _payload(sessions)))


def test_blank_session_key_ignored_with_valid_entry(tmp_path: Path) -> None:
    sessions = {"   ": "s1", "case-a": " sess-new "}
    plan = TraceCollectionPlan.resolve(run_metadata_path=_meta(tmp_path, _payload(sessions)))
    assert plan.session_ids == {"sess-new"} and plan.source_plan.session_instances == {"sess-new": "case-a"}


def test_control_session_key_ignored_with_valid_entry(tmp_path: Path) -> None:
    sessions = {"bad\x00key": "s1", "case-a": " sess-new "}
    plan = TraceCollectionPlan.resolve(run_metadata_path=_meta(tmp_path, _payload(sessions)))
    assert plan.session_ids == {"sess-new"} and plan.source_plan.session_instances == {"sess-new": "case-a"}


def test_blank_recorded_profile_dir_with_valid_sibling_keeps_sibling(tmp_path: Path) -> None:
    profile_b = _profile(tmp_path / "openclaw-profiles", "case-b", "sess-b")
    recorded = {"case-a": "   ", "case-b": str(profile_b)}
    meta = _meta(tmp_path, _payload({"case-b": "sess-b"}, openclaw_profile_dirs=recorded))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.profile_dirs == [profile_b] and plan.session_ids == {"sess-b"}


def test_all_invalid_recorded_dirs_removed_with_run_local_fallback(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-a")
    _profile(tmp_path / "openclaw-profiles", "case-b", "sess-b")
    recorded = {"case-a": "bad\n", "case-b": "\x00"}
    meta = _meta(tmp_path, _payload({"case-a": "sess-a", "case-b": "sess-b"}, openclaw_profile_dirs=recorded))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.profile_dirs is None and len(_collect(tmp_path, meta)) == 2


def test_instance_ids_trimmed_and_deduped(tmp_path: Path) -> None:
    ids = [" case-a ", "case-a", " case-a "]
    plan = TraceCollectionPlan.resolve(run_metadata_path=_meta(tmp_path, _payload({"case-a": "s"}, instance_ids=ids)))
    assert plan.instance_ids == {"case-a"}


def test_explicit_string_relocated_root_collects_trimmed_session(tmp_path: Path) -> None:
    relocated = _profile(tmp_path / "relocated", "case-a", "sess-new", tokens=42)
    recorded = {"case-a": str(tmp_path / "stale" / "case-a")}
    meta = _meta(tmp_path, _payload({"case-a": " sess-new "}, openclaw_profile_dirs=recorded))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta, openclaw_profiles_dir=str(relocated.parent))
    assert plan.profiles_root == relocated.parent and plan.profile_dirs is None
    assert len(plan.collect(tmp_path / "traces") or []) == 1


def test_explicit_blank_profiles_dir_rejected_with_trimmed_metadata_ok(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    with pytest.raises(ExtractionError, match="Invalid openclaw_profiles_dir"):
        TraceCollectionPlan.resolve(start="1", end="2", openclaw_profiles_dir="   ")
    meta = _meta(tmp_path, _payload({"case-a": " sess-new "}))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta, openclaw_profiles_dir=str(tmp_path / "openclaw-profiles"))
    assert plan.session_ids == {"sess-new"}


def test_explicit_nul_profiles_dir_rejected_with_invalid_session_ignored(tmp_path: Path) -> None:
    root = tmp_path / "openclaw-profiles"
    with pytest.raises(ExtractionError, match="Invalid openclaw_profiles_dir"):
        TraceCollectionPlan.resolve(start="1", end="2", openclaw_profiles_dir=f"{root}\x00")
    meta = _meta(tmp_path, _payload({"case-a": "sess-new\n"}))
    with pytest.raises(ExtractionError, match="requires session_ids"):
        TraceCollectionPlan.resolve(run_metadata_path=meta, openclaw_profiles_dir=str(root))
