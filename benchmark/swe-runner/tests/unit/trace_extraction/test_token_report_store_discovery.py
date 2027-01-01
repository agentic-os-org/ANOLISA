"""Token report files must not turn into extra SQLite stores on the next scan."""

import json
import sqlite3
from pathlib import Path

import pytest

from swe_runner.trace_extraction.openclaw_sqlite import build_usage_report, read_profiles_usage


def _store(path: Path, tokens: int = 10, aggregate: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    usage = {"input": tokens, "output": 1, "cacheRead": 2}
    with sqlite3.connect(path) as db:
        db.executescript("CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT);"
                         "CREATE TABLE trajectory_runtime_events (event_json TEXT);")
        db.execute("INSERT INTO transcript_events VALUES ('s', 1, ?)", (json.dumps({"message": {"role": "assistant", "usage": usage}}),))
        if aggregate:
            db.execute("INSERT INTO trajectory_runtime_events VALUES (?)", (json.dumps({"type": "model.completed", "data": {"usage": {**usage, "total": tokens + 3}}}),))
    return path


def _slot(root: Path, agent: str) -> Path:
    return root / "task" / "agents" / agent / "agent" / "openclaw-agent.sqlite"


def _setup(tmp_path: Path, tokens: int = 10, aggregate: bool = True) -> Path:
    root = tmp_path / "profiles"
    _store(_slot(root, "main"), tokens, aggregate)
    return root


def _report(path: Path, arm: str = "daily") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": 1, "arm": arm}), encoding="utf-8")
    return path


def _raw_slot(root: Path, agent: str, content: bytes) -> Path:
    path = _slot(root, agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _link(link: Path, target: Path | str, hard: bool = False, directory: bool = False) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.hardlink_to(target) if hard else link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        pytest.skip(f"links unavailable: {exc}")


def test_new_agent_report_at_store_slot_keeps_profile_readable(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    _report(_slot(root, "aux"))
    assert build_usage_report(arm="daily", profiles_root=root)["totals"]["instances"] == 1


def test_empty_agent_report_at_store_slot_keeps_profile_readable(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    _slot(root, "aux").parent.mkdir(parents=True)
    _report(_slot(root, "aux"))
    assert build_usage_report(arm="daily", profiles_root=root)["totals"]["requests"] == 1


def test_report_under_store_slot_directory_is_not_a_store(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    _report(_slot(root, "aux") / "report.json")
    report = build_usage_report(arm="daily", profiles_root=root)
    assert report["totals"]["instances"] == 1 and report["totals"]["prompt_tokens"] == 12


def test_dangling_output_link_written_report_is_not_a_store(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    link = _slot(root, "aux").with_name("report.json")
    _link(link, _slot(root, "aux").name)
    _report(link.resolve())
    assert build_usage_report(arm="daily", profiles_root=root)["totals"]["instances"] == 1


def test_linked_auxiliary_agent_report_is_not_a_store(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    external = tmp_path / "external"
    _link(root / "task" / "agents" / "aux", external, directory=True)
    _report(external / "agent" / "openclaw-agent.sqlite")
    assert build_usage_report(arm="daily", profiles_root=root)["totals"]["instances"] == 1


def test_linked_agents_directory_report_is_not_a_store(tmp_path: Path) -> None:
    external = tmp_path / "external-agents"
    _store(external / "main" / "agent" / "openclaw-agent.sqlite")
    _link(tmp_path / "profiles" / "task" / "agents", external, directory=True)
    _report(external / "aux" / "agent" / "openclaw-agent.sqlite")
    report = build_usage_report(arm="daily", profiles_root=tmp_path / "profiles")
    assert report["totals"]["instances"] == 1 and report["totals"]["prompt_tokens"] == 12


def test_normal_sibling_report_still_allowed_with_slot_report(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    _report(_slot(root, "aux").with_name("report.json"))
    _report(_slot(root, "aux"))
    report = build_usage_report(arm="daily", profiles_root=root)
    assert list(report["instances"]) == ["task"] and report["totals"]["requests"] == 1


def test_multiple_report_slots_leave_single_instance(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    for agent in ("aux", "backup", "empty"):
        _report(_slot(root, agent))
    assert build_usage_report(arm="daily", profiles_root=root)["totals"]["instances"] == 1


def test_report_with_sqlite_like_name_ignored_for_usage(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    _report(_slot(root, "aux"))
    usages = read_profiles_usage(root)
    assert list(usages) == ["task"] and usages["task"].input_tokens == 10


def test_report_plus_nested_report_only_real_store_used(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    _report(_slot(root, "aux"))
    _report(_slot(root, "backup") / "report.json")
    assert build_usage_report(arm="daily", profiles_root=root)["totals"]["instances"] == 1


def test_whitespace_report_at_store_slot_ignored(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    _raw_slot(root, "aux", b"  \n\t ")
    assert build_usage_report(arm="daily", profiles_root=root)["totals"]["instances"] == 1


def test_empty_report_at_store_slot_ignored(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    _raw_slot(root, "aux", b"")
    assert build_usage_report(arm="daily", profiles_root=root)["totals"]["instances"] == 1


def test_report_at_store_slot_does_not_change_token_totals(tmp_path: Path) -> None:
    root = _setup(tmp_path, tokens=42)
    _report(_slot(root, "aux"))
    report = build_usage_report(arm="daily", profiles_root=root)
    assert report["totals"]["input_tokens"] == 42 and report["totals"]["prompt_tokens"] == 44


def test_report_slot_does_not_hide_second_real_profile(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    _store(root / "other" / "agents" / "main" / "agent" / "openclaw-agent.sqlite", tokens=20)
    _report(_slot(root, "aux"))
    report = build_usage_report(arm="daily", profiles_root=root)
    assert sorted(report["instances"]) == ["other", "task"] and report["totals"]["prompt_tokens"] == 34


def test_report_slot_symlink_to_json_ignored(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    target = _report(_slot(root, "aux").with_name("report.json"))
    _link(_slot(root, "aux"), target)
    assert build_usage_report(arm="daily", profiles_root=root)["totals"]["instances"] == 1


def test_report_slot_hardlink_to_report_ignored(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    target = _report(_slot(root, "aux").with_name("report.json"))
    _link(_slot(root, "aux"), target, hard=True)
    assert build_usage_report(arm="daily", profiles_root=root)["totals"]["instances"] == 1


def test_report_at_store_slot_with_arm_label_preserved(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    _report(_slot(root, "aux"), arm="c-headroom")
    report = build_usage_report(arm="c-headroom", profiles_root=root)
    assert report["arm"] == "c-headroom" and report["totals"]["instances"] == 1


def test_read_profiles_usage_after_report_slot_returns_original_usage(tmp_path: Path) -> None:
    root = _setup(tmp_path, tokens=17)
    _report(_slot(root, "aux"))
    usages = read_profiles_usage(root)
    assert usages["task"].input_tokens == 17 and usages["task"].prompt_tokens == 19


def test_report_slot_ignored_when_store_has_no_aggregate(tmp_path: Path) -> None:
    root = _setup(tmp_path, aggregate=False)
    _report(_slot(root, "aux"))
    report = build_usage_report(arm="daily", profiles_root=root)
    assert report["totals"]["instances_without_aggregate"] == ["task"]


def test_report_slot_ignored_when_aux_agent_is_symlink(tmp_path: Path) -> None:
    root = _setup(tmp_path)
    external = tmp_path / "external"
    (external / "agent" / "openclaw-agent.sqlite").mkdir(parents=True)
    _link(root / "task" / "agents" / "aux", external, directory=True)
    assert build_usage_report(arm="daily", profiles_root=root)["totals"]["instances"] == 1
