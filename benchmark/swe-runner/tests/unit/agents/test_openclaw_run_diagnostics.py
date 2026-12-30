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

"""Regression tests for OpenClaw run diagnostics, error log safety, and CLI preflight."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.agents import AgentTimeoutError, PreparedAgentRun
from swe_runner.agents.openclaw import adapter
from swe_runner.agents.openclaw.adapter import (
    OpenClawAdapter,
    _write_openclaw_error_log,
)
from swe_runner.common.models import AgentConfig, OutputConfig, Settings, SWEInstance
from swe_runner.run.execution.instance_lifecycle import InstanceRunLifecycle


def _sample_instance(instance_id: str = "django__django-11099") -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id,
        repo="django/django",
        base_commit="1234567890abcdef",
        problem_statement="Fix issue",
        patch="diff --git a/a.py b/a.py\n",
        test_patch="",
        version="3.0",
        FAIL_TO_PASS="[]",
        PASS_TO_PASS="[]",
    )


def _prepared_run(tmp_path: Path, *, headroom: bool = True, tokenless: bool = True) -> PreparedAgentRun:
    out_dir = tmp_path / "run"
    out_dir.mkdir(parents=True, exist_ok=True)
    profile_dir = out_dir / "openclaw-profiles" / "django__django-11099"
    profile_dir.mkdir(parents=True, exist_ok=True)
    config_path = profile_dir / "openclaw.json"
    config_path.write_text("{}", encoding="utf-8")
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    settings = Settings(
        agent=AgentConfig(
            name="openclaw",
            headroom=headroom,
            tokenless=tokenless,
            workers=1,
        ),
        output=OutputConfig(output_dir=out_dir),
    )
    return PreparedAgentRun(
        instance=_sample_instance(),
        settings=settings,
        work_dir=work_dir,
        prompt="Solve the issue",
        timeout=30,
        max_turns=10,
        base_revision="deadbeef",
        metadata={
            "agent_id": "swebench-django",
            "session_id": "sess-11099",
            "openclaw_profile": "django__django-11099",
            "openclaw_profile_dir": str(profile_dir),
            "openclaw_config_path": str(config_path),
            "openclaw_tokenless_requested": "true" if tokenless else "false",
            "openclaw_headroom_requested": "true" if headroom else "false",
        },
        cleanup_callbacks=[],
    )


def test_error_log_disambiguates_colliding_instance_ids_and_updates_reruns(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "output"
    first = _write_openclaw_error_log(out_dir, "org/repo#12", "sess-1", "failure one")
    second = _write_openclaw_error_log(out_dir, "org-repo-12", "sess-2", "failure two")
    assert first is not None and second is not None
    assert first != second
    assert "instance_id=org/repo#12" in first.read_text(encoding="utf-8")
    assert "failure one" in first.read_text(encoding="utf-8")
    assert "instance_id=org-repo-12" in second.read_text(encoding="utf-8")
    assert "failure two" in second.read_text(encoding="utf-8")

    # Rerunning the first instance updates its own log file in place, even with lone surrogates.
    rerun = _write_openclaw_error_log(out_dir, "org/repo#12", "sess-1b", "rerun failure \udc80")
    assert rerun == first
    assert "rerun failure \\udc80" in first.read_text(encoding="utf-8")
    assert "failure two" in second.read_text(encoding="utf-8")

    # Removing the primary log and rerunning the fallback owner updates its existing fallback
    # file in place rather than leaving a stale duplicate behind.
    first.unlink()
    second_rerun = _write_openclaw_error_log(out_dir, "org-repo-12", "sess-2b", "updated two")
    assert second_rerun == second
    assert "updated two" in second.read_text(encoding="utf-8")
    assert sorted(p.name for p in (out_dir / "openclaw-errors").glob("*.log")) == [second.name]


def test_error_log_prevents_fallback_digest_overwrite_and_concurrent_races(
    tmp_path: Path,
) -> None:
    seq_out = tmp_path / "sequential"
    digest8 = hashlib.sha256(b"a/b").hexdigest()[:8]
    colliding_literal = f"a-b-{digest8}"

    p1 = _write_openclaw_error_log(seq_out, "a-b", "s1", "payload-1")
    p2 = _write_openclaw_error_log(seq_out, colliding_literal, "s2", "payload-2")
    p3 = _write_openclaw_error_log(seq_out, "a/b", "s3", "payload-3")

    assert p1 is not None and p2 is not None and p3 is not None
    assert len({p1, p2, p3}) == 3
    assert "payload-1" in p1.read_text(encoding="utf-8")
    assert "payload-2" in p2.read_text(encoding="utf-8")
    assert "payload-3" in p3.read_text(encoding="utf-8")

    # Concurrent colliding writes against an empty output directory must never overwrite each other.
    for round_idx in range(10):
        conc_out = tmp_path / f"concurrent-{round_idx}"
        ids = ["a-b", "a/b", "a:b", "a?b"]
        barrier = threading.Barrier(len(ids))

        def _worker(iid: str, out: Path = conc_out, b: threading.Barrier = barrier) -> tuple[str, Path | None]:
            b.wait(timeout=5)
            return iid, _write_openclaw_error_log(out, iid, f"sess-{iid}", f"msg-{iid}")

        with ThreadPoolExecutor(max_workers=len(ids)) as pool:
            results = dict(pool.map(_worker, ids))

        paths = [results[iid] for iid in ids]
        assert all(p is not None for p in paths)
        assert len(set(paths)) == len(ids)
        for iid in ids:
            path = results[iid]
            assert path is not None
            text = path.read_text(encoding="utf-8")
            assert f"instance_id={iid}\n" in text
            assert f"msg-{iid}" in text


def test_error_log_rerun_stability_beyond_numbered_fallbacks_and_unsearchable_dir(
    tmp_path: Path,
) -> None:
    deep_out = tmp_path / "deep-fallback"
    stem = "a-b"
    digest = hashlib.sha256(b"a/b").hexdigest()
    occupant_ids = [
        stem,
        f"{stem}-{digest[:8]}",
        f"{stem}-{digest[:16]}",
        f"{stem}-{digest[:32]}",
        f"id-{digest[:32]}",
        *(f"{stem}-{digest[:16]}-{idx}" for idx in range(1, 7)),
    ]
    for idx, occ_id in enumerate(occupant_ids):
        written = _write_openclaw_error_log(deep_out, occ_id, f"s-{idx}", f"occ-{idx}")
        assert written is not None

    target_first = _write_openclaw_error_log(deep_out, "a/b", "s-target-1", "initial-payload")
    assert target_first == deep_out / "openclaw-errors" / f"{stem}-{digest[:16]}-7.log"

    # Deleting the primary and an intermediate numbered log (-2.log) and rerunning "a/b"
    # must update -7.log in place without leaving a stale duplicate behind, even under 0o300.
    err_dir_deep = deep_out / "openclaw-errors"
    (err_dir_deep / f"{stem}.log").unlink()
    (err_dir_deep / f"{stem}-{digest[:16]}-2.log").unlink()
    restored_mode = False
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
        err_dir_deep.chmod(0o300)
        restored_mode = True
    try:
        target_rerun = _write_openclaw_error_log(deep_out, "a/b", "s-target-2", "rerun-payload")
    finally:
        if restored_mode:
            err_dir_deep.chmod(0o700)
    assert target_rerun == target_first
    assert "rerun-payload" in target_first.read_text(encoding="utf-8")
    assert not (err_dir_deep / f"{stem}.log").exists()

    # An unsearchable openclaw-errors directory (0o600 on POSIX) must return None promptly
    # instead of looping on candidate names, and timeout handling must still re-raise.
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
        locked_case = tmp_path / "locked-case"
        prepared = _prepared_run(locked_case, headroom=False, tokenless=False)
        err_dir = prepared.settings.output.output_dir / "openclaw-errors"
        err_dir.mkdir(parents=True)
        err_dir.chmod(0o600)
        try:
            assert _write_openclaw_error_log(prepared.settings.output.output_dir, "case", "sess", "payload") is None
            with patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls:
                mock_client = MagicMock()
                mock_client.run_prompt.side_effect = AgentTimeoutError("watchdog timeout on 0o600 dir")
                mock_client_cls.return_value = mock_client

                with pytest.raises(AgentTimeoutError, match="watchdog timeout"):
                    OpenClawAdapter().run(prepared)
            assert prepared.metadata["openclaw_returncode"] == "timeout"
            assert "openclaw_error_log" not in prepared.metadata
        finally:
            err_dir.chmod(0o700)


def test_long_instance_ids_and_timeout_plugin_evidence_do_not_collide(tmp_path: Path) -> None:
    long_out = tmp_path / "long-ids"
    for long_id in ("a" * 187, "ü" * 95, f"{'x' * 176}/b", f"{'x' * 176}-b"):
        written = _write_openclaw_error_log(long_out, long_id, "sess-long", f"body-{long_id[:12]}")
        assert written is not None and written.is_file()
        assert f"instance_id={long_id}\n" in written.read_text(encoding="utf-8")

    # Force 3-way digest collision on a 178-byte stem to exercise long fallback + temp names.
    long_target = f"{'x' * 176}+b"
    long_d8 = hashlib.sha256(long_target.encode("utf-8")).hexdigest()[:8]
    assert _write_openclaw_error_log(long_out, f"{'x' * 176}-b-{long_d8}", "sess-d8", "d8-owner") is not None
    third_long = _write_openclaw_error_log(long_out, long_target, "sess-3", "third-long-body")
    assert third_long is not None and third_long.is_file()
    assert "third-long-body" in third_long.read_text(encoding="utf-8")

    # Watchdog timeout on a colliding 3rd instance must NOT overwrite a successful instance's
    # 8-hex Tokenless or Headroom evidence JSON file.
    from swe_runner.agents.openclaw.client import OpenClawRunOutcome

    digest8 = hashlib.sha256(b"a+b").hexdigest()[:8]
    ids = ["a-b", f"a-b-{digest8}", "a+b"]

    for arm in ("tokenless", "headroom"):
        shared_out = tmp_path / f"shared-{arm}"
        shared_out.mkdir(parents=True)
        agent = OpenClawAdapter()
        evidence_paths: dict[str, Path] = {}

        for iid in ids:
            profile_dir = shared_out / "openclaw-profiles" / f"p-{hashlib.sha256(iid.encode()).hexdigest()[:8]}"
            profile_dir.mkdir(parents=True, exist_ok=True)
            cfg = profile_dir / "openclaw.json"
            cfg.write_text("{}", encoding="utf-8")
            work = tmp_path / f"work-{arm}-{hashlib.sha256(iid.encode()).hexdigest()[:8]}"
            work.mkdir(parents=True, exist_ok=True)
            settings = Settings(
                agent=AgentConfig(
                    name="openclaw",
                    tokenless=(arm == "tokenless"),
                    headroom=(arm == "headroom"),
                    workers=1,
                ),
                output=OutputConfig(output_dir=shared_out),
            )
            prepared = PreparedAgentRun(
                instance=_sample_instance(iid),
                settings=settings,
                work_dir=work,
                prompt="Solve",
                timeout=30,
                max_turns=5,
                base_revision="deadbeef",
                metadata={
                    "agent_id": "swebench",
                    "session_id": f"sess-{hashlib.sha256(iid.encode()).hexdigest()[:8]}",
                    "openclaw_profile": profile_dir.name,
                    "openclaw_profile_dir": str(profile_dir),
                    "openclaw_config_path": str(cfg),
                    "openclaw_tokenless_requested": "true" if arm == "tokenless" else "false",
                    "openclaw_headroom_requested": "true" if arm == "headroom" else "false",
                },
                cleanup_callbacks=[],
            )
            key = f"openclaw_{arm}_evidence_path"
            with patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls:
                mock_client = MagicMock()
                mock_client_cls.return_value = mock_client
                if iid == "a+b":
                    mock_client.run_prompt.side_effect = AgentTimeoutError("watchdog fired on colliding ID")
                    with pytest.raises(AgentTimeoutError):
                        agent.run(prepared)
                    evidence_paths[iid] = Path(prepared.metadata[key])
                else:
                    mock_client.run_prompt.return_value = OpenClawRunOutcome(
                        raw_output="ok",
                        duration_seconds=0.1,
                        returncode=0,
                    )
                    res = agent.run(prepared)
                    evidence_paths[iid] = Path(res.metadata[key])

        assert len(set(evidence_paths.values())) == 3
        for iid, ev_path in evidence_paths.items():
            assert ev_path.is_file()
            payload = json.loads(ev_path.read_text(encoding="utf-8"))
            assert payload["instance_id"] == iid


def test_error_log_refuses_symlinked_dirs_and_replaces_symlinked_file_atomically(
    tmp_path: Path,
) -> None:
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    symlink_out = tmp_path / "symlink-out"
    try:
        symlink_out.symlink_to(outside_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not permitted in this environment")

    assert _write_openclaw_error_log(symlink_out, "case-1", "sess-1", "boom") is None
    assert list(outside_dir.iterdir()) == []

    real_out = tmp_path / "real-out"
    real_out.mkdir()
    (real_out / "openclaw-errors").symlink_to(outside_dir, target_is_directory=True)
    assert _write_openclaw_error_log(real_out, "case-1", "sess-1", "boom") is None
    assert list(outside_dir.iterdir()) == []

    clean_out = tmp_path / "clean-out"
    err_dir = clean_out / "openclaw-errors"
    err_dir.mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("do not overwrite", encoding="utf-8")
    planted = err_dir / "case-1.log"
    planted.symlink_to(victim)

    written = _write_openclaw_error_log(clean_out, "case-1", "sess-1", "safe write")
    assert written == planted
    assert not planted.is_symlink()
    assert "safe write" in planted.read_text(encoding="utf-8")
    assert victim.read_text(encoding="utf-8") == "do not overwrite"


def test_watchdog_timeout_preserves_error_log_and_plugin_evidence(tmp_path: Path) -> None:
    agent = OpenClawAdapter()

    prepared_tokenless = _prepared_run(tmp_path / "tokenless-case", headroom=False, tokenless=True)
    with patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.run_prompt.side_effect = AgentTimeoutError(
            "OpenClaw local agent timed out after 30s (+60s watchdog grace); "
            "partial output: [tokenless] OpenClaw plugin registered\n[tokenless:rtk] rewrote exec"
        )
        mock_client_cls.return_value = mock_client

        with pytest.raises(AgentTimeoutError, match="timed out after 30s"):
            agent.run(prepared_tokenless)

    assert prepared_tokenless.metadata["openclaw_returncode"] == "timeout"
    error_log = Path(prepared_tokenless.metadata["openclaw_error_log"])
    assert error_log.is_file()
    assert "[tokenless:rtk] rewrote exec" in error_log.read_text(encoding="utf-8")
    tokenless_path = Path(prepared_tokenless.metadata["openclaw_tokenless_evidence_path"])
    assert tokenless_path.is_file()
    tokenless_payload = json.loads(tokenless_path.read_text(encoding="utf-8"))
    assert tokenless_payload["raw_output"]["plugin_registered"] is True
    assert tokenless_payload["raw_output"]["rtk_rewrite"] is True
    assert tokenless_payload["raw_output"]["sample_marker_lines"][0] == "[tokenless] OpenClaw plugin registered"

    prepared_headroom = _prepared_run(tmp_path / "headroom-case", headroom=True, tokenless=False)
    counters = [
        {
            "proxy_url": "http://127.0.0.1:8787",
            "reachable": True,
            "error": None,
            "requests_total": 1,
            "requests_compressed": 0,
            "tokens_removed": 0,
            "tokens_before": 100,
        },
        {
            "proxy_url": "http://127.0.0.1:8787",
            "reachable": True,
            "error": None,
            "requests_total": 3,
            "requests_compressed": 2,
            "tokens_removed": 42,
            "tokens_before": 300,
        },
    ]
    with (
        patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls,
        patch(
            "swe_runner.agents.openclaw.adapter.resolve_proxy_url",
            return_value="http://127.0.0.1:8787",
        ),
        patch(
            "swe_runner.agents.openclaw.adapter.fetch_proxy_counters",
            side_effect=counters,
        ) as mock_fetch,
    ):
        mock_client = MagicMock()
        mock_client.run_prompt.side_effect = AgentTimeoutError("OpenClaw local agent timed out after 30s")
        mock_client_cls.return_value = mock_client

        with pytest.raises(AgentTimeoutError, match="timed out after 30s"):
            agent.run(prepared_headroom)

    assert mock_fetch.call_count == 2
    assert prepared_headroom.metadata["openclaw_returncode"] == "timeout"
    assert prepared_headroom.metadata["openclaw_headroom_proxy_traffic_observed"] == "true"
    assert prepared_headroom.metadata["openclaw_headroom_proxy_compression_observed"] == "true"
    assert Path(prepared_headroom.metadata["openclaw_error_log"]).is_file()
    headroom_path = Path(prepared_headroom.metadata["openclaw_headroom_evidence_path"])
    assert headroom_path.is_file()
    headroom_payload = json.loads(headroom_path.read_text(encoding="utf-8"))
    assert headroom_payload["reasons"]["proxy_traffic_observed"] is True
    assert headroom_payload["reasons"]["proxy_compression_observed"] is True


def test_instance_lifecycle_retains_timeout_diagnostics_in_agent_result(
    tmp_path: Path,
) -> None:
    prepared = _prepared_run(tmp_path, headroom=False, tokenless=True)
    agent = OpenClawAdapter()
    lifecycle = InstanceRunLifecycle(
        agent=agent,
        settings=prepared.settings,
        output_dir=prepared.settings.output.output_dir,
    )
    with patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.run_prompt.side_effect = AgentTimeoutError("watchdog fired")
        mock_client_cls.return_value = mock_client

        result = lifecycle._invoke_agent(prepared, "worker-0")

    assert result.success is False
    assert "openclaw_error_log" in result.metadata
    assert Path(result.metadata["openclaw_error_log"]).is_file()
    assert "openclaw_tokenless_evidence_path" in result.metadata


@pytest.mark.parametrize(
    "bad_cli",
    [
        "",
        "   ",
        ".",
        "..",
        "./.",
        "~",
        "~/.",
        "~/..",
        "~/bin/",
        "openclaw\x00",
        "openclaw\n",
        "openclaw\x85",
        123,
    ],
)
def test_adapter_validates_cli_path_and_expands_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_cli: object
) -> None:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    with pytest.raises(ValueError, match="cli_path"):
        OpenClawAdapter(cli_path=bad_cli)  # type: ignore[arg-type]

    existing_dir = home / "existing-dir"
    existing_dir.mkdir(exist_ok=True)
    for dir_cli in (str(existing_dir), existing_dir, "~/existing-dir"):
        with pytest.raises(ValueError, match="cli_path"):
            OpenClawAdapter(cli_path=dir_cli)

    expanded = OpenClawAdapter(cli_path="~/bin/openclaw")
    assert expanded._cli_path == str(home / "bin" / "openclaw")

    dot_slash = OpenClawAdapter(cli_path="./openclaw")
    assert dot_slash._cli_path == "./openclaw"

    monkeypatch.chdir(tmp_path)
    (tmp_path / "openclaw").mkdir(exist_ok=True)
    # Bare command names still resolve via PATH even if CWD has a directory of the same name,
    # whereas "./openclaw" explicitly targets the CWD directory and must be rejected.
    assert OpenClawAdapter(cli_path="openclaw")._cli_path == "openclaw"
    with pytest.raises(ValueError, match="cli_path"):
        OpenClawAdapter(cli_path="./openclaw")

    anchored = OpenClawAdapter(cli_path="./~/bin/openclaw")
    assert anchored._cli_path == str(tmp_path / "~" / "bin" / "openclaw")
    assert os.path.isabs(anchored._cli_path)


def test_prepare_rejects_untrimmed_instance_id_before_docker_pull(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    def fail_if_called(*args: object, **kwargs: object) -> None:
        nonlocal called
        called = True
        pytest.fail("prepare_workspace_from_image should not run for untrimmed instance_id")

    monkeypatch.setattr(adapter, "prepare_workspace_from_image", fail_if_called)
    settings = Settings(
        agent=AgentConfig(name="openclaw"),
        output=OutputConfig(output_dir=tmp_path / "run"),
    )
    with pytest.raises(ValueError, match="instance_id"):
        OpenClawAdapter().prepare(_sample_instance(" django__django-11099 "), settings)
    assert called is False
