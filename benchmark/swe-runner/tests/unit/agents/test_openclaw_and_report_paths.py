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

"""Path validation regression tests for OpenClaw evidence/proxy/client/prompt and RunReport APIs."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents.openclaw.client import OpenClawClient
from swe_runner.agents.openclaw.evidence_probes import write_evidence_json
from swe_runner.agents.openclaw.headroom_evidence import write_headroom_evidence
from swe_runner.agents.openclaw.headroom_proxy import resolve_proxy_url
from swe_runner.agents.openclaw.prompts import build_openclaw_prompt
from swe_runner.common.commands import CommandResult
from swe_runner.common.models import AgentResult, InstanceResult, SWEInstance
from swe_runner.run.io.report import RunReport

_INVALID_PATHS: tuple[str, ...] = ("", "   ", "bad\x00p", "bad\np", "bad\x7fp", "bad\u0085p")


def _set_home_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for key in ("USERPROFILE", "HOMEPATH") if os.name == "nt" else ("HOME",):
        monkeypatch.setenv(key, value)


def _instance(instance_id: str = "django__django-12345") -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id, repo="django/django", base_commit="abc123",
        problem_statement="Fix the issue.", version="1.0", patch="", test_patch="",
    )


def _trailing_sep_variants(path_str: str) -> list[str]:
    return [f"{path_str}{sep}" for sep in (os.sep, os.altsep) if sep]


def test_evidence_writers_validate_output_dir_and_subdir_before_disk_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "   ")
    home_dir = tmp_path / "home"
    home_dir.mkdir()

    bad_dirs: tuple[Path | str, ...] = (*_INVALID_PATHS, Path("   "), "~/out")
    with patch("swe_runner.agents.openclaw.headroom_evidence.plugin_config_probe") as mock_probe:
        for bad in bad_dirs:
            with pytest.raises(ValueError):
                write_evidence_json(bad, "openclaw-headroom-evidence", "case-1", {"instance_id": "case-1"})
            with pytest.raises(ValueError):
                write_headroom_evidence(output_dir=bad, instance_id="case-1", metadata={})
        mock_probe.assert_not_called()

    for bad_subdir in ("", "   ", ".", "..", "../escape", "a/b", "a\\b", "C:sub", "bad\u0085sub"):
        with pytest.raises(ValueError, match="evidence subdir"):
            write_evidence_json(tmp_path / "out", bad_subdir, "case-1", {"instance_id": "case-1"})

    assert not (tmp_path / "~").exists()
    _set_home_env(monkeypatch, str(home_dir))
    spaced_ev = " spaced ev" if os.name == "nt" else " spaced ev "
    for raw, expected_root in (
        ("~/ev-home", home_dir / "ev-home"),
        ("./~/ev-anchored", tmp_path / "~" / "ev-anchored"),
        (spaced_ev, Path(spaced_ev)),
    ):
        written = write_evidence_json(raw, "openclaw-headroom-evidence", "case-1", {"instance_id": "case-1"})
        assert written == expected_root / "openclaw-headroom-evidence" / "case-1.json" and written.is_file()
        updates = write_headroom_evidence(output_dir=raw, instance_id="case-2", metadata={})
        written_hr = Path(updates["openclaw_headroom_evidence_path"])
        assert written_hr == expected_root / "openclaw-headroom-evidence" / "case-2.json" and written_hr.is_file()


def test_resolve_proxy_url_and_openclaw_client_validate_paths_and_control_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "")
    blocker, home_dir = tmp_path / "blocker", tmp_path / "home"
    blocker.write_text("file", encoding="utf-8")
    home_dir.mkdir()
    payload = json.dumps({"plugins": {"entries": {"headroom": {"config": {"proxyUrl": "http://127.0.0.1:8803"}}}}})

    bad_configs: list[Path | str] = [
        *_INVALID_PATHS, Path("   "), "~/openclaw.json", home_dir, blocker / "openclaw.json",
        *_trailing_sep_variants(str(tmp_path / "openclaw.json")),
    ]
    for bad in bad_configs:
        with pytest.raises(ValueError):
            resolve_proxy_url(bad)

    for bad_id in ("", "   ", "bad\nid", "bad\rid", "bad\x7fid", "bad\u0085id"):
        with pytest.raises(ValueError, match="non-empty string"):
            OpenClawClient(profile=bad_id, agent_id="agent-1")
        with pytest.raises(ValueError, match="non-empty string"):
            OpenClawClient(profile="prof-1", agent_id=bad_id)

    bad_cli_paths: list[Path | str] = [
        *_INVALID_PATHS, "~/bin/openclaw", ".", "..", home_dir, blocker / "openclaw",
        *_trailing_sep_variants("openclaw"),
    ]
    for bad_cli in bad_cli_paths:
        with pytest.raises(ValueError):
            OpenClawClient(profile="prof-1", agent_id="agent-1", cli_path=bad_cli)

    _set_home_env(monkeypatch, str(home_dir))
    spaced_cfg = " spaced cfg.json" if os.name == "nt" else " spaced cfg.json "
    for raw, target in (
        ("~/openclaw.json", home_dir / "openclaw.json"),
        ("./~/openclaw.json", tmp_path / "~" / "openclaw.json"),
        (spaced_cfg, tmp_path / spaced_cfg),
    ):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload, encoding="utf-8")
        assert resolve_proxy_url(raw) == "http://127.0.0.1:8803"

    with patch("swe_runner.agents.openclaw.client.run_command") as mock_cmd:
        client = OpenClawClient(profile="prof-1", agent_id="agent-1", cli_path=" openclaw ")
        for bad_session in ("", "   ", "sess\n1", "sess\u00851"):
            with pytest.raises(ValueError, match="session_id"):
                client.run_prompt("fix", session_id=bad_session, timeout=30, max_steps=0)
        mock_cmd.assert_not_called()

        mock_cmd.return_value = CommandResult(args=(), returncode=0, stdout="ok", stderr="")
        for raw, expected in (
            (" openclaw ", " openclaw "),
            ("~/bin/openclaw", str(home_dir / "bin" / "openclaw")),
            ("./~/bin/openclaw", str(tmp_path / "~" / "bin" / "openclaw")),
            ("./ spaced dir /openclaw", "./ spaced dir /openclaw"),
        ):
            OpenClawClient(profile="prof-1", agent_id="agent-1", cli_path=raw).run_prompt(
                "fix", session_id="sess-1", timeout=30, max_steps=0
            )
            assert mock_cmd.call_args.args[0][0] == expected


def test_build_openclaw_prompt_and_run_report_validate_paths_before_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "")
    blocker, home_dir = tmp_path / "blocker", tmp_path / "home"
    blocker.write_text("file", encoding="utf-8")
    home_dir.mkdir()
    inst = _instance()

    bad_prompt_dirs: tuple[Path | str, ...] = (*_INVALID_PATHS, "~/prompts", blocker, blocker / "nested")
    for bad_dir in bad_prompt_dirs:
        with pytest.raises(ValueError):
            build_openclaw_prompt(inst, use_per_case_prompt=False, prompts_dir=bad_dir)
    for bad_id in ("", "bad\u0085id", "../escape"):
        with pytest.raises(ValueError, match="Invalid instance_id"):
            build_openclaw_prompt(_instance(bad_id), use_per_case_prompt=False)

    _set_home_env(monkeypatch, str(home_dir))
    spaced_prompts = " spaced prompts" if os.name == "nt" else " spaced prompts "
    trimmed_prompts = tmp_path / spaced_prompts.strip()
    trimmed_prompts.mkdir(parents=True, exist_ok=True)
    (trimmed_prompts / inst.instance_id).write_text("marker-from-trimmed-dir", encoding="utf-8")
    for raw, target_dir, marker in (
        ("~/prompts", home_dir / "prompts", "marker-from-home-dir"),
        ("./~/prompts", tmp_path / "~" / "prompts", "marker-from-anchored-tilde-dir"),
        (spaced_prompts, tmp_path / spaced_prompts, "marker-from-spaced-dir"),
    ):
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / inst.instance_id).write_text(marker, encoding="utf-8")
        built = build_openclaw_prompt(inst, use_per_case_prompt=True, prompts_dir=raw)
        assert marker in built
        assert "marker-from-trimmed-dir" not in built

    _set_home_env(monkeypatch, "   ")
    result = InstanceResult(
        instance=inst, prediction=None, success=True,
        agent_result=AgentResult(raw_output="", patch=None, success=True, duration_seconds=0.1, metadata={"session_id": "s1"}),
    )
    bad_meta: list[Path | str] = [
        *_INVALID_PATHS, "~/meta.json", home_dir, blocker / "meta.json", *_trailing_sep_variants("meta.json"),
    ]
    with patch("swe_runner.run.io.report.collect_result_metadata") as mock_collect:
        for bad in bad_meta:
            with pytest.raises(ValueError):
                RunReport.from_results([result], started_at_ns=1, ended_at_ns=2, metadata_path=bad)
            with pytest.raises(ValueError):
                RunReport(succeeded=1, failed=0, total=1, instance_ids=[inst.instance_id], metadata_path=bad)
        mock_collect.assert_not_called()

    _set_home_env(monkeypatch, str(home_dir))
    for raw, expected in (
        ("~/meta.json", home_dir / "meta.json"),
        ("./~/meta.json", tmp_path / "~" / "meta.json"),
        (" meta.json ", Path(" meta.json ")),
    ):
        assert RunReport.from_results([result], started_at_ns=1, ended_at_ns=2, metadata_path=raw).metadata_path == expected
