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

"""Path and control-char tests for SQLite, trace source, tokenless evidence, and models."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from swe_runner.agents.openclaw.tokenless_evidence import write_tokenless_evidence
from swe_runner.common.models import AgentConfig, DatasetConfig, EvaluationConfig
from swe_runner.trace_extraction.helpers import ExtractionError
from swe_runner.trace_extraction.openclaw_source import (
    OpenClawJsonlTraceSourcePlan,
    resolve_openclaw_jsonl_trace_source,
)
from swe_runner.trace_extraction.openclaw_sqlite import (
    SqliteUsageError,
    build_usage_report,
    find_agent_stores,
    read_profiles_usage,
    read_store_usage,
)
from swe_runner.trace_extraction.sources import TraceSourceResolveContext


def _set_home(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for var in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", value)
    monkeypatch.setenv("USERPROFILE", value)


def _write_sqlite_store(store: Path, *, session_id: str = "s1") -> Path:
    store.parent.mkdir(parents=True, exist_ok=True)
    event = {"message": {"role": "assistant", "usage": {"input": 10, "output": 2, "cacheRead": 5}}}
    with closing(sqlite3.connect(store)) as conn, conn:
        conn.execute("CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT)")
        conn.execute("CREATE TABLE trajectory_runtime_events (event_json TEXT)")
        conn.execute("INSERT INTO transcript_events VALUES (?, 1, ?)", (session_id, json.dumps(event)))
    return store


def _make_broken_symlink(path: Path) -> Path | None:
    try:
        path.symlink_to(path.parent / "missing-target")
    except OSError:
        return None
    return path


def test_openclaw_sqlite_validates_paths_upfront(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    broken = _make_broken_symlink(tmp_path / "broken-link")
    _set_home(monkeypatch, "   ")

    bad_files: list[Path | str] = [
        "", "   ", "bad\u0085.sqlite", "~/store.sqlite",
        ".", "..", "~", "dir/.", "store.sqlite/", tmp_path, blocker / "store.sqlite",
    ]
    bad_dirs: list[Path | str] = ["", "   ", "bad\u0085", "~/profiles", blocker, blocker / "sub"]
    if broken is not None:
        bad_files.append(broken)
        bad_dirs.append(broken)

    with patch("swe_runner.trace_extraction.openclaw_sqlite.sqlite3.connect") as mock_connect:
        for bad_file in bad_files:
            with pytest.raises(SqliteUsageError, match="invalid store_path"):
                read_store_usage(bad_file)
        for bad_dir in bad_dirs:
            with pytest.raises(SqliteUsageError, match="invalid profile_dir"):
                find_agent_stores(bad_dir)
            with pytest.raises(SqliteUsageError, match="invalid profiles_root"):
                read_profiles_usage(bad_dir)
            with pytest.raises(SqliteUsageError, match="invalid profiles_root"):
                build_usage_report(arm="baseline", profiles_root=bad_dir)
        mock_connect.assert_not_called()

    with pytest.raises(ValueError, match="control characters"):
        build_usage_report(arm="\u0085", profiles_root=tmp_path)

    home = tmp_path / "home"
    _set_home(monkeypatch, str(home))
    home_store = _write_sqlite_store(home / "my profiles/case-1/agents/a1/agent/openclaw-agent.sqlite")
    rel_store = _write_sqlite_store(tmp_path / "~/p/case-2/agents/a2/agent/openclaw-agent.sqlite")
    assert read_store_usage(str(home_store)).prompt_tokens == 15
    assert read_store_usage("~/my profiles/case-1/agents/a1/agent/openclaw-agent.sqlite").prompt_tokens == 15
    assert read_store_usage("./~/p/case-2/agents/a2/agent/openclaw-agent.sqlite").prompt_tokens == 15
    assert find_agent_stores("~/my profiles/case-1") == [home_store]
    assert find_agent_stores("./~/p/case-2") == [rel_store]
    report = build_usage_report(arm="base", profiles_root="~/my profiles")
    totals = report["totals"]
    assert isinstance(totals, dict) and report["profiles_root"] == str(home / "my profiles")
    assert totals["prompt_tokens"] == 15 and totals["instances"] == 1


def test_openclaw_source_validates_paths_upfront(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    broken = _make_broken_symlink(tmp_path / "broken-dir")
    _set_home(monkeypatch, "   ")

    malformed = ("", "   ", "bad\u0085")
    bad_dirs: list[Path | str] = [*malformed, "~/profiles", blocker, blocker / "sub"]
    bad_plan_paths: list[Path] = [Path("   "), Path("bad\u0085"), Path("~/profiles"), blocker, blocker / "sub"]
    if broken is not None:
        bad_dirs.append(broken)
        bad_plan_paths.append(broken)

    for bad_dir in bad_dirs:
        with pytest.raises(ExtractionError, match="Invalid --openclaw-profiles-dir"):
            resolve_openclaw_jsonl_trace_source(
                TraceSourceResolveContext(start_ns=1, end_ns=2, source_options={"openclaw_profiles_dir": bad_dir})
            )
        recorded = TraceSourceResolveContext(
            start_ns=1,
            end_ns=2,
            metadata={
                "session_ids": {"c1": "s1"},
                "openclaw_profile_dirs": {"c1": str(bad_dir)},
            },
        )
        if bad_dir in malformed:
            plan = resolve_openclaw_jsonl_trace_source(recorded)
            assert isinstance(plan, OpenClawJsonlTraceSourcePlan)
            assert plan.profile_dirs is None
            assert plan.session_instances == {"s1": "c1"}
        else:
            with pytest.raises(ExtractionError, match=r"Invalid openclaw_profile_dirs\['c1'\]"):
                resolve_openclaw_jsonl_trace_source(recorded)

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "openclaw-profiles").write_text("not-a-dir", encoding="utf-8")
    with pytest.raises(ExtractionError, match="Invalid profiles_root"):
        resolve_openclaw_jsonl_trace_source(
            TraceSourceResolveContext(
                start_ns=1, end_ns=2, metadata={"session_ids": {"c1": "s1"}}, run_metadata_path=run_dir / "run_metadata.json"
            )
        )

    with patch("swe_runner.trace_extraction.openclaw_source.record_openclaw_jsonl_traces_in_window") as mock_record:
        for bad_dir in bad_dirs:
            with pytest.raises(ExtractionError, match="Invalid trace_root"):
                OpenClawJsonlTraceSourcePlan(start_ns=1, end_ns=2).collect(bad_dir)
        for bad_path in bad_plan_paths:
            with pytest.raises(ExtractionError, match="Invalid profiles_root"):
                OpenClawJsonlTraceSourcePlan(start_ns=1, end_ns=2, profiles_root=bad_path).collect(tmp_path)
            with pytest.raises(ExtractionError, match="Invalid profile_dirs"):
                OpenClawJsonlTraceSourcePlan(start_ns=1, end_ns=2, profile_dirs=[bad_path]).collect(tmp_path)
        mock_record.assert_not_called()


def test_tokenless_evidence_and_config_models_validate_paths_and_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home(monkeypatch, "   ")

    with (
        patch("swe_runner.agents.openclaw.tokenless_evidence.plugin_config_probe") as mock_cfg,
        patch("swe_runner.agents.openclaw.tokenless_evidence.dir_probe") as mock_dir,
        patch("swe_runner.agents.openclaw.tokenless_evidence.file_probe") as mock_file,
    ):
        for bad_out in ("", "   ", "out\u0085", "out\n", "~/out"):
            with pytest.raises(ValueError, match="output_dir"):
                write_tokenless_evidence(output_dir=bad_out, instance_id="c1", metadata={}, raw_output="")
        mock_cfg.assert_not_called()
        mock_dir.assert_not_called()
        mock_file.assert_not_called()

    for bad_cfg in ("~", ".", "..", "cfg/.", "cfg/..", "cfg/"):
        with pytest.raises(ValidationError, match="must be a file path, not a directory path"):
            AgentConfig(name="openclaw", base_config=bad_cfg)
    for ctrl in ("\n", "\t", "\u0085"):
        with pytest.raises(ValidationError, match="must not contain control characters"):
            AgentConfig(name="openclaw", base_config=ctrl)
        with pytest.raises(ValidationError, match="must not contain control characters"):
            DatasetConfig(subset=ctrl)
        with pytest.raises(ValidationError, match="must not contain control characters"):
            EvaluationConfig(split=ctrl)
    for blank_or_nul in ("", "   ", "lite\x00"):
        with pytest.raises(ValidationError, match="without NUL bytes"):
            DatasetConfig(subset=blank_or_nul)

    home = tmp_path / "home"
    _set_home(monkeypatch, str(home))
    home_res = write_tokenless_evidence(output_dir="~/my ev", instance_id="c1", metadata={}, raw_output="")
    assert Path(home_res["openclaw_tokenless_evidence_path"]) == home / "my ev/openclaw-tokenless-evidence/c1.json"
    rel_res = write_tokenless_evidence(output_dir="./~/ev", instance_id="c1", metadata={}, raw_output="")
    assert Path(rel_res["openclaw_tokenless_evidence_path"]) == tmp_path / "~/ev/openclaw-tokenless-evidence/c1.json"
    assert AgentConfig(name="openclaw", base_config="~/cfg .json").base_config == home / "cfg .json"
    assert AgentConfig(name="openclaw", base_config="./~/cfg.json").base_config == tmp_path / "~/cfg.json"
