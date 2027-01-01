"""Store discovery must keep only real SQLite databases in agent slots."""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from swe_runner.trace_extraction.openclaw_sqlite import (
    SqliteUsageError,
    find_agent_stores,
    read_profiles_usage,
    read_store_usage,
)


def _slot(profile: Path, agent: str) -> Path:
    return profile / "agents" / agent / "agent" / "openclaw-agent.sqlite"


def _store(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    usage = {"input": 10, "output": 1, "cacheRead": 2}
    with sqlite3.connect(path) as db:
        db.executescript("CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT);"
                         "CREATE TABLE trajectory_runtime_events (event_json TEXT);")
        db.execute("INSERT INTO transcript_events VALUES ('s', 1, ?)", (json.dumps({"message": {"role": "assistant", "usage": usage}}),))
    return path


def _profile(tmp_path: Path) -> tuple[Path, Path]:
    profile = tmp_path / "task"
    return profile, _store(_slot(profile, "main"))


def _write(path: Path, content: str = "{}") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _link(link: Path, target: Path | str, *, directory: bool = False, hard: bool = False) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.hardlink_to(target) if hard else link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        pytest.skip(f"links unavailable: {exc}")


def test_find_agent_stores_ignores_json_report_at_slot(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    _write(_slot(profile, "aux"))
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_ignores_whitespace_report_at_slot(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    _write(_slot(profile, "aux"), " \n\t ")
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_ignores_empty_file_at_slot(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    _write(_slot(profile, "aux"), "")
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_ignores_directory_at_slot(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    _slot(profile, "aux").mkdir(parents=True)
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_ignores_nested_report_directory(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    _write(_slot(profile, "aux") / "report.json")
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_ignores_symlink_to_json_report(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    _link(_slot(profile, "aux"), _write(_slot(profile, "aux").with_name("report.json")))
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_ignores_dangling_store_symlink(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    _link(_slot(profile, "aux"), "missing.sqlite")
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_ignores_symlink_to_directory(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    target = tmp_path / "outside"
    target.mkdir()
    _link(_slot(profile, "aux"), target, directory=True)
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_keeps_symlink_to_real_sqlite_store(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    link = _slot(profile, "alias")
    _link(link, store)
    _write(_slot(profile, "aux"))
    assert set(find_agent_stores(profile)) == {store, link}


def test_find_agent_stores_keeps_sqlite_header_with_short_body(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    candidate = _slot(profile, "short")
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.write_bytes(b"SQLite format 3\x00")
    _write(_slot(profile, "aux"))
    assert set(find_agent_stores(profile)) == {store, candidate}


def test_find_agent_stores_ignores_truncated_sqlite_header(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    candidate = _slot(profile, "truncated")
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"SQLite format 3")
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_ignores_sqlite_magic_in_middle(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    candidate = _slot(profile, "shifted")
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"xSQLite format 3\x00" + b"0" * 16)
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_ignores_hardlink_to_json_report(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    _link(_slot(profile, "aux"), _write(_slot(profile, "aux").with_name("report.json")), hard=True)
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_ignores_bom_prefixed_report(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    candidate = _slot(profile, "aux")
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"\xef\xbb\xbf{}")
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_ignores_fifo_at_slot(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    fifo = _slot(profile, "pipe")
    fifo.parent.mkdir(parents=True)
    try:
        os.mkfifo(fifo)
    except (AttributeError, OSError) as exc:
        pytest.skip(f"FIFOs unavailable: {exc}")
    assert find_agent_stores(profile) == [store]


def test_find_agent_stores_ignores_report_via_linked_agents_directory(tmp_path: Path) -> None:
    external = tmp_path / "external-agents"
    _store(external / "main" / "agent" / "openclaw-agent.sqlite")
    profile = tmp_path / "task"
    _link(profile / "agents", external, directory=True)
    _write(external / "aux" / "agent" / "openclaw-agent.sqlite")
    assert find_agent_stores(profile) == [profile / "agents" / "main" / "agent" / "openclaw-agent.sqlite"]


def test_read_profiles_usage_rejects_two_real_stores_with_report_slot(tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path)
    _store(_slot(profile, "second"))
    _write(_slot(profile, "aux"))
    with pytest.raises(SqliteUsageError, match="holds 2 agent stores"):
        read_profiles_usage(tmp_path)


def test_read_profiles_usage_reports_no_store_when_only_report_file(tmp_path: Path) -> None:
    _write(_slot(tmp_path / "task", "main"))
    with pytest.raises(SqliteUsageError, match="no agent SQLite store"):
        read_profiles_usage(tmp_path)


def test_read_profiles_usage_reports_no_store_when_only_report_directory(tmp_path: Path) -> None:
    _slot(tmp_path / "task", "main").mkdir(parents=True)
    with pytest.raises(SqliteUsageError, match="no agent SQLite store"):
        read_profiles_usage(tmp_path)


def test_direct_read_store_usage_on_report_json_still_fails(tmp_path: Path) -> None:
    profile, store = _profile(tmp_path)
    report = _write(_slot(profile, "aux"))
    assert find_agent_stores(profile) == [store]
    with pytest.raises(SqliteUsageError, match="cannot read OpenClaw agent store"):
        read_store_usage(report)
