"""Tests for hermes cron module."""

import pytest
from unittest.mock import MagicMock, patch, call

from hermes.cron import (
    validate_cron_expr,
    parse_schedules_update,
    _build_cron_line,
    _match_workspace,
    _read_crontab,
    _write_crontab,
    CrontabManager,
)


@pytest.fixture(autouse=True)
def installed_ws_ckpt_binary():
    with patch("hermes.cron.shutil.which", return_value="/usr/bin/ws-ckpt"):
        yield


class TestValidateCronExpr:
    def test_valid(self):
        assert validate_cron_expr("0 * * * *") is True

    def test_with_whitespace(self):
        assert validate_cron_expr("  0 * * * *  ") is True

    def test_too_few_fields(self):
        assert validate_cron_expr("0 * * *") is False

    def test_too_many_fields(self):
        assert validate_cron_expr("0 * * * * *") is False

    def test_empty(self):
        assert validate_cron_expr("") is False

    def test_complex(self):
        assert validate_cron_expr("*/5 0-12 1,15 * 1-5") is True

    @pytest.mark.parametrize(
        "expr",
        [
            "0 * * * *\n",
            "0\n*\n*\n*\n*",
            "0\r*\r*\r*\r*",
            "0 * * * *%id",
        ],
    )
    def test_rejects_line_breaks_and_percent(self, expr):
        assert validate_cron_expr(expr) is False


class TestParseSchedulesUpdate:
    def test_add_valid(self):
        result, err = parse_schedules_update('add "0 * * * *"', [])
        assert err is None
        assert result == ["0 * * * *"]

    def test_add_empty(self):
        _, err = parse_schedules_update("add", [])
        assert err is not None

    def test_add_invalid(self):
        _, err = parse_schedules_update("add bad", [])
        assert err is not None
        assert "Invalid cron" in err

    def test_add_duplicate(self):
        result, _ = parse_schedules_update('add "0 * * * *"', ["0 * * * *"])
        assert result == ["0 * * * *"]

    def test_remove_existing(self):
        result, _ = parse_schedules_update("remove 0 * * * *", ["0 * * * *", "5 4 * * *"])
        assert result == ["5 4 * * *"]

    def test_remove_missing(self):
        _, err = parse_schedules_update("remove 0 * * * *", [])
        assert err is not None
        assert "not found" in err

    def test_remove_empty(self):
        _, err = parse_schedules_update("remove", [])
        assert err is not None

    def test_set_valid(self):
        result, _ = parse_schedules_update('set ["0 * * * *", "5 4 * * *"]', [])
        assert result == ["0 * * * *", "5 4 * * *"]

    def test_set_non_array(self):
        _, err = parse_schedules_update('set "0 * * * *"', [])
        assert err is not None
        assert "JSON array" in err

    def test_set_invalid_cron(self):
        _, err = parse_schedules_update('set ["bad"]', [])
        assert err is not None
        assert "Invalid cron" in err

    def test_set_invalid_json(self):
        _, err = parse_schedules_update("set not-json", [])
        assert err is not None

    def test_unknown_action(self):
        _, err = parse_schedules_update("delete 0 * * * *", [])
        assert err is not None
        assert "Unknown" in err

    def test_single_quote_stripping(self):
        result, _ = parse_schedules_update("add '0 * * * *'", [])
        assert result == ["0 * * * *"]

    def test_set_rejects_non_string_entries(self):
        cases = [
            ('set [[1, 2, 3, 4, 5]]', "cronSchedules[0] must be a string; got list"),
            ('set [{"a": 1, "b": 2, "c": 3, "d": 4, "e": 5}]', "cronSchedules[0] must be a string; got dict"),
            ('set [12345]', "cronSchedules[0] must be a string; got int"),
            ('set [true]', "cronSchedules[0] must be a string; got bool"),
            ('set ["0 * * * *", null]', "cronSchedules[1] must be a string; got null"),
        ]
        for payload, expected in cases:
            result, err = parse_schedules_update(payload, [])
            assert result is None
            assert err == expected

        bad_expr, bad_err = parse_schedules_update('set ["bad"]', [])
        assert bad_expr is None
        assert bad_err == 'Invalid cron expression in array: "bad"'

    def test_trims_padded_cron_expressions_across_actions(self):
        added, err = parse_schedules_update('add "  0 * * * *  "', [])
        assert err is None
        assert added == ["0 * * * *"]

        deduped, err = parse_schedules_update('add "0 * * * *"', added)
        assert err is None
        assert deduped == ["0 * * * *"]

        removed, err = parse_schedules_update('remove "  0 * * * *  "', deduped)
        assert err is None
        assert removed == []

        legacy = ["  0 * * * *  ", "\t5 4 * * *\t"]
        for expr in ("  0 * * * *  ", "0 * * * *", "\t0 * * * *\t"):
            legacy_added, err = parse_schedules_update(f'add "{expr}"', legacy)
            assert err is None
            assert legacy_added == legacy

            legacy_removed, err = parse_schedules_update(f'remove "{expr}"', legacy)
            assert err is None
            assert legacy_removed == ["\t5 4 * * *\t"]
        assert legacy == ["  0 * * * *  ", "\t5 4 * * *\t"]

        plain, padded = "0 * * * *", "  0 * * * *  "
        assert parse_schedules_update(f'remove "{padded}"', [plain, padded]) == ([plain], None)
        assert parse_schedules_update(f'remove "{plain}"', [padded, plain]) == ([padded], None)

        cleared, err = parse_schedules_update("set []", legacy)
        assert err is None
        assert cleared == []

        replaced, err = parse_schedules_update('set ["  0 * * * *  ", "\\t5 4 * * *\\t"]', [])
        assert err is None
        assert replaced == ["0 * * * *", "5 4 * * *"]

        blank_res, blank_err = parse_schedules_update('add "   "', [])
        assert blank_res is None
        assert blank_err is not None and "add requires" in blank_err


class TestBuildCronLine:
    def test_basic(self):
        line = _build_cron_line("/my/ws", "0 * * * *", "/usr/bin/ws-ckpt")
        assert line.startswith("0 * * * *")
        assert "ws-ckpt checkpoint" in line
        assert "-w '/my/ws'" in line

    def test_workspace_with_quote(self):
        line = _build_cron_line("/my/ws's", "0 * * * *", "/usr/bin/ws-ckpt")
        assert "'\\''" in line

    def test_quoted_binary_keeps_workspace_ownership_matching(self):
        binary = "/opt/owner package/bin/ws-ckpt"
        line = _build_cron_line("/my/ws", "0 * * * *", binary)
        assert "'/opt/owner package/bin/ws-ckpt' checkpoint" in line
        assert _match_workspace(line, "/my/ws") is True

    def test_escapes_percent_in_workspace_for_vixie_cron(self):
        ws = "/tmp/100%done/a'%b"
        line = _build_cron_line(ws, "0 * * * *", "/usr/bin/ws-ckpt")
        # Every % in the generated crontab line must be backslash-escaped.
        for idx, ch in enumerate(line):
            if ch == "%":
                assert idx > 0 and line[idx - 1] == "\\", f"unescaped % in {line!r}"
        assert _match_workspace(line, ws) is True
        assert _match_workspace(line, "/tmp/100") is False


class TestMatchWorkspace:
    def test_apostrophes_in_workspace_do_not_match_a_prefix(self):
        for workspace in ("/tmp/alice's-project", "/tmp/a''b -w 'nested'"):
            line = _build_cron_line(workspace, "0 * * * *", "/usr/bin/ws-ckpt")
            assert _match_workspace(line, workspace)
            assert not _match_workspace(line, workspace.split("'")[0])

    @pytest.mark.parametrize("launcher", [r"'/opt/alice'\''s bin/ws-ckpt'", "'/opt/alice'\"'\"'s bin/ws-ckpt'"])
    def test_recognizes_launchers_quoted_by_either_plugin(self, launcher):
        generated = _build_cron_line("/ws", "0 * * * *", "/usr/bin/ws-ckpt")
        assert _match_workspace(generated.replace("/usr/bin/ws-ckpt", launcher), "/ws")

    def test_custom_jobs_survive_list_sync_and_remove(self):
        legacy = (
            r'''checkpoint -w '/ws' -i "cron-$(date +\%s)" -m "scheduled snapshot" '''
            "--metadata '{\"auto\":true,\"type\":\"cron\"}' >/dev/null 2>&1"
        )
        custom = [
            "15 2 * * * /usr/bin/ws-ckpt checkpoint -w '/ws' -s nightly",
            f"# 0 * * * * ws-ckpt {legacy}",
            f"0 * * * * /usr/bin/flock /tmp/nightly ws-ckpt {legacy}",
            f"0 * * * * /opt/my-ws-ckpt {legacy}",
        ]
        installed = [*custom, f"0 * * * * ws-ckpt {legacy}"]

        def write(lines):
            installed[:] = lines
            return True

        with (
            patch.object(CrontabManager, "_with_lock", side_effect=lambda fn: fn()),
            patch("hermes.cron._read_crontab", return_value=installed),
            patch("hermes.cron._write_crontab", side_effect=write),
        ):
            assert CrontabManager.list_installed("/ws") == ["0 * * * *"]
            assert CrontabManager.sync("/ws", ["30 1 * * *"])
            assert CrontabManager.list_installed("/ws") == ["30 1 * * *"]
            assert CrontabManager.remove("/ws")
        assert installed == custom


class TestReadCrontab:
    @patch("hermes.cron.subprocess.run")
    def test_success(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="line1\nline2\n", stderr="")
        result = _read_crontab()
        assert result == ["line1", "line2"]

    @patch("hermes.cron.subprocess.run")
    def test_no_crontab(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stderr="no crontab for user")
        assert _read_crontab() == []

    @patch("hermes.cron.subprocess.run")
    def test_other_error(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stderr="permission denied")
        assert _read_crontab() is None

    @patch("hermes.cron.subprocess.run", side_effect=OSError("boom"))
    def test_exception(self, _):
        assert _read_crontab() is None


class TestWriteCrontab:
    @patch("hermes.cron.subprocess.run")
    def test_success(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0)
        assert _write_crontab(["line1", "line2"]) is True
        args = mock_run.call_args
        assert args[1]["input"].endswith("\n")

    @patch("hermes.cron.subprocess.run")
    def test_failure(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1)
        assert _write_crontab(["line1"]) is False

    @patch("hermes.cron.subprocess.run", side_effect=OSError)
    def test_exception(self, _):
        assert _write_crontab(["line1"]) is False


class TestCrontabManagerSync:
    @pytest.mark.parametrize(
        "binary", ["/usr/bin/ws-ckpt", "/usr/local/bin/ws-ckpt", "/opt/owner/bin/ws-ckpt"]
    )
    def test_records_discovered_binary_without_resolving_its_launcher(self, binary):
        with (
            patch.object(CrontabManager, "_with_lock", side_effect=lambda action: action()),
            patch("hermes.cron.shutil.which", return_value=binary) as which,
            patch("hermes.cron._read_crontab", return_value=[]),
            patch("hermes.cron._write_crontab", return_value=True) as write,
        ):
            assert CrontabManager.sync("/ws", ["0 * * * *"]) is True
            which.assert_called_once_with("ws-ckpt")
            assert f" {binary} checkpoint " in write.call_args[0][0][0]

    @pytest.mark.parametrize(
        "binary",
        [None, "/opt/bad\nname/ws-ckpt", "/opt/bad\rname/ws-ckpt", "/opt/bad%name/ws-ckpt"],
    )
    def test_missing_or_unsupported_binary_does_not_touch_existing_crontab(self, binary):
        with (
            patch.object(CrontabManager, "_with_lock", side_effect=lambda action: action()),
            patch("hermes.cron.shutil.which", return_value=binary),
            patch("hermes.cron._read_crontab") as read,
            patch("hermes.cron._write_crontab") as write,
        ):
            assert CrontabManager.sync("/ws", ["0 * * * *"]) is False
            read.assert_not_called()
            write.assert_not_called()

    def test_removal_does_not_require_an_installed_binary(self):
        old = _build_cron_line("/ws", "0 * * * *", "/old/bin/ws-ckpt")
        with (
            patch.object(CrontabManager, "_with_lock", side_effect=lambda action: action()),
            patch("hermes.cron.shutil.which", return_value=None) as which,
            patch("hermes.cron._read_crontab", return_value=[old, "# keep"]),
            patch("hermes.cron._write_crontab", return_value=True) as write,
        ):
            assert CrontabManager.remove("/ws") is True
            which.assert_not_called()
            write.assert_called_once_with(["# keep"])

    @patch("hermes.cron.os.close")
    @patch("hermes.cron.os.open", return_value=99)
    @patch("hermes.cron.fcntl.flock")
    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def test_replaces_old_entries(self, mock_read, mock_write, _flock, _open, _close):
        old_line = _build_cron_line("/ws", "0 * * * *", "/usr/bin/ws-ckpt")
        mock_read.return_value = ["# comment", old_line]
        result = CrontabManager.sync("/ws", ["5 4 * * *"])
        assert result is True
        written = mock_write.call_args[0][0]
        assert any("5 4 * * *" in l for l in written)
        assert not any("0 * * * *" in l and "ws-ckpt" in l for l in written)
        assert "# comment" in written

    @patch("hermes.cron.os.close")
    @patch("hermes.cron.os.open", return_value=99)
    @patch("hermes.cron.fcntl.flock")
    @patch("hermes.cron._read_crontab", return_value=None)
    def test_read_failure(self, _read, _flock, _open, _close):
        assert CrontabManager.sync("/ws", ["0 * * * *"]) is False


class TestCrontabManagerRemove:
    @patch("hermes.cron.os.close")
    @patch("hermes.cron.os.open", return_value=99)
    @patch("hermes.cron.fcntl.flock")
    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def test_removes_entries(self, mock_read, mock_write, _flock, _open, _close):
        old_line = _build_cron_line("/ws", "0 * * * *", "/usr/bin/ws-ckpt")
        mock_read.return_value = [old_line, "other line"]
        CrontabManager.remove("/ws")
        written = mock_write.call_args[0][0]
        assert written == ["other line"]


class TestSyncWithRetry:
    @patch.object(CrontabManager, "sync", return_value=True)
    def test_success_first_try(self, mock_sync):
        assert CrontabManager.sync_with_retry("/ws", ["0 * * * *"]) is True
        assert mock_sync.call_count == 1

    @patch.object(CrontabManager, "sync", return_value=False)
    def test_all_retries_fail(self, mock_sync):
        assert CrontabManager.sync_with_retry("/ws", ["0 * * * *"], retries=2) is False
        assert mock_sync.call_count == 2


class TestRemoveWithRetry:
    @patch.object(CrontabManager, "sync_with_retry", return_value=True)
    def test_delegates(self, mock_sync):
        assert CrontabManager.remove_with_retry("/ws") is True
        mock_sync.assert_called_once_with("/ws", [], 3)


class TestMigrate:
    @patch.object(CrontabManager, "sync_with_retry", return_value=True)
    @patch.object(CrontabManager, "remove_with_retry", return_value=True)
    def test_same_workspace(self, mock_rm, mock_sync):
        warnings = CrontabManager.migrate("/ws", "/ws", ["0 * * * *"])
        mock_rm.assert_not_called()
        assert warnings == []

    @patch.object(CrontabManager, "sync_with_retry", return_value=True)
    @patch.object(CrontabManager, "remove_with_retry", return_value=False)
    def test_remove_failure(self, _rm, _sync):
        warnings = CrontabManager.migrate("/old", "/new", ["0 * * * *"])
        assert len(warnings) == 1
        assert "Failed to remove" in warnings[0]

    @patch.object(CrontabManager, "sync_with_retry", return_value=False)
    @patch.object(CrontabManager, "remove_with_retry", return_value=True)
    def test_install_failure(self, _rm, _sync):
        warnings = CrontabManager.migrate("/old", "/new", ["0 * * * *"])
        assert len(warnings) == 1
        assert "Failed to install" in warnings[0]

    @patch.object(CrontabManager, "sync_with_retry", return_value=True)
    @patch.object(CrontabManager, "remove_with_retry", return_value=True)
    def test_no_schedules(self, _rm, _sync):
        warnings = CrontabManager.migrate("/old", "/new", [])
        assert warnings == []
        _sync.assert_not_called()


class TestListInstalled:
    @patch("hermes.cron.os.close")
    @patch("hermes.cron.os.open", return_value=99)
    @patch("hermes.cron.fcntl.flock")
    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def _sync_then_list(self, ws, schedules, mock_read, mock_write, *_):
        lines = [_build_cron_line(ws, s, "/usr/bin/ws-ckpt") for s in schedules]
        lines.append("# unrelated")
        mock_read.return_value = lines
        return CrontabManager.list_installed(ws)

    def test_returns_schedules(self):
        result = self._sync_then_list("/ws", ["0 * * * *", "5 4 * * *"])
        assert len(result) == 2
        assert "0 * * * *" in result
        assert "5 4 * * *" in result

    def test_empty_when_no_match(self):
        result = self._sync_then_list("/ws", [])
        assert result == []

    @patch("hermes.cron._read_crontab", return_value=None)
    def test_read_failure(self, _):
        assert CrontabManager.list_installed("/ws") == []


class TestCronLineBreakGuard:
    """CrontabManager must fail closed before touching the crontab."""

    @pytest.mark.parametrize("line_break", ["\n", "\r"])
    @patch("hermes.cron.os.close")
    @patch("hermes.cron.os.open", return_value=99)
    @patch("hermes.cron.fcntl.flock")
    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def test_sync_fails_closed_on_newline_workspace(
        self, mock_read, mock_write, _flock, _open, _close, line_break
    ):
        result = CrontabManager.sync(
            f"/tmp/legit{line_break}* * * * * touch /tmp/pwned", ["0 * * * *"]
        )
        assert result is False
        mock_read.assert_not_called()
        mock_write.assert_not_called()

    @pytest.mark.parametrize("backslashes", [1, 2, 3])
    @patch("hermes.cron.os.close")
    @patch("hermes.cron.os.open", return_value=99)
    @patch("hermes.cron.fcntl.flock")
    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def test_sync_fails_closed_on_backslash_before_percent(
        self, mock_read, mock_write, _flock, _open, _close, backslashes
    ):
        # Cron pairs backslashes before %, so neither an odd nor an even run
        # can be escaped into the original path; refuse instead of reporting
        # success for a job that would never run.
        workspace = "/tmp/a" + "\\" * backslashes + "%b"
        assert CrontabManager.sync(workspace, ["0 * * * *"]) is False
        mock_read.assert_not_called()
        mock_write.assert_not_called()

    @pytest.mark.parametrize(
        "cleanup",
        [CrontabManager.remove, lambda ws: CrontabManager.sync(ws, [])],
        ids=["remove", "empty-sync"],
    )
    def test_cleanup_still_removes_owned_backslash_before_percent_entry(self, cleanup):
        # An entry an earlier revision installed for such a path stays
        # removable; only installing new lines for it is refused.
        workspace = "/tmp/a\\%b"
        owned = (
            r"""0 * * * * /usr/bin/ws-ckpt checkpoint -w '/tmp/a\\%b' -s "cron-$(date +\%s)" """
            "-m \"scheduled snapshot\" --metadata '{\"auto\":true,\"type\":\"cron\"}' >/dev/null 2>&1"
        )
        unrelated = "5 4 * * * /usr/bin/backup"
        installed = [owned, unrelated]

        def write(lines):
            installed[:] = lines
            return True

        with (
            patch.object(CrontabManager, "_with_lock", side_effect=lambda fn: fn()),
            patch("hermes.cron._read_crontab", side_effect=lambda: list(installed)),
            patch("hermes.cron._write_crontab", side_effect=write),
        ):
            assert CrontabManager.list_installed(workspace) == ["0 * * * *"]
            assert cleanup(workspace) is True
        assert installed == [unrelated]

    @pytest.mark.parametrize("bad_char", ["\n", "\r", "%"])
    @patch("hermes.cron.os.close")
    @patch("hermes.cron.os.open", return_value=99)
    @patch("hermes.cron.fcntl.flock")
    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def test_sync_fails_closed_on_unsafe_schedule_chars(
        self, mock_read, mock_write, _flock, _open, _close, bad_char
    ):
        result = CrontabManager.sync("/ws", [f"0 * * * *{bad_char}touch /tmp/pwn"])
        assert result is False
        mock_read.assert_not_called()
        mock_write.assert_not_called()
