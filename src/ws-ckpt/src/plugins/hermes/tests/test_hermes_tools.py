"""Tests for hermes plugin tools module.

Covers pure functions (_parse_workspace_policy_json, _render_workspace_policy,
_json/_ok/_err, check_ws_ckpt_available, map helpers) and handler dispatch
with subprocess mocked out.
"""

import errno
import json
import os
from unittest.mock import MagicMock, patch

import pytest

from hermes.checkpoint_manager import CommandOutput, get_manager
from hermes.tools import (
    _parse_workspace_policy_json,
    _render_workspace_policy,
    _json,
    _ok,
    _err,
    _run_ws_ckpt_cmd,
    _resolve_workspace,
    _require_workspace,
    _reject_if_cwd_inside_workspace,
    _persist_plugin_yaml,
    check_ws_ckpt_available,
    handle_ws_ckpt_config,
    handle_ws_ckpt_checkpoint,
    handle_ws_ckpt_rollback,
    handle_ws_ckpt_list,
    handle_ws_ckpt_diff,
    handle_ws_ckpt_delete,
    handle_ws_ckpt_status,
    TOOLS,
)


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------


class TestJsonHelpers:
    def test_json(self):
        assert json.loads(_json({"a": 1})) == {"a": 1}

    def test_ok(self):
        result = json.loads(_ok("done"))
        assert result["success"] is True
        assert result["output"] == "done"

    def test_err(self):
        result = json.loads(_err("bad"))
        assert result["success"] is False
        assert result["error"] == "bad"


# ---------------------------------------------------------------------------
# _parse_workspace_policy_json
# ---------------------------------------------------------------------------


class TestParseWorkspacePolicyJson:
    def _v1_doc(self, effective):
        return json.dumps({"schema": "ws-ckpt-policy/v1", "effective": effective})

    def test_invalid_json(self):
        r = _parse_workspace_policy_json("not json")
        assert r["kind"] == "parse-error"

    def test_non_object_root(self):
        r = _parse_workspace_policy_json('"hello"')
        assert r["kind"] == "parse-error"

    def test_wrong_schema(self):
        r = _parse_workspace_policy_json(json.dumps({"schema": "v99"}))
        assert r["kind"] == "parse-error"
        assert "v99" in r["reason"]

    def test_missing_effective(self):
        r = _parse_workspace_policy_json(json.dumps({"schema": "ws-ckpt-policy/v1"}))
        assert r["kind"] == "parse-error"

    def test_disabled(self):
        r = _parse_workspace_policy_json(self._v1_doc({"is_disabled": True}))
        assert r["kind"] == "disabled"

    def test_count_mode(self):
        r = _parse_workspace_policy_json(self._v1_doc({
            "auto_cleanup_keep": {"mode": "count", "count": 5}
        }))
        assert r == {"kind": "count", "num": 5}

    def test_count_zero(self):
        r = _parse_workspace_policy_json(self._v1_doc({
            "auto_cleanup_keep": {"mode": "count", "count": 0}
        }))
        assert r == {"kind": "count", "num": 0}

    def test_count_bool_rejected(self):
        r = _parse_workspace_policy_json(self._v1_doc({
            "auto_cleanup_keep": {"mode": "count", "count": True}
        }))
        assert r["kind"] == "parse-error"

    def test_count_negative_rejected(self):
        r = _parse_workspace_policy_json(self._v1_doc({
            "auto_cleanup_keep": {"mode": "count", "count": -1}
        }))
        assert r["kind"] == "parse-error"

    def test_count_float_rejected(self):
        r = _parse_workspace_policy_json(self._v1_doc({
            "auto_cleanup_keep": {"mode": "count", "count": 3.5}
        }))
        assert r["kind"] == "parse-error"

    def test_age_mode(self):
        r = _parse_workspace_policy_json(self._v1_doc({
            "auto_cleanup_keep": {"mode": "age", "raw": "7d"}
        }))
        assert r == {"kind": "age", "duration": "7d"}

    def test_age_raw_not_string(self):
        r = _parse_workspace_policy_json(self._v1_doc({
            "auto_cleanup_keep": {"mode": "age", "raw": 42}
        }))
        assert r["kind"] == "parse-error"

    def test_unknown_mode(self):
        r = _parse_workspace_policy_json(self._v1_doc({
            "auto_cleanup_keep": {"mode": "fancy"}
        }))
        assert r["kind"] == "parse-error"

    def test_missing_auto_cleanup_keep(self):
        r = _parse_workspace_policy_json(self._v1_doc({"is_disabled": False}))
        assert r["kind"] == "parse-error"


# ---------------------------------------------------------------------------
# _render_workspace_policy
# ---------------------------------------------------------------------------


class TestRenderWorkspacePolicy:
    def _v1(self, effective):
        return json.dumps({"schema": "ws-ckpt-policy/v1", "effective": effective})

    def test_disabled(self):
        lines = _render_workspace_policy(self._v1({"is_disabled": True}), "/ws")
        text = "\n".join(lines)
        assert "disabled" in text

    def test_count(self):
        lines = _render_workspace_policy(
            self._v1({"auto_cleanup_keep": {"mode": "count", "count": 10}}), "/ws"
        )
        text = "\n".join(lines)
        assert "10" in text

    def test_age(self):
        lines = _render_workspace_policy(
            self._v1({"auto_cleanup_keep": {"mode": "age", "raw": "24h"}}), "/ws"
        )
        text = "\n".join(lines)
        assert "24h" in text

    def test_parse_error(self):
        lines = _render_workspace_policy("not json", "/ws")
        text = "\n".join(lines)
        assert "schema" in text.lower() or "not valid JSON" in text


# ---------------------------------------------------------------------------
# _run_ws_ckpt_cmd
# ---------------------------------------------------------------------------


class TestRunWsCkptCmd:
    @patch("hermes.tools.subprocess.run")
    def test_success(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="ok\n", stderr="")
        ok, output = _run_ws_ckpt_cmd(["ws-ckpt", "status"])
        assert ok is True
        assert output == "ok"

    @patch("hermes.tools.subprocess.run")
    def test_failure(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="err msg")
        ok, output = _run_ws_ckpt_cmd(["ws-ckpt", "status"])
        assert ok is False
        assert output == "err msg"

    @patch("hermes.tools.subprocess.run")
    def test_timeout(self, mock_run):
        import subprocess
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="ws-ckpt", timeout=240)
        ok, output = _run_ws_ckpt_cmd(["ws-ckpt", "status"])
        assert ok is False
        assert "timed out" in output.lower()

    @patch("hermes.tools.subprocess.run")
    def test_file_not_found(self, mock_run):
        mock_run.side_effect = FileNotFoundError()
        ok, output = _run_ws_ckpt_cmd(["ws-ckpt", "status"])
        assert ok is False
        assert "not found" in output.lower()

    @patch("hermes.tools.subprocess.run")
    def test_generic_exception(self, mock_run):
        mock_run.side_effect = RuntimeError("boom")
        ok, output = _run_ws_ckpt_cmd(["ws-ckpt", "status"])
        assert ok is False
        assert "boom" in output


# ---------------------------------------------------------------------------
# check_ws_ckpt_available
# ---------------------------------------------------------------------------


class TestCheckWsCkptAvailable:
    def test_caches_result(self):
        import hermes.tools as t
        original = t._ws_ckpt_available
        try:
            t._ws_ckpt_available = None
            with patch("hermes.tools.shutil.which", return_value="/usr/bin/ws-ckpt"):
                assert check_ws_ckpt_available() is True
            assert t._ws_ckpt_available is True
            # Second call should use cache, not call which again
            with patch("hermes.tools.shutil.which", return_value=None):
                assert check_ws_ckpt_available() is True
        finally:
            t._ws_ckpt_available = original

    def test_not_available(self):
        import hermes.tools as t
        original = t._ws_ckpt_available
        try:
            t._ws_ckpt_available = None
            with patch("hermes.tools.shutil.which", return_value=None):
                assert check_ws_ckpt_available() is False
        finally:
            t._ws_ckpt_available = original


# ---------------------------------------------------------------------------
# Handlers (with _require_workspace mocked)
# ---------------------------------------------------------------------------


class TestHandlers:
    @patch("hermes.tools._require_workspace", return_value=("", _err("No workspace")))
    def test_checkpoint_no_workspace(self, _):
        result = json.loads(handle_ws_ckpt_checkpoint({}))
        assert result["success"] is False

    @patch("hermes.tools._require_workspace", return_value=("", _err("No workspace")))
    def test_list_no_workspace(self, _):
        result = json.loads(handle_ws_ckpt_list({}))
        assert result["success"] is False

    @patch("hermes.tools._require_workspace", return_value=("", _err("No workspace")))
    def test_status_no_workspace(self, _):
        result = json.loads(handle_ws_ckpt_status({}))
        assert result["success"] is False

    def test_diff_missing_from(self):
        with patch("hermes.tools._require_workspace", return_value=("/ws", None)):
            result = json.loads(handle_ws_ckpt_diff({"to": "b"}))
        assert result["success"] is False

    def test_diff_missing_to(self):
        with patch("hermes.tools._require_workspace", return_value=("/ws", None)):
            result = json.loads(handle_ws_ckpt_diff({"from": "a"}))
        assert result["success"] is False

    def test_delete_missing_snapshot(self):
        result = json.loads(handle_ws_ckpt_delete({}))
        assert result["success"] is False

    def test_checkpoint_missing_id(self):
        with patch("hermes.tools._resolve_workspace", return_value=("/ws", None)):
            with patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None):
                result = json.loads(handle_ws_ckpt_checkpoint({}))
        assert result["success"] is False

    @pytest.mark.parametrize(
        ("field", "value"), [("id", 123), ("workspace", 123), ("workspace", False)]
    )
    @patch("hermes.tools._require_workspace", return_value=("/default", None))
    @patch("hermes.tools._resolve_and_check_workspace_cwd", return_value=("/default", None))
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "created"))
    def test_checkpoint_rejects_non_string_args(
        self, mock_cmd, mock_cwd_guard, mock_default, field, value
    ):
        result = json.loads(handle_ws_ckpt_checkpoint({"id": "snap1", field: value}))

        assert result == {"success": False, "error": f"'{field}' must be a string"}
        mock_default.assert_not_called()
        mock_cwd_guard.assert_not_called()
        mock_cmd.assert_not_called()

    @pytest.mark.parametrize("value", [5, True, ["note"], {"text": "note"}, None])
    @patch("hermes.tools._resolve_workspace", return_value=("/default", None))
    @patch("hermes.tools._resolve_and_check_workspace_cwd", return_value=("/default", None))
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "created"))
    def test_checkpoint_rejects_non_string_message(
        self, mock_cmd, mock_cwd_guard, mock_resolve, value
    ):
        result = json.loads(handle_ws_ckpt_checkpoint({"id": "snap1", "message": value}))

        assert result == {"success": False, "error": "'message' must be a string"}
        mock_cmd.assert_not_called()
        mock_cwd_guard.assert_not_called()
        mock_resolve.assert_not_called()

    def test_rollback_missing_target(self):
        result = json.loads(handle_ws_ckpt_rollback({}))
        assert result["success"] is False

    @pytest.mark.parametrize("value", [123, True, ["snap1"], {"id": "snap1"}, None])
    @patch("hermes.tools.get_manager")
    @patch("hermes.tools._resolve_workspace", return_value=("/default", None))
    @patch("hermes.tools._resolve_and_check_workspace_cwd", return_value=("/default", None))
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "rolled back"))
    def test_rollback_rejects_non_string_target(
        self, mock_cmd, mock_cwd_guard, mock_resolve, mock_manager, value
    ):
        result = json.loads(handle_ws_ckpt_rollback({"target": value}))

        assert result == {"success": False, "error": "'target' must be a string"}
        mock_cmd.assert_not_called()
        mock_cwd_guard.assert_not_called()
        mock_resolve.assert_not_called()
        mock_manager.assert_not_called()

    @pytest.mark.parametrize(
        ("args", "field"),
        [
            ({"from": 1}, "from"),
            ({"from": False}, "from"),
            ({"from": ["snap1"]}, "from"),
            ({"from": {"id": "snap1"}}, "from"),
            ({"from": None}, "from"),
            ({"from": "snap1", "to": 2}, "to"),
            ({"from": "snap1", "to": True}, "to"),
            ({"from": "snap1", "to": ["snap2"]}, "to"),
            ({"from": "snap1", "to": {"id": "snap2"}}, "to"),
            ({"from": "snap1", "to": None}, "to"),
        ],
    )
    @patch("hermes.tools._require_workspace", return_value=("/default", None))
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "diff"))
    def test_diff_rejects_non_string_ids(self, mock_cmd, mock_workspace, args, field):
        result = json.loads(handle_ws_ckpt_diff(args))

        assert result == {"success": False, "error": f"'{field}' must be a string"}
        mock_workspace.assert_not_called()
        mock_cmd.assert_not_called()

    @pytest.mark.parametrize("value", [1, True, ["snap1"], {"id": "snap1"}, None])
    @patch("hermes.tools._resolve_workspace", return_value=("/default", None))
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "deleted"))
    def test_delete_rejects_non_string_snapshot(self, mock_cmd, mock_resolve, value):
        result = json.loads(handle_ws_ckpt_delete({"snapshot": value}))

        assert result == {"success": False, "error": "'snapshot' must be a string"}
        mock_resolve.assert_not_called()
        mock_cmd.assert_not_called()

    def test_rollback_both_target_and_num_ancestors(self):
        result = json.loads(handle_ws_ckpt_rollback({"target": "snap1", "num_ancestors": 2}))
        assert result["success"] is False
        assert "mutually exclusive" in result["error"]

    @pytest.mark.parametrize("num_ancestors", [
        0, -1, 0.0, -1.0, 1.5, 2.9, True, False, "2", "2.0", "abc", "", [], {},
        float("nan"), float("inf"), float("-inf"),
    ])
    @pytest.mark.parametrize("preview", [False, True])
    def test_rollback_num_ancestors_invalid(self, num_ancestors, preview):
        with (
            patch("hermes.tools._resolve_workspace", return_value=("/ws", None)) as mock_workspace,
            patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None),
            patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "rolled back")) as mock_cmd,
            patch("hermes.tools.get_manager") as mock_manager,
        ):
            result = json.loads(handle_ws_ckpt_rollback({
                "num_ancestors": num_ancestors, "preview": preview,
            }))
        assert result == {
            "success": False, "error": "'num_ancestors' must be an integer >= 1",
        }
        mock_workspace.assert_not_called()
        mock_cmd.assert_not_called()
        mock_manager.assert_not_called()

    @pytest.mark.parametrize("num_ancestors, depth", [
        (1, "1"), (2, "2"), (10, "10"), (1.0, "1"), (2.0, "2"), (2e0, "2"),
    ])
    @pytest.mark.parametrize("preview", [False, True])
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "rolled back"))
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_rollback_num_ancestors_success(
        self, _ws, _cwd, mock_cmd, num_ancestors, depth, preview
    ):
        result = json.loads(handle_ws_ckpt_rollback({
            "num_ancestors": num_ancestors, "preview": preview,
        }))
        assert result["success"] is True
        expected_cmd = ["ws-ckpt", "rollback", "-w", "/ws", "-n", depth]
        if preview:
            expected_cmd.append("--preview")
        mock_cmd.assert_called_once_with(expected_cmd)

    @pytest.mark.parametrize("raw_json, depth", [
        ('{"num_ancestors": 2}', "2"),
        ('{"num_ancestors": 2.0}', "2"),
        ('{"num_ancestors": 2e0}', "2"),
    ])
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "rolled back"))
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_rollback_json_integral_numbers(self, _ws, _cwd, mock_cmd, raw_json, depth):
        result = json.loads(handle_ws_ckpt_rollback(json.loads(raw_json)))
        assert result["success"] is True
        mock_cmd.assert_called_once_with(["ws-ckpt", "rollback", "-w", "/ws", "-n", depth])

    def test_rollback_json_fractional_number(self):
        with patch("hermes.tools._run_ws_ckpt_cmd") as mock_cmd:
            result = json.loads(handle_ws_ckpt_rollback(json.loads('{"num_ancestors": 2.9}')))
        assert result == {
            "success": False, "error": "'num_ancestors' must be an integer >= 1",
        }
        mock_cmd.assert_not_called()

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "rolled back"))
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_rollback_sets_skip_flag(self, _ws, _cwd, _cmd):
        mgr = get_manager()
        mgr.rollback_workspaces_by_session.clear()
        handle_ws_ckpt_rollback({"target": "snap1"}, session_id="conv-a", task_id="t1")
        assert mgr.rollback_workspaces_by_session == {"conv-a": {"/ws"}}

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "rolled back"))
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_rollback_without_session_does_not_set_skip_flag(self, _ws, _cwd, _cmd):
        mgr = get_manager()
        mgr.rollback_workspaces_by_session.clear()
        assert json.loads(handle_ws_ckpt_rollback({"target": "snap1"}))["success"]
        assert not mgr.rollback_workspaces_by_session

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "preview"))
    @patch("hermes.tools._reject_if_cwd_inside_workspace")
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_rollback_preview_does_not_set_skip_flag(self, _ws, _cwd, _cmd):
        mgr = get_manager()
        mgr.rollback_workspaces_by_session.clear()
        handle_ws_ckpt_rollback({"target": "snap1", "preview": True}, session_id="conv-a")
        assert not mgr.rollback_workspaces_by_session

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(False, "failed"))
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_rollback_failure_does_not_set_skip_flag(self, _ws, _cwd, _cmd):
        mgr = get_manager()
        mgr.rollback_workspaces_by_session.clear()
        handle_ws_ckpt_rollback({"target": "snap1"}, session_id="conv-a")
        assert not mgr.rollback_workspaces_by_session

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "Rollback preview\nM  file.txt"))
    @patch("hermes.tools._reject_if_cwd_inside_workspace")
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_rollback_preview(self, _ws, mock_cwd, mock_cmd):
        result = json.loads(handle_ws_ckpt_rollback({"target": "snap1", "preview": True}))
        assert result["success"] is True
        assert "M  file.txt" in result["output"]
        assert "--preview" in mock_cmd.call_args[0][0]
        mock_cwd.assert_not_called()

    @pytest.mark.parametrize("preview", ["true", "TRUE", "1", "yes", "on"])
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "Rollback preview"))
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_rollback_string_preview_is_still_a_preview(self, _ws, mock_cmd, preview):
        result = json.loads(handle_ws_ckpt_rollback({"target": "snap1", "preview": preview}))
        assert result["success"] is True
        assert "--preview" in mock_cmd.call_args[0][0]

    @pytest.mark.parametrize("preview", [None, "", "   ", "\t", "maybe", 2, {}])
    def test_rollback_ambiguous_preview_is_rejected(self, preview):
        with (
            patch("hermes.tools._resolve_workspace", return_value=("/ws", None)) as mock_workspace,
            patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None),
            patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "rolled back")) as mock_cmd,
            patch("hermes.tools.get_manager") as mock_manager,
        ):
            result = json.loads(handle_ws_ckpt_rollback({"target": "snap1", "preview": preview}))
        assert result == {"success": False, "error": "'preview' must be a boolean"}
        mock_workspace.assert_not_called()
        mock_cmd.assert_not_called()
        mock_manager.assert_not_called()

    @pytest.mark.parametrize(
        ("workspace_args", "expected_workspace"),
        [
            ({}, "/default"),
            ({"workspace": "  "}, "/default"),
            ({"workspace": "  /explicit  "}, "/explicit"),
        ],
    )
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "snap1 created"))
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    @patch("hermes.tools._require_workspace", return_value=("/default", None))
    def test_checkpoint_success(
        self, _default, _cwd, mock_cmd, workspace_args, expected_workspace
    ):
        result = json.loads(handle_ws_ckpt_checkpoint({"id": "  snap1  ", **workspace_args}))

        assert result == {"success": True, "output": "snap1 created"}
        mock_cmd.assert_called_once_with(
            [
                "ws-ckpt", "checkpoint", "-w", expected_workspace, "-s", "snap1",
                "--message", "manual checkpoint",
            ]
        )

    @patch("hermes.tools.subprocess.run")
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_rollback_uses_cleanup_compatible_timeout(self, _ws, _cwd, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="rolled back", stderr="")
        result = json.loads(handle_ws_ckpt_rollback({"target": "snap1"}))
        assert result["success"] is True
        assert mock_run.call_args.kwargs["timeout"] == 240

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "ID  MESSAGE"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_list_success(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_list({}))
        assert result["success"] is True

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "diff output"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_diff_success(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_diff({"from": "a", "to": "b"}))
        assert result["success"] is True

    @pytest.mark.parametrize("handler,args", [
        (handle_ws_ckpt_diff, {"from": "snap1"}),
        (handle_ws_ckpt_rollback, {"target": "snap1", "preview": True}),
    ])
    def test_diff_path_encoding_error_reaches_agent(self, handler, args):
        diagnostic = (
            r'Error [UnsupportedWorkspacePath]: mkfile path cannot be represented as UTF-8: '
            r'"./snap/bad\\377"'
        )
        with (
            patch("hermes.tools._require_workspace", return_value=("/ws", None)),
            patch("hermes.tools._resolve_workspace", return_value=("/ws", None)),
            patch("hermes.tools.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr=diagnostic)
            result = json.loads(handler(args))
        assert result["success"] is False
        assert "NOT retryable until the filename is fixed" in result["error"]
        assert diagnostic in result["error"]

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "deleted"))
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_delete_success(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_delete({"snapshot": "snap1"}))
        assert result["success"] is True

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "running"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_status_success(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_status({}))
        assert result["success"] is True


# ---------------------------------------------------------------------------
# TOOLS tuple
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _resolve_workspace / _require_workspace / _reject_if_cwd_inside_workspace
# ---------------------------------------------------------------------------


class TestResolveWorkspace:
    @patch("hermes.tools.get_manager")
    def test_explicit_workspace(self, mock_mgr):
        mock_mgr.return_value.config.workspace = "/ws"
        ws, err = _resolve_workspace({"workspace": "/explicit"})
        assert ws == "/explicit"
        assert err is None

    @patch("hermes.tools.get_manager")
    def test_fallback_to_default(self, mock_mgr):
        mock_mgr.return_value.config.workspace = "/ws"
        ws, err = _resolve_workspace({})
        assert ws == "/ws"
        assert err is None

    @patch("hermes.tools.get_manager")
    def test_no_workspace(self, mock_mgr):
        mock_mgr.return_value.config.workspace = ""
        ws, err = _resolve_workspace({})
        assert ws == ""
        assert err is not None


class TestRejectIfCwdInsideWorkspace:
    @patch("hermes.tools.cwd_inside_workspace", return_value=(True, "/ws/sub"))
    def test_inside(self, _):
        result = _reject_if_cwd_inside_workspace("/ws")
        assert result is not None
        parsed = json.loads(result)
        assert parsed["success"] is False

    @patch("hermes.tools.cwd_inside_workspace", return_value=(False, "/other"))
    def test_outside(self, _):
        result = _reject_if_cwd_inside_workspace("/ws")
        assert result is None

    @pytest.mark.parametrize("exc", [ValueError("embedded null"), OSError("EACCES"), RuntimeError("loop")])
    def test_resolution_error_refuses(self, exc):
        with patch("hermes.tools.cwd_inside_workspace", side_effect=exc):
            result = _reject_if_cwd_inside_workspace("/ws")
        assert result is not None
        parsed = json.loads(result)
        assert parsed["success"] is False
        assert parsed["retryable"] is False
        assert "Refused" in parsed["error"]


# ---------------------------------------------------------------------------
# handle_ws_ckpt_config
# ---------------------------------------------------------------------------


class TestHandleWsCkptConfig:
    @patch("hermes.tools._require_workspace")
    @patch("hermes.tools._run_ws_ckpt_cmd")
    def test_config_rejects_non_string_action(self, mock_cmd, mock_workspace):
        result = json.loads(handle_ws_ckpt_config({"action": 1}))

        assert result == {"success": False, "error": "'action' must be a string"}
        mock_workspace.assert_not_called()
        mock_cmd.assert_not_called()

    @pytest.mark.parametrize("value", [7, True, ["workspace"], {"key": "x"}, None])
    @patch("hermes.tools._persist_plugin_yaml")
    @patch("hermes.tools._require_workspace")
    @patch("hermes.tools._run_ws_ckpt_cmd")
    def test_config_rejects_non_string_key(
        self, mock_cmd, mock_workspace, mock_persist, value
    ):
        result = json.loads(
            handle_ws_ckpt_config({"action": "update", "key": value, "value": "/new"})
        )

        assert result == {"success": False, "error": "'key' must be a string"}
        mock_cmd.assert_not_called()
        mock_workspace.assert_not_called()
        mock_persist.assert_not_called()

    # --- view ---
    @pytest.mark.parametrize("args", [{}, {"action": ""}, {"action": "  VIEW  "}])
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, '{"schema":"ws-ckpt-policy/v1","effective":{"is_disabled":true}}'))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    @patch("hermes.tools.load_config")
    def test_view_success(self, mock_cfg, _ws, mock_cmd, args):
        from hermes.config import HermesPluginConfig
        mock_cfg.return_value = HermesPluginConfig(workspace="/ws", auto_checkpoint=False)
        result = json.loads(handle_ws_ckpt_config(args))
        assert result["success"] is True
        assert "autoCheckpoint" in result["output"]
        assert "auto-cleanup disabled" in result["output"]
        mock_cmd.assert_called_once_with(["ws-ckpt", "config", "-w", "/ws", "--format", "json"])

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(False, "daemon down"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    @patch("hermes.tools.load_config")
    def test_view_daemon_failure(self, mock_cfg, _ws, _cmd):
        from hermes.config import HermesPluginConfig
        mock_cfg.return_value = HermesPluginConfig(workspace="/ws", auto_checkpoint=False)
        result = json.loads(handle_ws_ckpt_config({"action": "view"}))
        assert result["success"] is True
        assert "failed to query" in result["output"]

    @patch("hermes.tools._require_workspace", return_value=("", _err("No workspace")))
    def test_view_no_workspace(self, _):
        result = json.loads(handle_ws_ckpt_config({"action": "view"}))
        assert result["success"] is False

    @pytest.mark.parametrize(
        ("configured", "effective", "workspace"),
        [(True, False, "/ws"), (False, False, "/ws"), (True, False, "")],
    )
    def test_view_reports_runtime_auto_checkpoint_without_daemon(
        self, configured, effective, workspace
    ):
        from hermes.checkpoint_manager import CheckpointManager
        from hermes.config import HermesPluginConfig

        saved = HermesPluginConfig(workspace=workspace, auto_checkpoint=configured)
        manager = CheckpointManager(
            HermesPluginConfig(workspace=workspace, auto_checkpoint=configured)
        )
        manager.set_auto_checkpoint(effective)
        with (
            patch("hermes.tools.load_config", return_value=saved),
            patch("hermes.tools.get_manager", return_value=manager),
            patch("hermes.tools._run_ws_ckpt_cmd", return_value=(False, "daemon down")) as cmd,
        ):
            result = json.loads(handle_ws_ckpt_config({"action": "view"}))

        assert result["success"] is bool(workspace)
        output = result["output"]
        assert f"autoCheckpoint: {configured}" in output
        assert f"autoCheckpointRuntime: {effective}" in output
        assert ("disabled at runtime" in output) is (configured and not effective)
        if workspace:
            assert "daemon down" in output
            cmd.assert_called_once()
        else:
            assert "No workspace configured" in result["error"]
            cmd.assert_not_called()

    # --- unknown action ---
    def test_unknown_action(self):
        result = json.loads(handle_ws_ckpt_config({"action": "destroy"}))
        assert result["success"] is False
        assert "Unknown action" in result["error"]

    # --- update without key ---
    def test_update_no_key(self):
        result = json.loads(handle_ws_ckpt_config({"action": "update"}))
        assert result["success"] is False
        assert "Usage" in result["error"]

    # --- update unknown key ---
    def test_update_unknown_key(self):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "badKey"}))
        assert result["success"] is False
        assert "Unknown config key" in result["error"]

    # --- maxSnapshotsNum ---
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsNum_no_value(self, _):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "maxSnapshotsNum"}))
        assert result["success"] is False
        assert "requires a value" in result["error"]

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "reset"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsNum_unset(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "maxSnapshotsNum", "value": "unset"}))
        assert result["success"] is True
        assert "unset" in result["output"]

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(False, "fail"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsNum_unset_failure(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "maxSnapshotsNum", "value": "unset"}))
        assert result["success"] is False

    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsNum_invalid(self, _):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "maxSnapshotsNum", "value": "abc"}))
        assert result["success"] is False
        assert "positive integer" in result["error"]

    @pytest.mark.parametrize(
        "value",
        ["1_0", "1__0", "_10", "10_", "١٠", "１０", "1 0", "1.0", "1e1", "--1", "+-1"],
    )
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "ok"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsNum_rejects_non_decimal_spellings(self, _ws, cmd, value: str) -> None:
        result = json.loads(handle_ws_ckpt_config(
            {"action": "update", "key": "maxSnapshotsNum", "value": value}
        ))
        assert result["success"] is False
        assert "positive integer" in result["error"]
        cmd.assert_not_called()

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("+07", "7"), (" 7 ", "7"), (7, "7")],
    )
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "ok"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsNum_normalizes_decimal_forms(self, _ws, cmd, value, expected: str) -> None:
        result = json.loads(handle_ws_ckpt_config(
            {"action": "update", "key": "maxSnapshotsNum", "value": value}
        ))
        assert result["success"] is True
        cmd.assert_called_once_with(
            ["ws-ckpt", "config", "-w", "/ws", "--format", "json", "--enable-auto-cleanup", "--auto-cleanup-keep", expected]
        )

    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsNum_zero(self, _):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "maxSnapshotsNum", "value": "0"}))
        assert result["success"] is False

    @patch("hermes.tools._run_ws_ckpt_cmd")
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsNum_success(self, _ws, _cmd):
        effective = {"is_disabled": False, "auto_cleanup_keep": {"mode": "count", "count": 7}}
        _cmd.return_value = True, json.dumps({"schema": "ws-ckpt-policy/v1", "effective": effective})
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "maxSnapshotsNum", "value": "7"}))
        assert result["success"] is True
        assert "(auto-cleanup enabled, keep 7)" in result["output"]
        _cmd.assert_called_once_with(
            ["ws-ckpt", "config", "-w", "/ws", "--format", "json", "--enable-auto-cleanup", "--auto-cleanup-keep", "7"]
        )

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(False, "error"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsNum_cmd_failure(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "maxSnapshotsNum", "value": "10"}))
        assert result["success"] is False

    # --- maxSnapshotsDuration ---
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsDuration_no_value(self, _):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "maxSnapshotsDuration"}))
        assert result["success"] is False

    @pytest.mark.parametrize("value", ["7", "+7", "0", " 7 ", "07"])
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "ok"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsDuration_rejects_unitless(self, _ws, cmd, value: str) -> None:
        result = json.loads(handle_ws_ckpt_config(
            {"action": "update", "key": "maxSnapshotsDuration", "value": value}
        ))
        assert result["success"] is False
        for hint in ("maxSnapshotsDuration", "s/m/h/d/w", "7d", "maxSnapshotsNum"):
            assert hint in result["error"]
        cmd.assert_not_called()

    @pytest.mark.parametrize("value", ["7d", "24h", "1.5d", "1s", "5m", "2w", "7D"])
    @patch("hermes.tools._run_ws_ckpt_cmd")
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsDuration_success(self, _ws, _cmd, value: str) -> None:
        effective = {"is_disabled": False, "auto_cleanup_keep": {"mode": "age", "raw": value}}
        _cmd.return_value = True, json.dumps({"schema": "ws-ckpt-policy/v1", "effective": effective})
        result = json.loads(handle_ws_ckpt_config(
            {"action": "update", "key": "maxSnapshotsDuration", "value": value}
        ))
        assert result["success"] is True
        assert f"(auto-cleanup enabled, keep {value})" in result["output"]
        _cmd.assert_called_once_with(
            ["ws-ckpt", "config", "-w", "/ws", "--format", "json", "--enable-auto-cleanup", "--auto-cleanup-keep", value]
        )

    @patch("hermes.tools._run_ws_ckpt_cmd")
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_positive_effective_duration(self, _ws, cmd) -> None:
        effective = {"is_disabled": False, "auto_cleanup_keep": {"mode": "age", "raw": "7d"}}
        cmd.return_value = True, json.dumps({"schema": "ws-ckpt-policy/v1", "effective": effective})
        args = {"action": "update", "key": "maxSnapshotsDuration", "value": "7d"}
        assert "(auto-cleanup enabled, keep 7d)" in json.loads(handle_ws_ckpt_config(args))["output"]

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "reset"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsDuration_unset(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "maxSnapshotsDuration", "value": "unset"}))
        assert result["success"] is True
        assert "Cleared: maxSnapshotsDuration unset" in result["output"]
        _cmd.assert_called_once_with(["ws-ckpt", "config", "-w", "/ws", "--reset"])

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(False, "error"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_maxSnapshotsDuration_cmd_failure(self, _ws, _cmd) -> None:
        result = json.loads(handle_ws_ckpt_config(
            {"action": "update", "key": "maxSnapshotsDuration", "value": "7d"}
        ))
        assert result["success"] is False
        assert result["error"] == "Failed to configure workspace /ws: error"

    @patch("hermes.tools._require_workspace", return_value=("", _err("No workspace")))
    def test_maxSnapshotsNum_no_workspace(self, _):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "maxSnapshotsNum", "value": "5"}))
        assert result["success"] is False

    # --- autoCheckpoint ---
    def test_autoCheckpoint_no_value(self):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "autoCheckpoint"}))
        assert result["success"] is False

    def test_autoCheckpoint_invalid_value(self):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "autoCheckpoint", "value": "maybe"}))
        assert result["success"] is False

    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    @patch("hermes.tools.get_manager")
    def test_autoCheckpoint_true(self, mock_mgr, _cwd, _ws, _persist):
        mock_mgr.return_value = MagicMock()
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "autoCheckpoint", "value": "true"}))
        assert result["success"] is True

    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_autoCheckpoint_false(self, mock_mgr, _persist):
        mock_mgr.return_value = MagicMock()
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "autoCheckpoint", "value": "false"}))
        assert result["success"] is True

    @patch("hermes.tools._persist_plugin_yaml", return_value="save error")
    @patch("hermes.tools.get_manager")
    def test_autoCheckpoint_persist_failure(self, mock_mgr, _persist):
        mock_mgr.return_value = MagicMock()
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "autoCheckpoint", "value": "false"}))
        assert result["success"] is False
        assert "persist" in result["error"].lower()

    @pytest.mark.parametrize("val", ["1", "yes", "on", "enabled"])
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    @patch("hermes.tools.get_manager")
    def test_autoCheckpoint_truthy_aliases(self, mock_mgr, _cwd, _ws, _persist, val):
        mock_mgr.return_value = MagicMock()
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "autoCheckpoint", "value": val}))
        assert result["success"] is True

    @pytest.mark.parametrize("val", ["0", "no", "off", "disabled"])
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_autoCheckpoint_falsy_aliases(self, mock_mgr, _persist, val):
        mock_mgr.return_value = MagicMock()
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "autoCheckpoint", "value": val}))
        assert result["success"] is True

    # --- workspace ---
    def test_workspace_no_value(self):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "workspace"}))
        assert result["success"] is False

    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_workspace_success(self, mock_mgr, _persist):
        mgr = MagicMock()
        # Cron migration resolves the previous workspace as a real selector.
        mgr.config.workspace = "/old"
        mgr.status_workspace.return_value = CommandOutput(0, "Daemon Status", "")
        mock_mgr.return_value = mgr
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "workspace", "value": "/new"}))
        assert result["success"] is True
        assert "/new" in result["output"]
        assert "Failed to verify" not in result["output"]
        assert "Failed to initialize" not in result["output"]
        mgr.status_workspace.assert_called_once_with(workspace="/new")
        mgr.init_workspace.assert_not_called()

    @patch("hermes.cron.CrontabManager.migrate", return_value=[])
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_workspace_update_already_registered_skips_init(
        self, mock_mgr, _persist, mock_migrate
    ):
        mgr = MagicMock()
        mgr.config.workspace = "/old"
        mgr.config.cron_schedules = []
        mgr.status_workspace.return_value = CommandOutput(0, "Daemon Status", "")
        mock_mgr.return_value = mgr

        result = json.loads(
            handle_ws_ckpt_config({"action": "update", "key": "workspace", "value": "/new"})
        )

        assert result["success"] is True
        assert result["output"] == "Config updated: workspace = /new"
        mgr.status_workspace.assert_called_once_with(workspace="/new")
        mgr.init_workspace.assert_not_called()
        mock_migrate.assert_called_once_with("/old", "/new", [])

    @patch("hermes.tools._persist_plugin_yaml", return_value="error")
    @patch("hermes.tools.get_manager")
    def test_workspace_persist_failure(self, mock_mgr, _persist):
        mock_mgr.return_value = MagicMock()
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "workspace", "value": "/new"}))
        assert result["success"] is False
        mock_mgr.return_value.status_workspace.assert_not_called()
        mock_mgr.return_value.init_workspace.assert_not_called()

    @patch("hermes.cron.CrontabManager.migrate", return_value=[])
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    @patch("os.getcwd", return_value="/new/sub")
    def test_workspace_refuses_when_cwd_inside(self, _cwd, mock_mgr, _persist, mock_migrate):
        mock_mgr.return_value = MagicMock()
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "workspace", "value": "/new"}))
        assert result["success"] is False
        assert "Refused" in result["error"]
        mock_mgr.return_value.set_workspace.assert_not_called()
        mock_mgr.return_value.status_workspace.assert_not_called()
        mock_mgr.return_value.init_workspace.assert_not_called()
        mock_migrate.assert_not_called()
        _persist.assert_not_called()

    @pytest.mark.parametrize("ws_val", ["   ", "\t\n ", ""])
    @patch("hermes.cron.CrontabManager.migrate", return_value=[])
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_workspace_whitespace_only_rejected(self, mock_mgr, _persist, mock_migrate, ws_val):
        mgr = MagicMock()
        mgr.config.workspace = "/old"
        mgr.config.cron_schedules = ["0 * * * *"]
        mock_mgr.return_value = mgr
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "workspace", "value": ws_val}))
        assert result["success"] is False
        assert "requires a path value" in result["error"]
        _persist.assert_not_called()
        mgr.set_workspace.assert_not_called()
        mock_migrate.assert_not_called()

    @pytest.mark.parametrize("ws_val", [True, False, 123, ["/a"], {"path": "/a"}, None])
    @patch("hermes.cron.CrontabManager.migrate", return_value=[])
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_workspace_non_string_rejected_no_side_effects(self, mock_mgr, _persist, mock_migrate, ws_val):
        mgr = MagicMock()
        mgr.config.workspace = "/old"
        mgr.config.cron_schedules = ["0 * * * *"]
        mock_mgr.return_value = mgr
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "workspace", "value": ws_val}))
        assert result["success"] is False
        assert "requires" in result["error"] or "string" in result["error"]
        _persist.assert_not_called()
        mgr.set_workspace.assert_not_called()
        mock_migrate.assert_not_called()

    @pytest.mark.parametrize("ws_val", ["/tmp/a\x00b", "\x00", "/tmp/a\x07b", "/tmp/a\x7fb"])
    @patch("hermes.cron.CrontabManager.migrate", return_value=[])
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_workspace_nul_and_control_chars_rejected_no_side_effects(self, mock_mgr, _persist, mock_migrate, ws_val):
        mgr = MagicMock()
        mgr.config.workspace = "/old"
        mgr.config.cron_schedules = ["0 * * * *"]
        mock_mgr.return_value = mgr
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "workspace", "value": ws_val}))
        assert result["success"] is False
        assert "control" in result["error"] or "NUL" in result["error"]
        _persist.assert_not_called()
        mgr.set_workspace.assert_not_called()
        mock_migrate.assert_not_called()

    @patch("hermes.cron.CrontabManager.migrate", return_value=[])
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_workspace_valid_path_migrates_once(self, mock_mgr, _persist, mock_migrate):
        mgr = MagicMock()
        mgr.config.workspace = "/old"
        mgr.config.cron_schedules = ["0 * * * *"]
        mgr.status_workspace.return_value = CommandOutput(
            1, "", "\x1b[31mError [WorkspaceNotFound]: workspace not found: /new\x1b[0m"
        )
        mgr.init_workspace.return_value = CommandOutput(0, "ok", "")
        mock_mgr.return_value = mgr
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "workspace", "value": "  /new  "}))
        assert result["success"] is True
        _persist.assert_called_once_with(workspace="/new", cronSchedules=["0 * * * *"])
        mgr.set_workspace.assert_called_once_with("/new")
        mgr.status_workspace.assert_called_once_with(workspace="/new")
        mgr.init_workspace.assert_called_once_with(workspace="/new")
        mock_migrate.assert_called_once_with("/old", "/new", ["0 * * * *"])

    @pytest.mark.parametrize(
        "init_output",
        [
            CommandOutput(0, "initialized", ""),
            CommandOutput(
                1,
                "",
                "\x1b[31mError [AlreadyInitialized]: workspace is already registered: /new\x1b[0m",
            ),
        ],
    )
    @patch("hermes.cron.CrontabManager.migrate", return_value=[])
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_workspace_update_initializes_on_not_found_and_accepts_already_initialized(
        self, mock_mgr, _persist, mock_migrate, init_output
    ):
        mgr = MagicMock()
        mgr.config.workspace = "/old"
        mgr.config.cron_schedules = []
        mgr.status_workspace.return_value = CommandOutput(
            1, "", "\x1b[31mError [WorkspaceNotFound]: workspace not found: /new\x1b[0m"
        )
        mgr.init_workspace.return_value = init_output
        mock_mgr.return_value = mgr

        result = json.loads(
            handle_ws_ckpt_config({"action": "update", "key": "workspace", "value": "/new"})
        )

        assert result["success"] is True
        assert result["output"] == "Config updated: workspace = /new"
        mgr.status_workspace.assert_called_once_with(workspace="/new")
        mgr.init_workspace.assert_called_once_with(workspace="/new")
        mock_migrate.assert_called_once_with("/old", "/new", [])

    @pytest.mark.parametrize(
        ("workspace", "init_output", "expected_diag", "expected_cmd"),
        [
            (
                "/tmp/already exists",
                CommandOutput(1, "", "Error [InvalidPath]: path does not exist: /tmp/already exists"),
                "path does not exist: /tmp/already exists",
                "ws-ckpt init --workspace '/tmp/already exists'",
            ),
            (
                "/missing",
                CommandOutput(
                    1,
                    "",
                    "Error [InternalError]: init failed at 'demo Error [AlreadyInitialized]:'",
                ),
                "init failed at 'demo Error [AlreadyInitialized]:'",
                "ws-ckpt init --workspace /missing",
            ),
            (
                "/missing",
                CommandOutput(1, "stdout init failure.", "\x1b[31m\x1b[0m"),
                "stdout init failure. Config saved",
                "ws-ckpt init --workspace /missing",
            ),
            (
                "/missing",
                CommandOutput(2, "", ""),
                "ws-ckpt init exited with code 2. Config saved",
                "ws-ckpt init --workspace /missing",
            ),
        ],
    )
    @patch("hermes.cron.CrontabManager.migrate", return_value=["WARNING: cron migrate failed"])
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_workspace_update_warns_when_init_fails_and_keeps_saved_config(
        self, mock_mgr, _persist, mock_migrate, workspace, init_output, expected_diag, expected_cmd
    ):
        mgr = MagicMock()
        mgr.config.workspace = "/old"
        mgr.config.cron_schedules = ["0 * * * *"]
        mgr.status_workspace.return_value = CommandOutput(
            1, "", f"Error [WorkspaceNotFound]: workspace not found: {workspace}"
        )
        mgr.init_workspace.return_value = init_output
        mock_mgr.return_value = mgr

        result = json.loads(
            handle_ws_ckpt_config({"action": "update", "key": "workspace", "value": workspace})
        )

        assert result["success"] is True
        output = result["output"]
        assert f"Config updated: workspace = {workspace}" in output
        assert "WARNING: Failed to initialize workspace" in output
        assert expected_diag in output
        assert f"`{expected_cmd}`" in output
        assert ".." not in output
        assert "WARNING: cron migrate failed" in output
        assert output.index("Failed to initialize workspace") < output.index("cron migrate failed")
        _persist.assert_called_once_with(workspace=workspace, cronSchedules=["0 * * * *"])
        mgr.set_workspace.assert_called_once_with(workspace)
        mgr.status_workspace.assert_called_once_with(workspace=workspace)
        mgr.init_workspace.assert_called_once_with(workspace=workspace)
        mock_migrate.assert_called_once_with("/old", workspace, ["0 * * * *"])

    @pytest.mark.parametrize(
        ("workspace", "status_output", "expected_diag"),
        [
            (
                "/detached",
                CommandOutput(
                    1,
                    "",
                    "\x1b[31mError [InternalError]: workspace registered (ws_id=ws-123456) "
                    "but the registered path is no longer a workspace symlink "
                    "(Error [WorkspaceNotFound]: decoy); "
                    "run 'ws-ckpt recover -w /detached' to restore, then re-init\x1b[0m",
                ),
                "ws-ckpt recover -w /detached",
            ),
            (
                "/new",
                CommandOutput(1, "", "Error [InternalError]: daemon is not running"),
                "daemon is not running",
            ),
            (
                "/restricted",
                CommandOutput(1, "", "\x1b[31mError [PermissionDenied]: permission denied\x1b[0m"),
                "Error [PermissionDenied]: permission denied",
            ),
            (
                "/new",
                CommandOutput(1, "stdout status error.", "\x1b[31m\x1b[0m"),
                "stdout status error. Config saved",
            ),
            (
                "/new",
                CommandOutput(2, "", ""),
                "ws-ckpt status exited with code 2. Config saved",
            ),
        ],
    )
    @patch("hermes.cron.CrontabManager.migrate", return_value=["WARNING: cron migrate failed"])
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_workspace_update_warns_on_non_not_found_status_without_calling_init(
        self, mock_mgr, _persist, mock_migrate, workspace, status_output, expected_diag
    ):
        mgr = MagicMock()
        mgr.config.workspace = "/old"
        mgr.config.cron_schedules = ["0 * * * *"]
        mgr.status_workspace.return_value = status_output
        mock_mgr.return_value = mgr

        result = json.loads(
            handle_ws_ckpt_config({"action": "update", "key": "workspace", "value": workspace})
        )

        assert result["success"] is True
        output = result["output"]
        assert f"Config updated: workspace = {workspace}" in output
        assert f"WARNING: Failed to verify workspace {workspace}:" in output
        assert expected_diag in output
        assert "ws-ckpt init" not in output
        assert ".." not in output
        assert "WARNING: cron migrate failed" in output
        assert output.index("Failed to verify workspace") < output.index("cron migrate failed")
        _persist.assert_called_once_with(workspace=workspace, cronSchedules=["0 * * * *"])
        mgr.set_workspace.assert_called_once_with(workspace)
        mgr.status_workspace.assert_called_once_with(workspace=workspace)
        mgr.init_workspace.assert_not_called()
        mock_migrate.assert_called_once_with("/old", workspace, ["0 * * * *"])

    # --- cronSchedules ---
    def test_cronSchedules_no_value(self):
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "cronSchedules"}))
        assert result["success"] is False
        assert "requires a value" in result["error"]

    @patch("hermes.tools.get_manager")
    def test_cronSchedules_no_workspace(self, mock_mgr):
        mock_mgr.return_value.config.workspace = ""
        mock_mgr.return_value.config.cron_schedules = []
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "cronSchedules", "value": 'add "0 * * * *"'}))
        assert result["success"] is False

    @patch("hermes.cron.CrontabManager.sync_with_retry", return_value=True)
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_cronSchedules_add_success(self, mock_mgr, _persist, _cron):
        mock_mgr.return_value.config.workspace = "/ws"
        mock_mgr.return_value.config.cron_schedules = []
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "cronSchedules", "value": 'add "0 * * * *"'}))
        assert result["success"] is True
        assert "0 * * * *" in result["output"]

    @patch("hermes.tools.get_manager")
    def test_cronSchedules_add_invalid(self, mock_mgr):
        mock_mgr.return_value.config.workspace = "/ws"
        mock_mgr.return_value.config.cron_schedules = []
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "cronSchedules", "value": "add bad"}))
        assert result["success"] is False
        assert "Invalid cron" in result["error"]

    @patch("hermes.cron.CrontabManager.sync_with_retry", return_value=True)
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_cronSchedules_remove_success(self, mock_mgr, _persist, _cron):
        mock_mgr.return_value.config.workspace = "/ws"
        mock_mgr.return_value.config.cron_schedules = ["0 * * * *"]
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "cronSchedules", "value": "remove 0 * * * *"}))
        assert result["success"] is True

    @patch("hermes.cron.CrontabManager.sync_with_retry", return_value=True)
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_cronSchedules_set_success(self, mock_mgr, _persist, _cron):
        mock_mgr.return_value.config.workspace = "/ws"
        mock_mgr.return_value.config.cron_schedules = []
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "cronSchedules", "value": 'set ["0 * * * *"]'}))
        assert result["success"] is True

    @patch("hermes.cron.CrontabManager.sync_with_retry", return_value=False)
    @patch("hermes.tools._persist_plugin_yaml", return_value="")
    @patch("hermes.tools.get_manager")
    def test_cronSchedules_sync_failure(self, mock_mgr, _persist, _cron):
        mock_mgr.return_value.config.workspace = "/ws"
        mock_mgr.return_value.config.cron_schedules = []
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "cronSchedules", "value": 'add "0 * * * *"'}))
        assert result["success"] is True
        assert "WARNING" in result["output"]
        assert "after 3 attempts" in result["output"]
        assert "cron jobs may still be active" in result["output"]
        assert "manual retry" in result["output"]

    @pytest.mark.parametrize("lock_failure", [False, True])
    def test_cronSchedules_failed_removal_does_not_promise_session_retry(
        self, lock_failure
    ):
        from hermes.cron import CronLockError

        manager = MagicMock()
        manager.config.workspace = "/ws"
        manager.config.cron_schedules = ["0 * * * *"]
        lock_error = (
            CronLockError("timeout", "/cron.lockdir", "lock timed out")
            if lock_failure
            else None
        )
        with (
            patch("hermes.tools.get_manager", return_value=manager),
            patch("hermes.tools._persist_plugin_yaml", return_value="") as persist,
            patch("hermes.cron.CrontabManager.sync_with_retry", return_value=False) as sync,
            patch("hermes.cron.CrontabManager.last_lock_error", return_value=lock_error),
        ):
            result = json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "cronSchedules", "value": "set []"}
                )
            )

        assert result["success"] is True
        persist.assert_called_once_with(cronSchedules=[])
        sync.assert_called_once_with("/ws", [])
        assert manager.config.cron_schedules == []
        output = result["output"]
        assert "cron jobs may still be active" in output
        assert "Session start does not retry removal" in output
        assert "manual retry" not in output
        assert ("lock timed out" in output) is lock_failure
        assert ("after 3 attempts" in output) is not lock_failure

    def test_cronSchedules_lock_timeout_surfaces_lockdir_and_recovery_in_tool_output(
        self, tmp_path, monkeypatch
    ):
        import hermes.cron as cron_mod

        lock_dir = str(tmp_path / "ws-ckpt-cron-test.lockdir")
        os.mkdir(lock_dir, 0o700)
        monkeypatch.setattr(cron_mod, "_LOCK_PATH", lock_dir)
        monkeypatch.setattr(cron_mod, "_LOCK_MAX_WAIT_S", 0.05)
        monkeypatch.setattr(cron_mod, "_LOCK_POLL_INTERVAL_S", 0.01)

        mock_mgr = MagicMock()
        mock_mgr.config.workspace = "/ws"
        mock_mgr.config.cron_schedules = []
        with (
            patch("hermes.tools.get_manager", return_value=mock_mgr),
            patch("hermes.tools._persist_plugin_yaml", return_value=""),
            patch("hermes.cron._read_crontab") as mock_read,
        ):
            result = json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "cronSchedules", "value": 'add "0 * * * *"'}
                )
            )
            mock_read.assert_not_called()

        assert result["success"] is True
        output = result["output"]
        assert "WARNING: Failed to sync crontab due to cron lock failure" in output
        assert lock_dir in output
        assert "Timed out acquiring cron lock directory" in output
        assert "Confirm no live holder process is running" in output
        assert f"`rmdir {lock_dir}`" in output
        assert "after 3 attempts" not in output
        assert "manual retry" not in output
        assert os.path.isdir(lock_dir)

    def test_cronSchedules_lock_os_error_surfaces_detail_in_tool_output(
        self, tmp_path, monkeypatch
    ):
        import hermes.cron as cron_mod

        lock_dir = str(tmp_path / "ws-ckpt-cron-test.lockdir")
        monkeypatch.setattr(cron_mod, "_LOCK_PATH", lock_dir)

        mock_mgr = MagicMock()
        mock_mgr.config.workspace = "/ws"
        mock_mgr.config.cron_schedules = []
        with (
            patch("hermes.tools.get_manager", return_value=mock_mgr),
            patch("hermes.tools._persist_plugin_yaml", return_value=""),
            patch(
                "hermes.cron.os.mkdir",
                side_effect=OSError(errno.EROFS, "Read-only file system"),
            ),
            patch("hermes.cron._read_crontab") as mock_read,
        ):
            result = json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "cronSchedules", "value": 'add "0 * * * *"'}
                )
            )
            mock_read.assert_not_called()

        assert result["success"] is True
        output = result["output"]
        assert "WARNING: Failed to sync crontab due to cron lock failure" in output
        assert lock_dir in output
        assert "EROFS" in output
        assert f"`rmdir {lock_dir}`" in output
        assert "after 3 attempts" not in output

    def test_cronSchedules_crontab_command_failure_remains_distinct_from_lock_failure(
        self, tmp_path, monkeypatch
    ):
        import hermes.cron as cron_mod

        lock_dir = str(tmp_path / "ws-ckpt-cron-test.lockdir")
        monkeypatch.setattr(cron_mod, "_LOCK_PATH", lock_dir)

        mock_mgr = MagicMock()
        mock_mgr.config.workspace = "/ws"
        mock_mgr.config.cron_schedules = []
        with (
            patch("hermes.tools.get_manager", return_value=mock_mgr),
            patch("hermes.tools._persist_plugin_yaml", return_value=""),
            patch("hermes.cron.shutil.which", return_value="/usr/bin/ws-ckpt"),
            patch("hermes.cron._read_crontab", return_value=None),
        ):
            result = json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "cronSchedules", "value": 'add "0 * * * *"'}
                )
            )

        assert result["success"] is True
        output = result["output"]
        assert "WARNING: Failed to sync crontab after 3 attempts" in output
        assert lock_dir not in output
        assert "rmdir" not in output

    def test_workspace_update_surfaces_migrate_lock_timeout_in_tool_output(
        self, tmp_path, monkeypatch
    ):
        import hermes.cron as cron_mod

        lock_dir = str(tmp_path / "ws-ckpt-cron-test.lockdir")
        os.mkdir(lock_dir, 0o700)
        monkeypatch.setattr(cron_mod, "_LOCK_PATH", lock_dir)
        monkeypatch.setattr(cron_mod, "_LOCK_MAX_WAIT_S", 0.05)
        monkeypatch.setattr(cron_mod, "_LOCK_POLL_INTERVAL_S", 0.01)

        mock_mgr = MagicMock()
        mock_mgr.config.workspace = "/old"
        mock_mgr.config.cron_schedules = ["0 * * * *"]
        mock_mgr.status_workspace.return_value = CommandOutput(0, "ok", "")
        with (
            patch("hermes.tools.get_manager", return_value=mock_mgr),
            patch("hermes.tools._persist_plugin_yaml", return_value=""),
            patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None),
            patch("hermes.cron._read_crontab") as mock_read,
        ):
            result = json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "workspace", "value": "/new"}
                )
            )
            mock_read.assert_not_called()

        assert result["success"] is True
        output = result["output"]
        assert lock_dir in output
        assert f"`rmdir {lock_dir}`" in output
        assert "crontab -e" not in output
        assert "manual retry" not in output

    @patch("hermes.tools._persist_plugin_yaml", return_value="save error")
    @patch("hermes.tools.get_manager")
    def test_cronSchedules_persist_failure(self, mock_mgr, _persist):
        mock_mgr.return_value.config.workspace = "/ws"
        mock_mgr.return_value.config.cron_schedules = []
        result = json.loads(handle_ws_ckpt_config({"action": "update", "key": "cronSchedules", "value": 'add "0 * * * *"'}))
        assert result["success"] is False
        assert "persist" in result["error"].lower()

    # --- view with cron_schedules ---
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, '{"schema":"ws-ckpt-policy/v1","effective":{"is_disabled":true}}'))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    @patch("hermes.tools.load_config")
    def test_view_with_cron_schedules(self, mock_cfg, _ws, _cmd):
        from hermes.config import HermesPluginConfig
        mock_cfg.return_value = HermesPluginConfig(workspace="/ws", auto_checkpoint=True, cron_schedules=["0 * * * *"])
        result = json.loads(handle_ws_ckpt_config({}))
        assert result["success"] is True
        assert "0 * * * *" in result["output"]

    # --- "set" alias for "update" ---
    def test_set_alias(self):
        result = json.loads(handle_ws_ckpt_config({"action": "set", "key": "workspace"}))
        assert result["success"] is False
        assert "requires" in result["error"]


# ---------------------------------------------------------------------------
# _persist_plugin_yaml
# ---------------------------------------------------------------------------


class TestPersistPluginYaml:
    @patch("hermes.tools._persist_plugin_yaml.__module__", "hermes.tools")
    def test_hermes_cli_not_available(self):
        with patch.dict("sys.modules", {"hermes_cli": None, "hermes_cli.config": None}):
            err = _persist_plugin_yaml(autoCheckpoint=True)
        assert "hermes_cli" in err.lower() or "not available" in err.lower()

    def test_import_failure(self):
        import sys
        saved = sys.modules.get("hermes_cli.config")
        try:
            sys.modules["hermes_cli.config"] = None
            err = _persist_plugin_yaml(autoCheckpoint=True)
            assert err != ""
        finally:
            if saved is not None:
                sys.modules["hermes_cli.config"] = saved
            else:
                sys.modules.pop("hermes_cli.config", None)

    @patch("hermes.tools._persist_plugin_yaml.__module__", "hermes.tools")
    def test_is_managed_returns_error(self):
        mock_cfg_mod = MagicMock()
        mock_cfg_mod.is_managed.return_value = True
        with patch.dict("sys.modules", {"hermes_cli": MagicMock(), "hermes_cli.config": mock_cfg_mod}):
            err = _persist_plugin_yaml(autoCheckpoint=True)
        assert "managed" in err.lower()

    @patch("hermes.tools._persist_plugin_yaml.__module__", "hermes.tools")
    def test_success(self):
        mock_cfg_mod = MagicMock()
        mock_cfg_mod.is_managed.return_value = False
        mock_cfg_mod.load_config.return_value = {"plugins": {"ws-ckpt": {}}}
        with patch.dict("sys.modules", {"hermes_cli": MagicMock(), "hermes_cli.config": mock_cfg_mod}):
            err = _persist_plugin_yaml(autoCheckpoint=True)
        assert err == ""
        mock_cfg_mod.save_config.assert_called_once()

    @patch("hermes.tools._persist_plugin_yaml.__module__", "hermes.tools")
    def test_plugins_not_dict(self):
        mock_cfg_mod = MagicMock()
        mock_cfg_mod.is_managed.return_value = False
        mock_cfg_mod.load_config.return_value = {"plugins": "bad"}
        with patch.dict("sys.modules", {"hermes_cli": MagicMock(), "hermes_cli.config": mock_cfg_mod}):
            err = _persist_plugin_yaml(workspace="/ws")
        assert "not a mapping" in err

    @patch("hermes.tools._persist_plugin_yaml.__module__", "hermes.tools")
    def test_ws_ckpt_not_dict(self):
        mock_cfg_mod = MagicMock()
        mock_cfg_mod.is_managed.return_value = False
        mock_cfg_mod.load_config.return_value = {"plugins": {"ws-ckpt": "bad"}}
        with patch.dict("sys.modules", {"hermes_cli": MagicMock(), "hermes_cli.config": mock_cfg_mod}):
            err = _persist_plugin_yaml(workspace="/ws")
        assert "not a mapping" in err

    @patch("hermes.tools._persist_plugin_yaml.__module__", "hermes.tools")
    def test_save_failure(self):
        mock_cfg_mod = MagicMock()
        mock_cfg_mod.is_managed.return_value = False
        mock_cfg_mod.load_config.return_value = {"plugins": {"ws-ckpt": {}}}
        mock_cfg_mod.save_config.side_effect = IOError("disk full")
        with patch.dict("sys.modules", {"hermes_cli": MagicMock(), "hermes_cli.config": mock_cfg_mod}):
            err = _persist_plugin_yaml(autoCheckpoint=True)
        assert "disk full" in err


# ---------------------------------------------------------------------------
# Handler failure paths
# ---------------------------------------------------------------------------


class TestHandlerFailurePaths:
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(False, "error msg"))
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_checkpoint_cmd_failure(self, _ws, _cwd, _cmd):
        result = json.loads(handle_ws_ckpt_checkpoint({"id": "snap1"}))
        assert result["success"] is False

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(False, "error"))
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_rollback_cmd_failure(self, _ws, _cwd, _cmd):
        result = json.loads(handle_ws_ckpt_rollback({"target": "snap1"}))
        assert result["success"] is False

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(False, "error"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_list_cmd_failure(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_list({}))
        assert result["success"] is False

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(False, "error"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_diff_cmd_failure(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_diff({"from": "a", "to": "b"}))
        assert result["success"] is False

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(False, "error"))
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_delete_cmd_failure(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_delete({"snapshot": "snap1"}))
        assert result["success"] is False

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(False, "error"))
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_status_cmd_failure(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_status({}))
        assert result["success"] is False

    # cwd rejection paths
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value='{"success":false,"error":"cwd inside"}')
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_checkpoint_cwd_rejection(self, _ws, _cwd):
        result = json.loads(handle_ws_ckpt_checkpoint({"id": "snap1"}))
        assert result["success"] is False

    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value='{"success":false,"error":"cwd inside"}')
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_rollback_cwd_rejection(self, _ws, _cwd):
        result = json.loads(handle_ws_ckpt_rollback({"target": "snap1"}))
        assert result["success"] is False

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "created"))
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    def test_manual_checkpoint_preserves_option_like_message(self, _cwd, cmd):
        handle_ws_ckpt_checkpoint({"id": "s1", "workspace": "/ws", "message": "--help"})
        assert cmd.call_args[0][0][-1] == "--message=--help"

    # explicit workspace in checkpoint
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "created"))
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    def test_checkpoint_explicit_workspace(self, _cwd, _cmd):
        result = json.loads(handle_ws_ckpt_checkpoint({"id": "s1", "workspace": "/explicit"}))
        assert result["success"] is True

    # explicit workspace in delete
    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "deleted"))
    def test_delete_explicit_workspace(self, _cmd):
        result = json.loads(handle_ws_ckpt_delete({"snapshot": "s1", "workspace": "/explicit"}))
        assert result["success"] is True


class TestHandlerErrorMapping:
    @patch(
        "hermes.tools._run_ws_ckpt_cmd",
        return_value=(False, "Error [SnapshotNotFound]: snapshot not found: timeout-fix"),
    )
    @patch("hermes.tools._reject_if_cwd_inside_workspace", return_value=None)
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_checkpoint_failure_uses_mapped_error(self, _ws, _cwd, _cmd):
        result = json.loads(handle_ws_ckpt_checkpoint({"id": "snap1"}))
        assert result["success"] is False
        assert result["error"] == "Snapshot 'timeout-fix' not found."
        assert "timed out" not in result["error"].lower()

    @patch(
        "hermes.tools._run_ws_ckpt_cmd",
        return_value=(False, "Error [SnapshotNotFound]: snapshot not found: timeout-fix"),
    )
    @patch("hermes.tools._resolve_workspace", return_value=("/ws", None))
    def test_delete_failure_uses_mapped_error(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_delete({"snapshot": "snap1"}))
        assert result["success"] is False
        assert result["error"] == "Snapshot 'timeout-fix' not found."

    @patch(
        "hermes.tools._run_ws_ckpt_cmd",
        return_value=(False, "Error [SnapshotNotFound]: snapshot not found: timeout-fix"),
    )
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_list_failure_uses_mapped_error(self, _ws, _cmd):
        for args in ({}, {"limit": 2}):
            result = json.loads(handle_ws_ckpt_list(args))
            assert result["success"] is False
            assert result["error"] == "Snapshot 'timeout-fix' not found."

    @patch(
        "hermes.tools._run_ws_ckpt_cmd",
        return_value=(False, "Error [WorkspaceNotFound]: workspace not found: /tmp/snapshot-timeout"),
    )
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_status_failure_uses_mapped_error(self, _ws, _cmd):
        result = json.loads(handle_ws_ckpt_status({}))
        assert result["success"] is False
        assert result["error"] == "Workspace not found."
        assert "Snapshot" not in result["error"]

    @patch(
        "hermes.tools._run_ws_ckpt_cmd",
        return_value=(False, "Error [WorkspaceNotFound]: workspace not found: /tmp/snapshot-timeout"),
    )
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    @patch("hermes.tools.load_config")
    def test_config_view_failure_uses_mapped_error(self, mock_cfg, _ws, _cmd):
        from hermes.config import HermesPluginConfig

        mock_cfg.return_value = HermesPluginConfig(workspace="/ws", auto_checkpoint=False)
        result = json.loads(handle_ws_ckpt_config({"action": "view"}))
        assert result["success"] is True
        assert "failed to query daemon: Workspace not found." in result["output"]
        assert "Snapshot" not in result["output"]

    @patch(
        "hermes.tools._run_ws_ckpt_cmd",
        return_value=(False, "Error [WorkspaceNotFound]: workspace not found: /tmp/snapshot-timeout"),
    )
    @patch("hermes.tools._require_workspace", return_value=("/ws", None))
    def test_config_update_failure_uses_mapped_error(self, _ws, _cmd):
        for args in (
            {"action": "update", "key": "maxSnapshotsNum", "value": "10"},
            {"action": "update", "key": "maxSnapshotsDuration", "value": "7d"},
            {"action": "update", "key": "maxSnapshotsNum", "value": "unset"},
        ):
            result = json.loads(handle_ws_ckpt_config(args))
            assert result["success"] is False
            assert "Workspace not found." in result["error"]
            assert "Snapshot" not in result["error"]


# ---------------------------------------------------------------------------
# TOOLS tuple
# ---------------------------------------------------------------------------


class TestToolsTuple:
    def test_length(self):
        assert len(TOOLS) == 7

    def test_all_have_four_fields(self):
        for t in TOOLS:
            assert len(t) == 4
            name, schema, handler, emoji = t
            assert isinstance(name, str)
            assert isinstance(schema, dict)
            assert callable(handler)
            assert isinstance(emoji, str)


class TestWorkspaceLineBreakGuard:
    """The workspace path is interpolated into crontab lines; a value
    carrying a line break would install everything after it as an
    independent cron entry — scheduled code execution as the user."""

    @pytest.mark.parametrize("line_break", ["\n", "\r"])
    @patch("hermes.cron.CrontabManager.migrate", return_value=[])
    @patch("hermes.tools._persist_plugin_yaml", return_value=None)
    @patch("hermes.tools.get_manager")
    @patch("hermes.tools._require_workspace", return_value=("/old", None))
    def test_workspace_update_rejects_line_breaks(
        self, _ws, mock_mgr, _persist, _migrate, line_break
    ):
        mgr = MagicMock()
        mgr.config.workspace = "/old"
        mgr.config.cron_schedules = []
        mock_mgr.return_value = mgr
        result = json.loads(
            handle_ws_ckpt_config(
                {
                    "action": "update",
                    "key": "workspace",
                    "value": f"/tmp/legit{line_break}* * * * * touch /tmp/pwned",
                }
            )
        )
        assert result["success"] is False
        assert "single-line" in result["error"]
        mgr.set_workspace.assert_not_called()
        _migrate.assert_not_called()


def test_rollback_schema_describes_num_ancestors_like_the_cli():
    # `ws-ckpt rollback -n 1` selects HEAD itself (see SnapshotIndex::ancestor),
    # and the handler passes num_ancestors through unchanged. With
    # autoCheckpoint on, HEAD is the snapshot taken when the previous turn
    # finished, so `1` does not undo that turn. The schema the LLM reads must
    # not promise "1 = undo last turn".
    from hermes.tools import WS_CKPT_ROLLBACK_SCHEMA

    description = WS_CKPT_ROLLBACK_SCHEMA["parameters"]["properties"][
        "num_ancestors"
    ]["description"]
    assert "undo last turn" not in description
    assert "1 = the latest checkpoint (HEAD)" in description
    assert "N+1" in description
    # A manual checkpoint inside a turn adds a link to the chain, so N+1 only
    # holds with one end-of-turn checkpoint per turn; keep that qualification.
    assert "including manual ones" in description
    assert "only when" in description
    assert "verified target" in description


class TestBareWorkspaceIdCwdGuard:
    """Bare workspace IDs must resolve through the daemon before checking cwd."""

    @staticmethod
    def _setup_daemon_env(tmp_path, monkeypatch, *, status_fail=False, status_payload=None):
        import subprocess
        from hermes import checkpoint_manager
        from hermes.checkpoint_manager import CheckpointManager
        from hermes.config import HermesPluginConfig

        ws_dir = tmp_path / "registered-ws"
        sub_dir = ws_dir / "nested"
        outside_dir = tmp_path / "outside"
        sub_dir.mkdir(parents=True)
        outside_dir.mkdir()

        mgr = CheckpointManager(HermesPluginConfig(workspace="ws-default", auto_checkpoint=False))
        monkeypatch.setattr(checkpoint_manager, "_manager", mgr)

        calls = []

        def fake_run(argv, **_kwargs):
            calls.append(list(argv))
            if len(argv) >= 2 and argv[1] == "status" and "json" in argv:
                if status_fail:
                    return subprocess.CompletedProcess(argv, 1, "", "workspace not found")
                payload = status_payload
                if payload is None:
                    payload = json.dumps(
                        {"workspaces": [{"ws_id": "ws-default", "path": str(ws_dir)}]}
                    )
                return subprocess.CompletedProcess(argv, 0, payload, "")
            return subprocess.CompletedProcess(argv, 0, "ok", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        return mgr, ws_dir, sub_dir, outside_dir, calls

    @pytest.mark.parametrize("explicit", [False, True])
    @pytest.mark.parametrize("in_subdir", [False, True])
    def test_checkpoint_refuses_bare_id_when_cwd_inside_registered_workspace(
        self, tmp_path, monkeypatch, explicit, in_subdir
    ):
        mgr, ws_dir, sub_dir, outside_dir, calls = self._setup_daemon_env(tmp_path, monkeypatch)
        if explicit:
            mgr.set_workspace(str(outside_dir))
        cwd_target = sub_dir if in_subdir else ws_dir
        # Even if a local sibling directory shares the bare selector name,
        # daemon resolution must still govern the cwd guard.
        (cwd_target / "ws-default").mkdir()
        monkeypatch.chdir(cwd_target)

        args = {"id": "snap1"}
        if explicit:
            args["workspace"] = "ws-default"
        result = json.loads(handle_ws_ckpt_checkpoint(args))

        assert result["success"] is False
        assert result["retryable"] is False
        assert "Refused" in result["error"]
        assert str(ws_dir.resolve()) in result["error"]
        assert not any(argv[1] == "checkpoint" for argv in calls)

    @pytest.mark.parametrize("explicit", [False, True])
    def test_checkpoint_allows_bare_id_when_cwd_outside_and_preserves_selector(
        self, tmp_path, monkeypatch, explicit
    ):
        mgr, _ws_dir, _sub_dir, outside_dir, calls = self._setup_daemon_env(tmp_path, monkeypatch)
        if explicit:
            mgr.set_workspace("/unrelated")
        monkeypatch.chdir(outside_dir)

        args = {"id": "snap1"}
        if explicit:
            args["workspace"] = "ws-default"
        result = json.loads(handle_ws_ckpt_checkpoint(args))

        assert result["success"] is True
        ckpt_calls = [argv for argv in calls if argv[1] == "checkpoint"]
        assert len(ckpt_calls) == 1
        assert ckpt_calls[0][2:4] == ["-w", "ws-default"]

    @pytest.mark.parametrize(
        ("status_fail", "payload"),
        [
            (True, None),
            (False, "not json"),
            (False, '{"workspaces":[]}'),
            (False, '{"workspaces":[{"path":"/a"},{"path":"/b"}]}'),
            (False, '{"workspaces":[{"path":"relative"}]}'),
        ],
    )
    def test_checkpoint_fails_closed_when_bare_id_cannot_resolve(
        self, tmp_path, monkeypatch, status_fail, payload
    ):
        _mgr, _ws_dir, _sub_dir, outside_dir, calls = self._setup_daemon_env(
            tmp_path, monkeypatch, status_fail=status_fail, status_payload=payload
        )
        monkeypatch.chdir(outside_dir)

        result = json.loads(handle_ws_ckpt_checkpoint({"id": "snap1"}))

        assert result["success"] is False
        assert "Cannot resolve workspace" in result["error"]
        assert not any(argv[1] == "checkpoint" for argv in calls)

    def test_config_auto_checkpoint_refuses_bare_id_when_cwd_inside(
        self, tmp_path, monkeypatch
    ):
        mgr, _ws_dir, sub_dir, _outside_dir, _calls = self._setup_daemon_env(tmp_path, monkeypatch)
        monkeypatch.chdir(sub_dir)

        with patch("hermes.tools._persist_plugin_yaml", return_value="") as mock_persist:
            result = json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "autoCheckpoint", "value": "true"}
                )
            )

        assert result["success"] is False
        assert result["retryable"] is False
        assert "Refused" in result["error"]
        assert mgr.config.auto_checkpoint is False
        mock_persist.assert_not_called()

    def test_config_auto_checkpoint_fails_closed_when_bare_id_unresolvable(
        self, tmp_path, monkeypatch
    ):
        mgr, _ws_dir, _sub_dir, outside_dir, _calls = self._setup_daemon_env(
            tmp_path, monkeypatch, status_fail=True
        )
        monkeypatch.chdir(outside_dir)

        with patch("hermes.tools._persist_plugin_yaml", return_value="") as mock_persist:
            result = json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "autoCheckpoint", "value": "true"}
                )
            )

        assert result["success"] is False
        assert "Cannot resolve workspace" in result["error"]
        assert mgr.config.auto_checkpoint is False
        mock_persist.assert_not_called()

    def test_config_auto_checkpoint_allows_bare_id_when_cwd_outside(
        self, tmp_path, monkeypatch
    ):
        mgr, _ws_dir, _sub_dir, outside_dir, _calls = self._setup_daemon_env(tmp_path, monkeypatch)
        monkeypatch.chdir(outside_dir)

        with patch("hermes.tools._persist_plugin_yaml", return_value="") as mock_persist:
            result = json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "autoCheckpoint", "value": "true"}
                )
            )

        assert result["success"] is True
        assert mgr.config.auto_checkpoint is True
        mock_persist.assert_called_once_with(autoCheckpoint=True)

    def test_config_workspace_refuses_bare_id_when_cwd_inside(
        self, tmp_path, monkeypatch
    ):
        mgr, _ws_dir, sub_dir, outside_dir, _calls = self._setup_daemon_env(tmp_path, monkeypatch)
        mgr.set_workspace(str(outside_dir))
        monkeypatch.chdir(sub_dir)

        with (
            patch("hermes.tools._persist_plugin_yaml", return_value="") as mock_persist,
            patch("hermes.cron.CrontabManager.migrate", return_value=[]) as mock_migrate,
        ):
            result = json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "workspace", "value": "ws-default"}
                )
            )

        assert result["success"] is False
        assert result["retryable"] is False
        assert "Refused" in result["error"]
        assert mgr.config.workspace == str(outside_dir)
        mock_persist.assert_not_called()
        mock_migrate.assert_not_called()

    @pytest.mark.parametrize(
        ("workspace", "status_fail"),
        [
            ("relative/sub", False),
            ("./sub", False),
            ("../sub", False),
            ("project", False),  # Status resolved a path with a different ID.
            ("ws-000000", True),
        ],
    )
    def test_config_workspace_rejects_invalid_selector_before_side_effects(
        self, tmp_path, monkeypatch, workspace, status_fail
    ):
        mgr, _ws_dir, _sub_dir, outside_dir, calls = self._setup_daemon_env(
            tmp_path, monkeypatch, status_fail=status_fail
        )
        mgr.set_workspace(str(outside_dir))
        mgr.config.cron_schedules = ["0 * * * *"]
        monkeypatch.chdir(outside_dir)

        with (
            patch("hermes.tools._persist_plugin_yaml", return_value="") as mock_persist,
            patch("hermes.cron.CrontabManager.migrate", return_value=[]) as mock_migrate,
        ):
            result = json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "workspace", "value": workspace}
                )
            )

        assert result["success"] is False
        assert "absolute path or a registered workspace ID" in result["error"]
        assert mgr.config.workspace == str(outside_dir)
        assert mgr.config.cron_schedules == ["0 * * * *"]
        mock_persist.assert_not_called()
        mock_migrate.assert_not_called()
        if "/" in workspace:
            assert calls == []

    def test_config_workspace_allows_bare_id_when_cwd_outside_and_preserves_selector(
        self, tmp_path, monkeypatch
    ):
        mgr, _ws_dir, _sub_dir, outside_dir, calls = self._setup_daemon_env(tmp_path, monkeypatch)
        mgr.set_workspace(str(outside_dir))
        monkeypatch.chdir(outside_dir)

        with (
            patch("hermes.tools._persist_plugin_yaml", return_value="") as mock_persist,
            patch("hermes.cron.CrontabManager.migrate", return_value=[]) as mock_migrate,
        ):
            result = json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "workspace", "value": "ws-default"}
                )
            )

        assert result["success"] is True
        assert result["output"] == "Config updated: workspace = ws-default"
        assert mgr.config.workspace == "ws-default"
        mock_persist.assert_called_once_with(workspace="ws-default", cronSchedules=[])
        mock_migrate.assert_called_once_with(str(outside_dir), "ws-default", [])
        assert [argv for argv in calls if argv[1] == "init"] == []
        assert [argv for argv in calls if argv[1] == "status"] == [
            ["ws-ckpt", "status", "--workspace", "ws-default", "--format", "json"],
            ["ws-ckpt", "status", "--workspace", "ws-default"],
        ]

    def test_config_workspace_bare_id_status_not_found_does_not_fall_back_to_init(
        self, tmp_path, monkeypatch
    ):
        import subprocess

        mgr, _ws_dir, _sub_dir, outside_dir, calls = self._setup_daemon_env(tmp_path, monkeypatch)
        mgr.set_workspace(str(outside_dir))
        monkeypatch.chdir(outside_dir)

        orig_run = subprocess.run

        def race_unregister_run(argv, **kwargs):
            if len(argv) >= 2 and argv[1] == "status" and "json" not in argv:
                calls.append(list(argv))
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    "",
                    "\x1b[31mError [WorkspaceNotFound]: workspace not found: ws-default\x1b[0m",
                )
            return orig_run(argv, **kwargs)

        monkeypatch.setattr(subprocess, "run", race_unregister_run)

        with (
            patch("hermes.tools._persist_plugin_yaml", return_value=""),
            patch("hermes.cron.CrontabManager.migrate", return_value=[]),
        ):
            result = json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "workspace", "value": "ws-default"}
                )
            )

        assert result["success"] is True
        assert "WARNING: Failed to verify workspace ws-default:" in result["output"]
        assert "WorkspaceNotFound" in result["output"]
        assert "ws-ckpt init" not in result["output"]
        assert [argv for argv in calls if argv[1] == "init"] == []

    def test_path_selectors_add_no_status_lookup(self, tmp_path, monkeypatch):
        mgr, ws_dir, _sub_dir, outside_dir, calls = self._setup_daemon_env(tmp_path, monkeypatch)
        mgr.set_workspace(str(ws_dir))
        monkeypatch.chdir(outside_dir)

        with (
            patch("hermes.tools._persist_plugin_yaml", return_value=""),
            patch("hermes.cron.CrontabManager.migrate", return_value=[]),
        ):
            assert json.loads(handle_ws_ckpt_checkpoint({"id": "s1"}))["success"] is True
            assert json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "autoCheckpoint", "value": "true"}
                )
            )["success"] is True
            assert not any(argv[1] == "status" for argv in calls)
            assert json.loads(
                handle_ws_ckpt_config(
                    {"action": "update", "key": "workspace", "value": str(ws_dir)}
                )
            )["success"] is True

        assert not any(argv[1] == "status" and "json" in argv for argv in calls)
        assert [argv for argv in calls if argv[1] == "status"] == [
            ["ws-ckpt", "status", "--workspace", str(ws_dir)]
        ]
        assert [argv for argv in calls if argv[1] == "init"] == []


class TestLeadingDashCliOptions:
    """Verify option values starting with '-' attach via '=' so clap parses them as values."""

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "ok"))
    @patch("hermes.tools._resolve_and_check_workspace_cwd", return_value=("/resolved/-ws", None))
    @patch("hermes.tools._resolve_workspace", return_value=("-ws", None))
    def test_checkpoint_rollback_delete_attach_leading_dash_values(self, _ws, _cwd, mock_cmd):
        assert json.loads(
            handle_ws_ckpt_checkpoint({"id": "-snap1", "message": "-note"})
        )["success"] is True
        mock_cmd.assert_called_with(
            ["ws-ckpt", "checkpoint", "-w=-ws", "-s=-snap1", "--message=-note"]
        )

        assert json.loads(
            handle_ws_ckpt_rollback({"target": "-snap1"})
        )["success"] is True
        mock_cmd.assert_called_with(
            ["ws-ckpt", "rollback", "-w=-ws", "-s=-snap1"]
        )

        assert json.loads(
            handle_ws_ckpt_delete({"snapshot": "-snap1"})
        )["success"] is True
        mock_cmd.assert_called_with(
            ["ws-ckpt", "delete", "-s=-snap1", "-w=-ws", "--force"]
        )

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, '{"snapshots": [], "next_cursor": null}'))
    @patch("hermes.tools._require_workspace", return_value=("-ws", None))
    def test_list_attaches_leading_dash_workspace_and_cursor(self, _ws, mock_cmd):
        result = json.loads(handle_ws_ckpt_list({"cursor": "-cur1", "limit": 5}))
        assert result["success"] is True
        mock_cmd.assert_called_once_with(
            ["ws-ckpt", "list", "-w=-ws", "--format", "json", "--limit", "5", "--cursor=-cur1"]
        )

    @patch("hermes.tools._run_ws_ckpt_cmd", return_value=(True, "diff out"))
    @patch("hermes.tools._require_workspace", return_value=("-ws", None))
    def test_diff_and_status_attach_leading_dash_values(self, _ws, mock_cmd):
        assert json.loads(
            handle_ws_ckpt_diff({"from": "-a", "to": "-b"})
        )["success"] is True
        mock_cmd.assert_called_with(
            ["ws-ckpt", "diff", "-w=-ws", "--from=-a", "--to=-b"]
        )

        assert json.loads(handle_ws_ckpt_status({}))["success"] is True
        mock_cmd.assert_called_with(
            ["ws-ckpt", "status", "-w=-ws", "--format", "table"]
        )

    @patch("hermes.tools._run_ws_ckpt_cmd")
    @patch("hermes.tools._require_workspace", return_value=("-ws", None))
    def test_config_attaches_leading_dash_workspace_and_keep_value(self, _ws, mock_cmd):
        mock_cmd.return_value = (
            True,
            json.dumps({"schema": "ws-ckpt-policy/v1", "effective": {"is_disabled": True}}),
        )
        assert json.loads(handle_ws_ckpt_config({"action": "view"}))["success"] is True
        mock_cmd.assert_called_with(
            ["ws-ckpt", "config", "-w=-ws", "--format", "json"]
        )

        mock_cmd.return_value = (True, "ok")
        assert json.loads(
            handle_ws_ckpt_config({"action": "update", "key": "maxSnapshotsDuration", "value": "unset"})
        )["success"] is True
        mock_cmd.assert_called_with(["ws-ckpt", "config", "-w=-ws", "--reset"])

        assert json.loads(
            handle_ws_ckpt_config({"action": "update", "key": "maxSnapshotsDuration", "value": "-7d"})
        )["success"] is True
        mock_cmd.assert_called_with(
            ["ws-ckpt", "config", "-w=-ws", "--format", "json", "--enable-auto-cleanup", "--auto-cleanup-keep=-7d"]
        )
