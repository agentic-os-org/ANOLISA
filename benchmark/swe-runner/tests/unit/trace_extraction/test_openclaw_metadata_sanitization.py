"""Run metadata strings must be sanitized before resolving OpenClaw traces."""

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


def test_whitespace_recorded_profile_dir_falls_back_to_run_local(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs={"case-a": "   "}))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.profile_dirs is None and len(_collect(tmp_path, meta)) == 1


def test_newline_recorded_profile_dir_falls_back_to_run_local(tmp_path: Path) -> None:
    profile = _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    recorded = {"case-a": f"{profile}\n"}
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs=recorded))
    assert TraceCollectionPlan.resolve(run_metadata_path=meta).profile_dirs is None
    assert len(_collect(tmp_path, meta)) == 1


def test_nul_recorded_profile_dir_falls_back_to_run_local(tmp_path: Path) -> None:
    profile = _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    recorded = {"case-a": f"{profile}\x00x"}
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs=recorded))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.profile_dirs is None and len(_collect(tmp_path, meta)) == 1


def test_tab_and_c1_recorded_profile_dirs_ignored(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    for recorded in ("\t", "bad\u0085dir", "\x7f"):
        meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs={"case-a": recorded}))
        plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
        assert plan.profile_dirs is None and len(_collect(tmp_path, meta)) == 1


def test_surrounding_spaces_trimmed_from_recorded_profile_dir(tmp_path: Path) -> None:
    profile = _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    recorded = {"case-a": f"  {profile}  "}
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs=recorded))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.profile_dirs == [profile] and len(_collect(tmp_path, meta)) == 1


def test_blank_recorded_dir_without_fallback_keeps_error(tmp_path: Path) -> None:
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs={"case-a": "   "}))
    with pytest.raises(ExtractionError, match="openclaw_profile_dirs"):
        TraceCollectionPlan.resolve(run_metadata_path=meta)
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    assert TraceCollectionPlan.resolve(run_metadata_path=meta).profile_dirs is None


def test_newline_recorded_dir_without_fallback_keeps_error(tmp_path: Path) -> None:
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, openclaw_profile_dirs={"case-a": "bad\n"}))
    with pytest.raises(ExtractionError, match="openclaw_profile_dirs"):
        TraceCollectionPlan.resolve(run_metadata_path=meta)
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    assert len(_collect(tmp_path, meta)) == 1


def test_mixed_valid_and_invalid_recorded_dirs_keep_valid(tmp_path: Path) -> None:
    profile_b = _profile(tmp_path / "openclaw-profiles", "case-b", "sess-b")
    recorded = {"case-a": "bad\n", "case-b": f" {profile_b} "}
    meta = _meta(tmp_path, _payload({"case-b": "sess-b"}, openclaw_profile_dirs=recorded))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.profile_dirs == [profile_b] and plan.session_ids == {"sess-b"}


def test_whitespace_around_session_id_value_trimmed(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    meta = _meta(tmp_path, _payload({"case-a": "  sess-new  "}))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.session_ids == {"sess-new"} and len(_collect(tmp_path, meta)) == 1


def test_whitespace_around_session_instance_key_trimmed(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    meta = _meta(tmp_path, _payload({"  case-a  ": "sess-new"}))
    files = _collect(tmp_path, meta)
    assert len(files) == 1 and json.loads(files[0].read_text(encoding="utf-8"))["issue_id"] == "case-a"


def test_newline_in_session_id_value_is_ignored(tmp_path: Path) -> None:
    meta = _meta(tmp_path, _payload({"case-a": "sess-new\n"}))
    with pytest.raises(ExtractionError, match="requires session_ids"):
        TraceCollectionPlan.resolve(run_metadata_path=meta)


def test_nul_in_session_id_value_is_ignored(tmp_path: Path) -> None:
    meta = _meta(tmp_path, _payload({"case-a": "sess-new\x00"}))
    with pytest.raises(ExtractionError, match="requires session_ids"):
        TraceCollectionPlan.resolve(run_metadata_path=meta)


def test_mixed_valid_and_invalid_session_ids_keep_valid(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-b", "sess-ok")
    meta = _meta(tmp_path, _payload({"case-a": "sess-new\n", "case-b": "sess-ok"}))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.session_ids == {"sess-ok"} and plan.source_plan.session_instances == {"sess-ok": "case-b"}


def test_whitespace_around_instance_ids_trimmed(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, instance_ids=[" case-a ", "case-b"]))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.instance_ids == {"case-a", "case-b"} and len(_collect(tmp_path, meta)) == 1


def test_newline_and_nul_instance_ids_ignored(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-c", "sess-c")
    ids = ["case-a\n", "case-b\x00", " case-c "]
    meta = _meta(tmp_path, _payload({"case-c": "sess-c"}, instance_ids=ids))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.instance_ids == {"case-c"} and len(_collect(tmp_path, meta)) == 1


def test_blank_instance_ids_ignored(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    meta = _meta(tmp_path, _payload({"case-a": "sess-new"}, instance_ids=["", "   ", "\t", "case-a"]))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta)
    assert plan.instance_ids == {"case-a"} and plan.session_ids == {"sess-new"}


def test_non_string_metadata_entries_ignored(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    payload = _payload({" case-a ": " sess-new ", "case-b": None}, instance_ids=[" case-a ", 5, None])
    plan = TraceCollectionPlan.resolve(run_metadata_path=_meta(tmp_path, payload))
    assert plan.instance_ids == {"case-a"} and plan.session_ids == {"sess-new"}


def test_explicit_string_profiles_dir_with_sanitized_session_id(tmp_path: Path) -> None:
    _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    root = tmp_path / "openclaw-profiles"
    meta = _meta(tmp_path, _payload({"case-a": " sess-new "}))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta, openclaw_profiles_dir=str(root))
    assert plan.profiles_root == root and plan.session_ids == {"sess-new"} and len(_collect(tmp_path, meta)) == 1


def test_explicit_path_profiles_dir_overrides_invalid_recorded_dirs(tmp_path: Path) -> None:
    profile = _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    payload = _payload({"case-a": " sess-new "}, openclaw_profile_dirs={"case-a": f"{profile}\n"})
    plan = TraceCollectionPlan.resolve(run_metadata_path=_meta(tmp_path, payload), openclaw_profiles_dir=profile)
    assert plan.profiles_root == profile and plan.profile_dirs is None and plan.session_ids == {"sess-new"}


def test_blank_explicit_profiles_dir_rejected_then_valid_resolves(tmp_path: Path) -> None:
    profile = _profile(tmp_path / "openclaw-profiles", "case-a", "sess-new")
    with pytest.raises(ExtractionError, match="Invalid openclaw_profiles_dir"):
        TraceCollectionPlan.resolve(start="1", end="2", openclaw_profiles_dir="   ")
    meta = _meta(tmp_path, _payload({"case-a": " sess-new "}))
    plan = TraceCollectionPlan.resolve(run_metadata_path=meta, openclaw_profiles_dir=str(profile))
    assert plan.profiles_root == profile and plan.session_ids == {"sess-new"}
