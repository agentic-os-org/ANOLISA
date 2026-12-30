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

"""Offline tests for attachment normalization and safe temp paths in ce_runner.agent."""

from __future__ import annotations

import errno
import json
import os
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import yaml

from ce_runner import agent


@pytest.fixture
def isolated_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    custom_tmp = tmp_path / "custom-tmp"
    custom_tmp.mkdir()
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(sessions))
    monkeypatch.setattr(agent, "_agent_sessions_dir", lambda _: str(sessions))
    monkeypatch.setattr(agent, "_tls", threading.local())
    monkeypatch.setattr(agent, "_terminate_process_group", lambda _proc: None)
    monkeypatch.setattr(tempfile, "tempdir", None)
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, str(custom_tmp))
    return sessions, custom_tmp


def _write_task(task_dir: Path, payload: dict) -> Path:
    path = task_dir / "task.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return path


def _ok_popen(sessions: Path, sid: str, seen: list[str] | None = None):
    def _launch(cmd, *, stdout, **_kwargs):
        if seen is not None:
            seen.append(cmd[cmd.index("--message") + 1])
        (sessions / f"{sid}.jsonl").write_text("ok\n", encoding="utf-8")
        json.dump({"result": {"meta": {"agentMeta": {"sessionId": sid}}}}, stdout)
        return SimpleNamespace(returncode=0, communicate=lambda **_kw: None)

    return _launch


def test_bare_string_image_and_text_attachments_do_not_iterate_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_cli: tuple[Path, Path]
) -> None:
    sessions, _custom_tmp = isolated_cli
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (task_dir / "notes.txt").write_text("NOTE_PAYLOAD_OK", encoding="utf-8")

    img_yaml = _write_task(task_dir, {"task_id": "M1", "prompt": {"text": "Inspect", "attachments": "chart.png"}})
    api_mock = Mock(return_value=str(sessions / "img.jsonl"))
    monkeypatch.setattr(agent, "_run_first_turn_via_api", api_mock)
    assert agent.run_agent("trial-img", str(img_yaml), 10) == str(sessions / "img.jsonl")
    api_mock.assert_called_once_with("Inspect", ["chart.png"], [], 10, None, str(task_dir))

    txt_yaml = _write_task(task_dir, {"task_id": "T1", "prompt": {"text": "Read", "attachments": "notes.txt"}})
    seen: list[str] = []
    monkeypatch.setattr(agent.subprocess, "Popen", _ok_popen(sessions, "trial-txt", seen))
    assert agent.run_agent("trial-txt", str(txt_yaml), 10) == str(sessions / "trial-txt.jsonl")
    assert len(seen) == 1 and "--- attachment: notes.txt ---" in seen[0] and "NOTE_PAYLOAD_OK" in seen[0]


@pytest.mark.parametrize("bad_container", [123, True, {"file": "good.txt"}])
def test_non_sequence_prompt_attachments_warns_without_crashing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    isolated_cli: tuple[Path, Path],
    bad_container: object,
) -> None:
    sessions, _custom_tmp = isolated_cli
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "file").write_text("DICT_KEY_SHOULD_NOT_INLINE", encoding="utf-8")
    task_yaml = _write_task(task_dir, {"task_id": "T2", "prompt": {"text": "Hi", "attachments": bad_container}})
    seen: list[str] = []
    monkeypatch.setattr(agent.subprocess, "Popen", _ok_popen(sessions, "sess-bad", seen))
    assert agent.run_agent("sess-bad", str(task_yaml), 10) == str(sessions / "sess-bad.jsonl")
    assert seen == ["Hi"]
    assert "invalid prompt.attachments" in capsys.readouterr().out


def test_malformed_directory_and_escaping_attachment_entries_are_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    isolated_cli: tuple[Path, Path],
) -> None:
    sessions, _custom_tmp = isolated_cli
    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET_DO_NOT_LEAK", encoding="utf-8")
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "subdir").mkdir()
    (task_dir / "fake.png").mkdir()
    (task_dir / "good.txt").write_text("SAFE_BODY", encoding="utf-8")
    entries: list[object] = [
        None, 42, True, {"p": "good.txt"}, "", "   ",
        "bad\x00.png", "bad\n.txt", "subdir", "fake.png", "../secret.txt",
    ]
    if hasattr(os, "symlink"):
        (task_dir / "escape_link.txt").symlink_to(outside)
        entries.append("escape_link.txt")
    entries.append("good.txt")

    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text(json.dumps({"task_id": "T3", "prompt": {"text": "Check", "attachments": entries}}))
    seen: list[str] = []
    monkeypatch.setattr(agent.subprocess, "Popen", _ok_popen(sessions, "sess-mix", seen))
    assert agent.run_agent("sess-mix", str(task_yaml), 10) == str(sessions / "sess-mix.jsonl")
    assert len(seen) == 1 and "SAFE_BODY" in seen[0] and "SECRET_DO_NOT_LEAK" not in seen[0]
    assert "[WARNING]" in capsys.readouterr().out


def test_agent_temp_paths_respect_tmpdir_and_preserve_naming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_cli: tuple[Path, Path]
) -> None:
    sessions, custom_tmp = isolated_cli
    res_path, err_path = agent._agent_temp_paths("trial-42")
    assert (res_path, err_path) == (
        str(custom_tmp / "openclaw_agent_result_trial-42.json"),
        str(custom_tmp / "openclaw_agent_trial-42.err"),
    )
    cont_res, cont_err = agent._agent_temp_paths("trial-42", continuation=True)
    assert (cont_res, cont_err) == (
        str(custom_tmp / "openclaw_agent_result_trial-42_cont.json"),
        str(custom_tmp / "openclaw_agent_trial-42_cont.err"),
    )
    task_yaml = _write_task(tmp_path, {"task_id": "T4", "prompt": "Hello"})
    monkeypatch.setattr(agent.subprocess, "Popen", _ok_popen(sessions, "trial-42"))
    assert agent.run_agent("trial-42", str(task_yaml), 10) == str(sessions / "trial-42.jsonl")
    assert Path(res_path).is_file() and Path(err_path).is_file()
    assert agent._run_agent_continue("trial-42", "next", 10) == str(sessions / "trial-42.jsonl")
    assert Path(cont_res).is_file() and Path(cont_err).is_file()


@pytest.mark.parametrize(
    "bad_sid",
    ["", "   ", ".", "..", "../escape", "dir/sub", "dir\\sub", "bad\x00id", "bad\nid", "C:evil", " lead", "trail ", "bad*id", None, 123],
)
def test_unsafe_session_ids_rejected_before_spawning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_cli: tuple[Path, Path], bad_sid: object
) -> None:
    _sessions, custom_tmp = isolated_cli
    task_yaml = _write_task(tmp_path, {"task_id": "T5", "prompt": "Hello"})
    popen_mock = Mock(side_effect=AssertionError("subprocess.Popen must not run"))
    monkeypatch.setattr(agent.subprocess, "Popen", popen_mock)
    for fn in (
        lambda: agent._agent_temp_paths(bad_sid),  # type: ignore[arg-type]
        lambda: agent._agent_temp_paths(bad_sid, continuation=True),  # type: ignore[arg-type]
        lambda: agent.run_agent(bad_sid, str(task_yaml), 10),  # type: ignore[arg-type]
        lambda: agent._run_agent_continue(bad_sid, "next", 10),  # type: ignore[arg-type]
    ):
        with pytest.raises(ValueError, match="session_id"):
            fn()
    popen_mock.assert_not_called()
    assert list(custom_tmp.iterdir()) == []


@pytest.mark.parametrize("continuation", [False, True])
def test_early_launch_errors_clean_up_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_cli: tuple[Path, Path], continuation: bool
) -> None:
    task_yaml = _write_task(tmp_path, {"task_id": "T6", "prompt": "Hello"})
    res_path, err_path = agent._agent_temp_paths("launch-fail", continuation=continuation)
    run_turn = (
        (lambda: agent._run_agent_continue("launch-fail", "next", 10))
        if continuation
        else (lambda: agent.run_agent("launch-fail", str(task_yaml), 10))
    )

    monkeypatch.setattr(agent.subprocess, "Popen", Mock(side_effect=FileNotFoundError(errno.ENOENT, "openclaw")))
    with pytest.raises(FileNotFoundError):
        run_turn()
    assert not Path(res_path).exists() and not Path(err_path).exists()

    monkeypatch.setattr(agent.subprocess, "Popen", Mock(side_effect=OSError(errno.E2BIG, "too long")))
    assert run_turn() == "" and agent.last_agent_error() == "cli_argument_list_too_long"
    assert not Path(res_path).exists() and not Path(err_path).exists()

    Path(err_path).mkdir()
    with pytest.raises(OSError):
        run_turn()
    assert not Path(res_path).exists() and Path(err_path).is_dir()


def test_direct_api_call_skips_malformed_and_escaping_attachments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(json.dumps({"gateway": {"port": 18789, "auth": {"token": "offline"}}}), encoding="utf-8")
    sessions, task_dir = tmp_path / "sessions", tmp_path / "task"
    sessions.mkdir()
    task_dir.mkdir()
    (tmp_path / "outside.png").write_bytes(b"\x89PNG\r\n\x1a\nOUTSIDE")
    (task_dir / "valid.png").write_bytes(b"\x89PNG\r\n\x1a\nVALID")
    (task_dir / "dir.png").mkdir()
    (task_dir / "note.txt").write_text("INLINE_TEXT", encoding="utf-8")
    monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(cfg))
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(sessions))
    monkeypatch.setattr(agent, "_tls", threading.local())

    sent: list[dict] = []
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        (sessions / "api.jsonl").write_text("ok\n", encoding="utf-8")
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    monkeypatch.setattr(agent.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    out = agent._run_first_turn_via_api(
        "describe",
        [None, "bad\x00.png", "dir.png", "../outside.png", "valid.png"],
        [123, "", "bad\n.txt", "../outside.png", "note.txt"],
        15, None, str(task_dir),
    )
    assert out == str(sessions / "api.jsonl")
    blocks = sent[0]["messages"][0]["content"]
    assert len(blocks) == 3 and blocks[1]["type"] == "image_url" and "INLINE_TEXT" in blocks[2]["text"]
