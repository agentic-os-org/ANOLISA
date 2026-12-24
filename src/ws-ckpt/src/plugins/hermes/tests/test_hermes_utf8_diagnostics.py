"""Regression tests for UTF-8 CLI output and hook diagnostics under C locale."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import hermes as h
from hermes.checkpoint_manager import CheckpointResult
from hermes.config import HermesPluginConfig


def _write_stub(path: Path) -> Path:
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'checkpoint':\n"
        "    sys.stderr.buffer.write(b'Error: boom\\n')\n"
        "    sys.stderr.buffer.flush()\n"
        "    sys.exit(1)\n"
        "sys.stdout.buffer.write(b'\\xe2\\x9c\\x93 Rolled back\\n')\n"
        "sys.stdout.buffer.flush()\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _ascii_env() -> dict[str, str]:
    return {
        **os.environ,
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
    }


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX executable stub")
def test_utf8_cli_output_decodes_under_ascii_locale(tmp_path: Path) -> None:
    stub = _write_stub(tmp_path / "ws-ckpt")
    plugins_dir = Path(__file__).resolve().parent.parent.parent
    script = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from hermes.checkpoint_manager import CheckpointManager\n"
        "from hermes.config import HermesPluginConfig\n"
        "from hermes import tools\n"
        "import hermes.checkpoint_manager as cm\n"
        "cm.WS_CKPT_BIN = sys.argv[2]\n"
        "mgr = CheckpointManager(HermesPluginConfig(workspace='/ws', auto_checkpoint=False))\n"
        "ok = mgr._run(['rollback'])\n"
        "bad = mgr._run(['checkpoint'])\n"
        "tool_ok, tool_output = tools._run_ws_ckpt_cmd([sys.argv[2]])\n"
        "tool_bad_ok, tool_bad_output = tools._run_ws_ckpt_cmd([sys.argv[2], 'checkpoint'])\n"
        "print(json.dumps({\n"
        "  'ok_exit': ok.exit_code, 'ok_stdout': ok.stdout,\n"
        "  'bad_exit': bad.exit_code, 'bad_stderr': bad.stderr,\n"
        "  'tool_ok': tool_ok, 'tool_output': tool_output,\n"
        "  'tool_bad_ok': tool_bad_ok, 'tool_bad_output': tool_bad_output,\n"
        "}))\n"
    )
    env = _ascii_env()
    proc = subprocess.run(
        [sys.executable, "-c", script, str(plugins_dir), str(stub)],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    result = json.loads(proc.stdout)
    assert result["ok_exit"] == 0
    assert "✓ Rolled back" in result["ok_stdout"]
    assert result["bad_exit"] == 1
    assert "Error: boom" in result["bad_stderr"]
    assert result["tool_ok"] is True
    assert "✓ Rolled back" in result["tool_output"]
    assert result["tool_bad_ok"] is False
    assert "Error: boom" in result["tool_bad_output"]


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX executable stub")
def test_checkpoint_messages_reach_cli_as_utf8_under_ascii_locale(
    tmp_path: Path,
) -> None:
    stub = tmp_path / "ws-ckpt"
    stub.write_text(
        '#!/bin/sh\nprintf \'%s\\0\' "$@" >> "$ARG_LOG"\n', encoding="ascii"
    )
    stub.chmod(0o755)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    log = tmp_path / "args"
    script = r"""
import json, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import hermes
from hermes import tools
from hermes.checkpoint_manager import CheckpointManager
from hermes.config import HermesPluginConfig

workspace = sys.argv[2]
manager = CheckpointManager(HermesPluginConfig(workspace=workspace, auto_checkpoint=True))
note = "\u4fdd\u5b58 \U0001f600"
with patch("hermes.get_manager", return_value=manager):
    hermes._on_pre_llm_call(user_message=note, session_id="demo")
    hermes._on_session_end(session_id="demo")
result = tools.handle_ws_ckpt_checkpoint(
    {"id": "manual", "workspace": workspace, "message": "- " + note}
)
assert json.loads(result)["success"], result
"""
    plugins_dir = Path(__file__).resolve().parents[2]
    subprocess.run(
        [sys.executable, "-c", script, str(plugins_dir), str(workspace)],
        env={
            **_ascii_env(),
            "PATH": os.pathsep.join([str(tmp_path), os.environ["PATH"]]),
            "ARG_LOG": str(log),
        },
        check=True,
    )
    args = log.read_bytes().split(b"\0")
    note = "\u4fdd\u5b58 \U0001f600".encode("utf-8")
    assert args.count(b"checkpoint") == 2
    assert args[args.index(b"--message") + 1] == note
    assert b"--message=- " + note in args


def test_emit_diagnostic_replaces_unencodable_characters() -> None:
    from hermes.config import emit_diagnostic

    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="ascii", write_through=True)
    with contextlib.redirect_stdout(stream):
        emit_diagnostic("snapshot saved ✓ abc123")
    text = buffer.getvalue().decode("ascii")
    assert "snapshot saved" in text
    assert "abc123" in text


def test_skipped_checkpoints_are_not_reported_as_saved() -> None:
    manager = MagicMock()
    manager.config = HermesPluginConfig(workspace="/ws", auto_checkpoint=True)
    manager.take_rollback_workspaces.return_value = set()
    manager.advance_turn.return_value = 1
    manager.init_workspace.return_value = MagicMock(exit_code=0, stdout="", stderr="")
    manager.create_checkpoint.return_value = CheckpointResult(
        success=True,
        skipped=True,
        reason="Empty workspace, no snapshot created.",
        message="Empty workspace, no snapshot created.",
    )

    start_buffer = io.BytesIO()
    start_stream = io.TextIOWrapper(start_buffer, encoding="utf-8", write_through=True)
    with (
        patch("hermes.get_manager", return_value=manager),
        patch("hermes.resolve_workspace_path", return_value="/ws"),
        patch("hermes.cwd_inside_workspace", return_value=(False, "/other")),
        contextlib.redirect_stdout(start_stream),
    ):
        h._on_session_start(session_id="s1")
    start_text = start_buffer.getvalue().decode("utf-8")
    assert "Initial snapshot skipped: Empty workspace, no snapshot created." in start_text
    assert "saved" not in start_text

    end_buffer = io.BytesIO()
    end_stream = io.TextIOWrapper(end_buffer, encoding="utf-8", write_through=True)
    with (
        patch("hermes.get_manager", return_value=manager),
        patch("hermes.resolve_workspace_path", return_value="/ws"),
        patch("hermes.cwd_inside_workspace", return_value=(False, "/other")),
        contextlib.redirect_stdout(end_stream),
    ):
        h._on_session_end(session_id="s1")
    end_text = end_buffer.getvalue().decode("utf-8")
    assert "Turn 1 snapshot skipped: Empty workspace, no snapshot created." in end_text
    assert "saved" not in end_text


def test_turn_end_status_is_printable_on_ascii_stdout() -> None:
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="ascii", write_through=True)
    manager = MagicMock()
    manager.config = HermesPluginConfig(workspace="/ws", auto_checkpoint=True)
    manager.take_rollback_workspaces.return_value = set()
    manager.advance_turn.return_value = 1
    manager.create_checkpoint.return_value = CheckpointResult(
        success=True, message="", snapshot="abc123"
    )
    with (
        patch("hermes.get_manager", return_value=manager),
        patch("hermes.resolve_workspace_path", return_value="/ws"),
        patch("hermes.cwd_inside_workspace", return_value=(False, "/other")),
        contextlib.redirect_stdout(stream),
    ):
        h._on_session_end(session_id="s1")

    text = buffer.getvalue().decode("ascii")
    assert "Turn 1 snapshot saved" in text
    assert "abc123" in text
