"""Tests for hermes cron module."""

import errno
import logging
import os
import shlex
import stat
import threading
import pytest
from unittest.mock import MagicMock, patch, call

import hermes.cron as cron_mod
from hermes.cron import (
    validate_cron_expr,
    parse_schedules_update,
    _build_cron_line,
    _default_lock_path,
    _match_workspace,
    _read_crontab,
    _write_crontab,
    CronLockError,
    CrontabManager,
)


@pytest.fixture(autouse=True)
def isolated_lock_path(tmp_path, monkeypatch):
    monkeypatch.setattr(cron_mod, "_LOCK_PATH", str(tmp_path / "ws-ckpt-cron.lockdir"))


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

    @pytest.mark.parametrize(
        "expr",
        ["# 0 * * *", "PATH=/tmp 0 * * *", "0\x0b* * * *", "0\x7f * * * *"],
    )
    def test_rejects_comment_assignment_and_control_tokens(self, expr):
        # Comment/assignment fields cannot be recognized as plugin-owned
        # by _CRON_JOB, so a schedule written from them could never be
        # listed or removed. Control tokens are rejected by validator
        # policy even where the ownership matcher would still match.
        assert validate_cron_expr(expr) is False


class TestParseSchedulesUpdate:
    def test_exact_duplicates_keep_first_position_and_remove_once(self) -> None:
        a, b = "0 * * * *", "5 4 * * *"
        old = [a, b, a]
        assert parse_schedules_update(f'set ["{a}","{b}","  {a}  "]', []) == ([a, b], None)
        assert parse_schedules_update(f"remove {a}", old) == ([b], None)
        assert parse_schedules_update(f"add {b}", old) == ([a, b], None)
        assert old == [a, b, a]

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
        mock_run.return_value = MagicMock(returncode=0, stdout=b"line1\nline2\n", stderr=b"")
        result = _read_crontab()
        assert result == ["line1", "line2"]

    @patch("hermes.cron.subprocess.run")
    def test_no_crontab(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stderr=b"no crontab for user")
        assert _read_crontab() == []

    @patch("hermes.cron.subprocess.run")
    def test_other_error(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stderr=b"permission denied")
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
        assert args[1]["input"].endswith(b"\n")

    @patch("hermes.cron.subprocess.run")
    def test_failure(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1)
        assert _write_crontab(["line1"]) is False

    @patch("hermes.cron.subprocess.run", side_effect=OSError)
    def test_exception(self, _):
        assert _write_crontab(["line1"]) is False


class TestCrontabManagerSync:
    @pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85", "\v", "\f", "\x1c"])
    def test_unicode_cwd_round_trips_through_crontab(self, tmp_path, monkeypatch, separator):
        launch = tmp_path / f"launch{separator}dir"
        launch.mkdir()
        monkeypatch.chdir(launch)
        original = f"# unrelated{separator}comment\n".encode("utf-8")
        table = original

        def crontab(args, **kwargs):
            nonlocal table
            if args == ["crontab", "-"]:
                table = kwargs["input"]
            else:
                assert args == ["crontab", "-l"]
            return MagicMock(returncode=0, stdout=table)

        with (
            patch.object(CrontabManager, "_with_lock", side_effect=lambda action: action()),
            patch("hermes.cron.subprocess.run", side_effect=crontab),
        ):
            for schedule in ["5 4 * * *", "7 6 * * *"]:
                assert CrontabManager.sync("./project", [schedule])
                assert CrontabManager.list_installed("./project") == [schedule]
                assert table.count(b"checkpoint -w") == 1
            assert CrontabManager.remove("./project")
            assert table == original

    @pytest.mark.parametrize(
        "selector,expected",
        [
            ("relws", "/launch/session/relws"),
            ("./project", "/launch/session/./project"),
            ("ws-dir/project", "/launch/session/ws-dir/project"),
            ("ws-dir\\project", "/launch/session/ws-dir\\project"),
            ("./ws-abc", "/launch/session/./ws-abc"),
            ("alias/../live", "/launch/session/alias/../live"),
            ("a\\b", "/launch/session/a\\b"),
            (".", "/launch/session"),
            ("..", "/launch"),
            ("ws-abc123", "ws-abc123"),
            ("ws-abc123-2", "ws-abc123-2"),
            ("ws-abc123-42", "ws-abc123-42"),
            ("ws-abc123-4294967295", "ws-abc123-4294967295"),
            ("ws-abc123-4294967296", "/launch/session/ws-abc123-4294967296"),
            ("ws-abc123-0", "/launch/session/ws-abc123-0"),
            ("ws-abc123-1", "/launch/session/ws-abc123-1"),
            ("ws-abc123-00", "/launch/session/ws-abc123-00"),
            ("ws-abc123-01", "/launch/session/ws-abc123-01"),
            ("ws-abc123-2-extra", "/launch/session/ws-abc123-2-extra"),
            ("ws-abc123-+2", "/launch/session/ws-abc123-+2"),
            ("ws-project", "/launch/session/ws-project"),
            ("ws-abc", "/launch/session/ws-abc"),
            ("/project", "/project"),
        ],
    )
    def test_schedule_keeps_the_cli_workspace_across_resync_and_removal(self, selector, expected):
        binary = "/usr/bin/ws-ckpt"
        other = _build_cron_line("/other/project", "0 9 * * *", binary)
        custom = f"15 2 * * * ws-ckpt checkpoint -w '{selector}' -s nightly"
        installed = [other, custom, _build_cron_line(selector, "5 3 * * *", binary)]

        def write(lines):
            installed[:] = lines
            return True

        with (
            patch.object(CrontabManager, "_with_lock", side_effect=lambda action: action()),
            patch("hermes.cron.os.getcwd", return_value="/launch/session"),
            patch("hermes.cron._read_crontab", return_value=installed),
            patch("hermes.cron._write_crontab", side_effect=write),
        ):
            assert CrontabManager.list_installed(selector) == ["5 3 * * *"]
            for _ in range(2):
                assert CrontabManager.sync(selector, ["5 4 * * *"])
                assert installed == [other, custom, _build_cron_line(expected, "5 4 * * *", binary)]
                assert CrontabManager.list_installed(selector) == ["5 4 * * *"]
            assert CrontabManager.remove(selector)
            assert installed == [other, custom]

    @pytest.mark.parametrize("selector", ["", "   "])
    def test_blank_workspace_does_not_schedule_the_launch_directory(self, selector):
        with (
            patch.object(cron_mod._thread_state, "last_lock_error", object(), create=True),
            patch.object(CrontabManager, "_with_lock") as lock,
            patch("hermes.cron._read_crontab") as read,
        ):
            assert not CrontabManager.sync(selector, ["5 4 * * *"])
            assert CrontabManager.last_lock_error() is None
            lock.assert_not_called()
            read.assert_not_called()

    @pytest.mark.parametrize("workspace", ["./app", "ws-abc123"])
    def test_non_utf8_cwd_is_rejected_before_reading_crontab(self, workspace, caplog):
        binary = "bin/ws-ckpt" if workspace == "ws-abc123" else "/usr/bin/ws-ckpt"
        with (
            patch("hermes.cron.os.getcwd", return_value=os.fsdecode(b"/session-\xff")),
            patch("hermes.cron.shutil.which", return_value=binary),
            patch("hermes.cron._read_crontab", return_value=[]) as read,
            patch("hermes.cron._write_crontab", return_value=True) as write,
        ):
            assert not CrontabManager.sync(workspace, ["5 4 * * *"])
            read.assert_not_called()
            write.assert_not_called()
            assert "UTF-8" in caplog.text

    @pytest.mark.parametrize(
        "selector,is_id",
        [
            ("ws-abc123", True),
            ("ws-000000", True),
            ("ws-abcdef", True),
            ("ws-abc123-2", True),
            ("ws-abc123-4294967295", True),
            ("ws-abc123-0", False),
            ("ws-abc123-1", False),
            ("ws-abc123-00", False),
            ("ws-abc123-01", False),
            ("ws-abc123-2-extra", False),
            ("ws-abc123-+2", False),
            ("ws-project", False),
            ("ws-", False),
            ("ws-abc12", False),
            ("ws-abc1234", False),
            ("ws-ABC123", False),
            ("ws-abc12g", False),
            ("ws-abc123-", False),
            ("ws-abc123-x", False),
            ("ws-abc123-02", False),
            ("ws-abc123-4294967296", False),
            ("ws-abc123/sub", False),
            ("relws", False),
            ("/abs/ws-abc123", False),
        ],
    )
    def test_is_generated_ws_id_matches_the_cli_format(self, selector, is_id):
        assert cron_mod._is_generated_ws_id(selector) is is_id

    @pytest.mark.parametrize("cwd", ["/bad\nname", "/bad\\%name", OSError("cwd unavailable")])
    def test_unusable_launch_directory_leaves_table_untouched(self, cwd):
        with (
            patch.object(CrontabManager, "_with_lock", side_effect=lambda action: action()),
            patch("hermes.cron.os.getcwd", side_effect=[cwd]),
            patch("hermes.cron._read_crontab") as read,
            patch("hermes.cron._write_crontab") as write,
        ):
            assert not CrontabManager.sync("./project", ["5 4 * * *"])
            read.assert_not_called()
            write.assert_not_called()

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

    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def test_replaces_old_entries(self, mock_read, mock_write):
        old_line = _build_cron_line("/ws", "0 * * * *", "/usr/bin/ws-ckpt")
        mock_read.return_value = ["# comment", old_line]
        result = CrontabManager.sync("/ws", ["5 4 * * *"])
        assert result is True
        written = mock_write.call_args[0][0]
        assert any("5 4 * * *" in l for l in written)
        assert not any("0 * * * *" in l and "ws-ckpt" in l for l in written)
        assert "# comment" in written

    @patch("hermes.cron._read_crontab", return_value=None)
    def test_read_failure(self, _read):
        assert CrontabManager.sync("/ws", ["0 * * * *"]) is False


class TestCrontabManagerRemove:
    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def test_removes_entries(self, mock_read, mock_write):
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
    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def _sync_then_list(self, ws, schedules, mock_read, mock_write):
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
    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def test_sync_fails_closed_on_newline_workspace(
        self, mock_read, mock_write, line_break
    ):
        result = CrontabManager.sync(
            f"/tmp/legit{line_break}* * * * * touch /tmp/pwned", ["0 * * * *"]
        )
        assert result is False
        mock_read.assert_not_called()
        mock_write.assert_not_called()

    @pytest.mark.parametrize("backslashes", [1, 2, 3])
    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def test_sync_fails_closed_on_backslash_before_percent(
        self, mock_read, mock_write, backslashes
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

    @pytest.mark.parametrize(
        "schedule", ["# 0 * * *", "PATH=/tmp 0 * * *", "not-a-cron"]
    )
    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def test_sync_fails_closed_on_unownable_schedule(
        self, mock_read, mock_write, schedule
    ):
        assert CrontabManager.sync("/ws", [schedule]) is False
        mock_read.assert_not_called()
        mock_write.assert_not_called()

    @pytest.mark.parametrize("bad_char", ["\n", "\r", "%"])
    @patch("hermes.cron._write_crontab", return_value=True)
    @patch("hermes.cron._read_crontab")
    def test_sync_fails_closed_on_unsafe_schedule_chars(
        self, mock_read, mock_write, bad_char
    ):
        result = CrontabManager.sync("/ws", [f"0 * * * *{bad_char}touch /tmp/pwn"])
        assert result is False
        mock_read.assert_not_called()
        mock_write.assert_not_called()


class TestCrontabLock:
    """Directory lock protocol shared with the OpenClaw plugin."""

    def test_default_lock_path_uses_per_user_lockdir_matching_openclaw(self, tmp_path, monkeypatch):
        monkeypatch.setattr("hermes.cron.tempfile.gettempdir", lambda: str(tmp_path))
        expected = os.path.join(str(tmp_path), f"ws-ckpt-cron-{os.getuid()}.lockdir")
        assert _default_lock_path() == expected

    def test_owner_creates_and_removes_lock_directory(self):
        lock_dir = cron_mod._LOCK_PATH
        observed_mode = []

        def fake_read():
            assert os.path.isdir(lock_dir)
            observed_mode.append(stat.S_IMODE(os.stat(lock_dir).st_mode))
            return []

        with (
            patch("hermes.cron._read_crontab", side_effect=fake_read),
            patch("hermes.cron._write_crontab", return_value=True),
        ):
            assert CrontabManager.sync("/ws", ["0 * * * *"]) is True

        assert observed_mode == [0o700]
        assert not os.path.exists(lock_dir)

    def test_releases_lock_directory_when_operation_raises(self):
        lock_dir = cron_mod._LOCK_PATH
        with (
            patch("hermes.cron._read_crontab", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError, match="boom"),
        ):
            CrontabManager.sync("/ws", ["0 * * * *"])

        assert not os.path.exists(lock_dir)
        # Subsequent sync acquires and completes cleanly after a raised error.
        with (
            patch("hermes.cron._read_crontab", return_value=[]),
            patch("hermes.cron._write_crontab", return_value=True),
        ):
            assert CrontabManager.sync("/ws", ["0 * * * *"]) is True
        assert not os.path.exists(lock_dir)

    def test_cleanup_ignores_already_removed_lock_directory(self):
        lock_dir = cron_mod._LOCK_PATH

        def remove_inside_body():
            os.rmdir(lock_dir)
            return []

        with (
            patch("hermes.cron._read_crontab", side_effect=remove_inside_body),
            patch("hermes.cron._write_crontab", return_value=True),
        ):
            assert CrontabManager.sync("/ws", ["0 * * * *"]) is True
        assert not os.path.exists(lock_dir)

    def test_times_out_fail_closed_without_evicting_foreign_lock_directory(self, monkeypatch):
        lock_dir = cron_mod._LOCK_PATH
        # Simulate an active OpenClaw holder holding the shared lock directory.
        os.mkdir(lock_dir, 0o700)
        monkeypatch.setattr(cron_mod, "_LOCK_MAX_WAIT_S", 0.06)
        monkeypatch.setattr(cron_mod, "_LOCK_POLL_INTERVAL_S", 0.01)

        with (
            patch("hermes.cron._read_crontab") as mock_read,
            patch("hermes.cron._write_crontab") as mock_write,
        ):
            assert CrontabManager.sync("/ws", ["0 * * * *"]) is False
            mock_read.assert_not_called()
            mock_write.assert_not_called()

        # Non-owner must leave the active holder's directory intact.
        assert os.path.isdir(lock_dir)

    def test_waits_for_foreign_lock_directory_release_and_completes(self, monkeypatch):
        lock_dir = cron_mod._LOCK_PATH
        os.mkdir(lock_dir, 0o700)
        monkeypatch.setattr(cron_mod, "_LOCK_MAX_WAIT_S", 2.0)
        monkeypatch.setattr(cron_mod, "_LOCK_POLL_INTERVAL_S", 0.01)

        def release_foreign_lock():
            os.rmdir(lock_dir)

        timer = threading.Timer(0.04, release_foreign_lock)
        timer.start()
        try:
            with (
                patch("hermes.cron._read_crontab", return_value=[]),
                patch("hermes.cron._write_crontab", return_value=True) as mock_write,
            ):
                assert CrontabManager.sync("/ws", ["0 * * * *"]) is True
                mock_write.assert_called_once()
        finally:
            timer.cancel()

        assert not os.path.exists(lock_dir)

    def test_non_contention_error_fails_immediately_without_polling(self):
        with (
            patch("hermes.cron.os.mkdir", side_effect=PermissionError("EACCES")) as mock_mkdir,
            patch("hermes.cron.time.sleep") as mock_sleep,
            patch("hermes.cron.os.rmdir") as mock_rmdir,
            patch("hermes.cron._read_crontab") as mock_read,
            patch("hermes.cron._write_crontab") as mock_write,
        ):
            assert CrontabManager.sync("/ws", ["0 * * * *"]) is False
            mock_mkdir.assert_called_once()
            mock_sleep.assert_not_called()
            mock_rmdir.assert_not_called()
            mock_read.assert_not_called()
            mock_write.assert_not_called()

    def test_concurrent_syncs_serialize_read_modify_write(self, monkeypatch):
        monkeypatch.setattr(cron_mod, "_LOCK_MAX_WAIT_S", 2.0)
        monkeypatch.setattr(cron_mod, "_LOCK_POLL_INTERVAL_S", 0.01)

        events: list[str] = []
        events_lock = threading.Lock()
        first_in_critical = threading.Event()
        release_first = threading.Event()
        second_entered = threading.Event()
        call_counter = 0

        def fake_read():
            nonlocal call_counter
            with events_lock:
                call_counter += 1
                idx = call_counter
                events.append(f"read-{idx}")
            if idx == 1:
                first_in_critical.set()
                assert release_first.wait(timeout=2.0)
            else:
                second_entered.set()
            return []

        def fake_write(_lines):
            with events_lock:
                events.append(f"write-{call_counter}")
            return True

        results: dict[str, bool] = {}

        def worker(name: str, schedule: str):
            results[name] = CrontabManager.sync("/ws", [schedule])

        with (
            patch("hermes.cron._read_crontab", side_effect=fake_read),
            patch("hermes.cron._write_crontab", side_effect=fake_write),
        ):
            t1 = threading.Thread(target=worker, args=("first", "0 * * * *"))
            t2 = threading.Thread(target=worker, args=("second", "5 * * * *"))
            t1.start()
            assert first_in_critical.wait(timeout=2.0)
            t2.start()
            # While thread 1 holds the directory lock, thread 2 must remain blocked.
            assert second_entered.wait(timeout=0.08) is False
            release_first.set()
            t1.join(timeout=2.0)
            t2.join(timeout=2.0)

        assert results == {"first": True, "second": True}
        assert events == ["read-1", "write-1", "read-2", "write-2"]
        assert not os.path.exists(cron_mod._LOCK_PATH)

    def test_legacy_lock_file_does_not_block_upgraded_sync(self, tmp_path, monkeypatch):
        # Legacy Hermes created a persistent regular file at $TMPDIR/ws-ckpt-cron.lock
        # and never unlinked it. Upgrading must acquire the new lockdir immediately.
        legacy_file = tmp_path / "ws-ckpt-cron.lock"
        legacy_file.write_text("", encoding="utf-8")
        monkeypatch.setattr("hermes.cron.tempfile.gettempdir", lambda: str(tmp_path))
        new_lock_dir = _default_lock_path()
        monkeypatch.setattr(cron_mod, "_LOCK_PATH", new_lock_dir)

        with (
            patch("hermes.cron._read_crontab", return_value=[]),
            patch("hermes.cron._write_crontab", return_value=True) as mock_write,
        ):
            assert CrontabManager.sync("/ws", ["0 * * * *"]) is True
            mock_write.assert_called_once()

        assert legacy_file.is_file()
        assert not os.path.exists(new_lock_dir)


class TestCrontabLockDiagnostics:
    """Lock-acquisition failures must surface actionable diagnostics distinct from crontab errors."""

    def test_timeout_records_and_logs_lockdir_path_and_recovery_command(
        self, monkeypatch, caplog
    ):
        lock_dir = cron_mod._LOCK_PATH
        os.mkdir(lock_dir, 0o700)
        monkeypatch.setattr(cron_mod, "_LOCK_MAX_WAIT_S", 0.05)
        monkeypatch.setattr(cron_mod, "_LOCK_POLL_INTERVAL_S", 0.01)

        with (
            caplog.at_level(logging.WARNING, logger="hermes.cron"),
            patch("hermes.cron._read_crontab") as mock_read,
            patch("hermes.cron._write_crontab") as mock_write,
        ):
            assert CrontabManager.sync("/ws", ["0 * * * *"]) is False
            mock_read.assert_not_called()
            mock_write.assert_not_called()

        err = CrontabManager.last_lock_error()
        assert isinstance(err, CronLockError)
        assert err.kind == "timeout"
        assert err.lock_path == lock_dir
        assert err.os_error is None
        assert "Timed out acquiring cron lock directory" in err.message
        assert lock_dir in err.message
        assert "Confirm no live holder process is running" in err.message
        assert f"`rmdir {lock_dir}`" in err.message
        assert "crontab -e" not in err.message

        assert any(
            lock_dir in rec.message and f"rmdir {lock_dir}" in rec.message
            for rec in caplog.records
        )
        # Fail-closed: foreign lock directory remains untouched.
        assert os.path.isdir(lock_dir)

    def test_timeout_quotes_lock_path_in_recovery_command(self, tmp_path, monkeypatch):
        lock_dir = str(tmp_path / "cron lock space.lockdir")
        os.mkdir(lock_dir, 0o700)
        monkeypatch.setattr(cron_mod, "_LOCK_PATH", lock_dir)
        monkeypatch.setattr(cron_mod, "_LOCK_MAX_WAIT_S", 0.05)
        monkeypatch.setattr(cron_mod, "_LOCK_POLL_INTERVAL_S", 0.01)

        assert CrontabManager.sync("/ws", ["0 * * * *"]) is False

        err = CrontabManager.last_lock_error()
        assert err is not None
        quoted = shlex.quote(lock_dir)
        assert f"`rmdir {quoted}`" in err.message
        assert f"`rmdir {lock_dir}`" not in err.message

    @pytest.mark.parametrize("kind", ["file", "symlink"])
    def test_non_directory_lock_path_uses_rm_recovery(
        self, tmp_path, monkeypatch, kind
    ):
        lock_dir = tmp_path / "blocked.lockdir"
        if kind == "file":
            lock_dir.write_text("not a directory", encoding="utf-8")
        else:
            lock_dir.symlink_to(tmp_path / "missing-target")
        monkeypatch.setattr(cron_mod, "_LOCK_PATH", str(lock_dir))
        monkeypatch.setattr(cron_mod, "_LOCK_MAX_WAIT_S", 0.05)
        monkeypatch.setattr(cron_mod, "_LOCK_POLL_INTERVAL_S", 0.01)

        assert CrontabManager.sync("/ws", ["0 * * * *"]) is False

        err = CrontabManager.last_lock_error()
        assert err is not None
        assert err.kind == "timeout"
        expected_kind = "regular file" if kind == "file" else "symbolic link"
        assert expected_kind in err.message
        assert "not a directory" in err.message
        assert f"`rm {shlex.quote(str(lock_dir))}`" in err.message
        assert "rmdir" not in err.message
        if kind == "file":
            assert lock_dir.read_text(encoding="utf-8") == "not a directory"
        else:
            assert lock_dir.is_symlink()

    @pytest.mark.parametrize(
        ("exc", "expected_code"),
        [
            (PermissionError(errno.EACCES, "Permission denied"), "EACCES"),
            (OSError(errno.EROFS, "Read-only file system"), "EROFS"),
            (PermissionError("EACCES"), "EACCES"),
        ],
    )
    def test_non_contention_os_error_records_and_logs_lockdir_and_error_detail(
        self, caplog, exc, expected_code
    ):
        lock_dir = cron_mod._LOCK_PATH
        with (
            caplog.at_level(logging.WARNING, logger="hermes.cron"),
            patch("hermes.cron.os.mkdir", side_effect=exc) as mock_mkdir,
            patch("hermes.cron.time.sleep") as mock_sleep,
            patch("hermes.cron.os.rmdir") as mock_rmdir,
            patch("hermes.cron._read_crontab") as mock_read,
            patch("hermes.cron._write_crontab") as mock_write,
        ):
            assert CrontabManager.sync("/ws", ["0 * * * *"]) is False
            mock_mkdir.assert_called_once()
            mock_sleep.assert_not_called()
            mock_rmdir.assert_not_called()
            mock_read.assert_not_called()
            mock_write.assert_not_called()

        err = CrontabManager.last_lock_error()
        assert isinstance(err, CronLockError)
        assert err.kind == "os_error"
        assert err.lock_path == lock_dir
        assert err.os_error is not None and expected_code in err.os_error
        assert f"Failed to create cron lock directory {lock_dir}" in err.message
        assert expected_code in err.message
        assert "confirming no live holder process is running" in err.message
        assert f"`rmdir {lock_dir}`" in err.message
        assert "crontab -e" not in err.message

        assert any(
            lock_dir in rec.message
            and expected_code in rec.message
            and f"rmdir {lock_dir}" in rec.message
            for rec in caplog.records
        )

    def test_remove_surfaces_lock_timeout_diagnostic(self, monkeypatch, caplog):
        lock_dir = cron_mod._LOCK_PATH
        os.mkdir(lock_dir, 0o700)
        monkeypatch.setattr(cron_mod, "_LOCK_MAX_WAIT_S", 0.05)
        monkeypatch.setattr(cron_mod, "_LOCK_POLL_INTERVAL_S", 0.01)

        with caplog.at_level(logging.WARNING, logger="hermes.cron"):
            assert CrontabManager.remove("/ws") is False

        err = CrontabManager.last_lock_error()
        assert err is not None and err.kind == "timeout"
        assert f"`rmdir {lock_dir}`" in err.message
        assert any(f"rmdir {lock_dir}" in rec.message for rec in caplog.records)
        assert os.path.isdir(lock_dir)

    def test_sync_with_retry_stops_early_on_lock_failure_but_retries_crontab_failure(
        self, monkeypatch
    ):
        monkeypatch.setattr(cron_mod, "_LOCK_MAX_WAIT_S", 0.05)
        monkeypatch.setattr(cron_mod, "_LOCK_POLL_INTERVAL_S", 0.01)

        # Non-contention OS error must fail after a single attempt without retrying.
        with patch(
            "hermes.cron.os.mkdir",
            side_effect=PermissionError(errno.EACCES, "Permission denied"),
        ) as mock_mkdir:
            assert CrontabManager.sync_with_retry("/ws", ["0 * * * *"], retries=3) is False
            mock_mkdir.assert_called_once()
            assert CrontabManager.last_lock_error() is not None
            assert CrontabManager.last_lock_error().kind == "os_error"

        # Lock timeout must also stop after a single wait window instead of burning 3x5s.
        os.mkdir(cron_mod._LOCK_PATH, 0o700)
        try:
            with patch.object(
                CrontabManager, "sync", wraps=CrontabManager.sync
            ) as spy_sync:
                assert CrontabManager.sync_with_retry("/ws", ["0 * * * *"], retries=3) is False
                assert spy_sync.call_count == 1
                assert CrontabManager.last_lock_error() is not None
                assert CrontabManager.last_lock_error().kind == "timeout"
        finally:
            os.rmdir(cron_mod._LOCK_PATH)

        # Crontab command failure (lock acquired) still retries all 3 times with no lock error.
        with patch("hermes.cron._read_crontab", return_value=None) as mock_read:
            assert CrontabManager.sync_with_retry("/ws", ["0 * * * *"], retries=3) is False
            assert mock_read.call_count == 3
            assert CrontabManager.last_lock_error() is None

    def test_migrate_surfaces_lock_timeout_warnings_distinct_from_crontab_failure(
        self, monkeypatch
    ):
        lock_dir = cron_mod._LOCK_PATH
        os.mkdir(lock_dir, 0o700)
        monkeypatch.setattr(cron_mod, "_LOCK_MAX_WAIT_S", 0.05)
        monkeypatch.setattr(cron_mod, "_LOCK_POLL_INTERVAL_S", 0.01)

        with (
            patch("hermes.cron._read_crontab") as mock_read,
            patch("hermes.cron._write_crontab") as mock_write,
        ):
            warnings = CrontabManager.migrate("/old", "/new", ["0 * * * *"])
            mock_read.assert_not_called()
            mock_write.assert_not_called()

        assert len(warnings) == 2
        assert "Failed to remove cron entries for old workspace /old" in warnings[0]
        assert "cron jobs may still be active" in warnings[0]
        assert "Failed to install cron entries for /new" in warnings[1]
        for warning in warnings:
            assert lock_dir in warning
            assert "Timed out acquiring cron lock directory" in warning
            assert "Confirm no live holder process is running" in warning
            assert f"`rmdir {lock_dir}`" in warning
            assert "crontab -e" not in warning
            assert "manual retry" not in warning
        assert os.path.isdir(lock_dir)

    def test_migrate_surfaces_non_contention_os_error_warnings(self):
        lock_dir = cron_mod._LOCK_PATH
        with (
            patch(
                "hermes.cron.os.mkdir",
                side_effect=OSError(errno.EROFS, "Read-only file system"),
            ),
            patch("hermes.cron._read_crontab") as mock_read,
        ):
            warnings = CrontabManager.migrate("/old", "/new", ["0 * * * *"])
            mock_read.assert_not_called()

        assert len(warnings) == 2
        for warning in warnings:
            assert lock_dir in warning
            assert "EROFS" in warning
            assert "Read-only file system" in warning
            assert f"`rmdir {lock_dir}`" in warning
            assert "crontab -e" not in warning
            assert "manual retry" not in warning

    def test_migrate_crontab_command_failure_keeps_crontab_warnings_without_lock_guidance(
        self, caplog
    ):
        lock_dir = cron_mod._LOCK_PATH
        with (
            caplog.at_level(logging.WARNING, logger="hermes.cron"),
            patch("hermes.cron._read_crontab", return_value=None),
        ):
            warnings = CrontabManager.migrate("/old", "/new", ["0 * * * *"])

        assert len(warnings) == 2
        assert "crontab -e" in warnings[0]
        assert "cron jobs may still be active" in warnings[0]
        assert "manual retry" in warnings[1]
        for warning in warnings:
            assert lock_dir not in warning
            assert "rmdir" not in warning
            assert "cron lock directory" not in warning
        assert CrontabManager.last_lock_error() is None
        assert caplog.records == []


class TestCrontabUtf8AndDedupe:
    def test_read_and_write_crontab_c_locale_env_roundtrip_and_cr_preservation(self, tmp_path):
        import shlex
        import subprocess as sp
        import sys
        from pathlib import Path

        store = tmp_path / "crontab.bin"
        raw_unrelated = (
            b"# \xe6\xaf\x8f\xe6\x97\xa5\xe5\xa4\x87\xe4\xbb\xbd\n"
            b"# legacy-\x80-comment\n"
            b"15 3 * * * /bin/true # keep\r0 1 * * * /bin/false\n"
        )
        store.write_bytes(raw_unrelated)
        quoted_store = shlex.quote(str(store))
        stub = tmp_path / "crontab"
        stub.write_text(
            f'#!/bin/sh\n[ "$1" = "-l" ] && cat {quoted_store} && exit 0\n'
            f'[ "$1" = "-" ] && cat > {quoted_store} && exit 0\nexit 1\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        ws_bin = tmp_path / "ws-ckpt"
        ws_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        ws_bin.chmod(0o755)
        plugin_root = Path(__file__).resolve().parents[2]
        code = (
            f"import os, sys; sys.path.insert(0, {str(plugin_root)!r}); "
            "from hermes.cron import CrontabManager; "
            "ws = os.environ['WS_CKPT_WORKSPACE']; "
            "assert CrontabManager.sync(ws, ['0 * * * *', '  0 * * * *  ']) is True; "
            "assert CrontabManager.sync(ws, ['0 * * * *']) is True; "
            "assert CrontabManager.list_installed(ws) == ['0 * * * *']; "
            "assert CrontabManager.list_installed(ws + '-other') == []; "
            "assert CrontabManager.remove(ws) is True; "
            "assert CrontabManager.list_installed(ws) == []"
        )
        env = {
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ.get('PATH', '')}",
            "TMPDIR": str(tmp_path),
            "WS_CKPT_WORKSPACE": "/tmp/\u6d4b\u8bd5",
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONUTF8": "0",
            "PYTHONCOERCECLOCALE": "0",
        }
        proc = sp.run([sys.executable, "-B", "-c", code], env=env, capture_output=True)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        # After sync twice + remove, unrelated legacy bytes and embedded CR
        # must remain byte-for-byte identical without splitting the CR record.
        assert store.read_bytes() == raw_unrelated

    def test_sync_c_locale_env_installs_single_utf8_job_and_keeps_unrelated_cr(self, tmp_path):
        import shlex
        import subprocess as sp
        import sys
        from pathlib import Path

        store = tmp_path / "crontab.bin"
        raw_unrelated = b"15 3 * * * /bin/true # legacy-\x80\r0 1 * * * /bin/false\n"
        store.write_bytes(raw_unrelated)
        quoted_store = shlex.quote(str(store))
        stub = tmp_path / "crontab"
        stub.write_text(
            f'#!/bin/sh\n[ "$1" = "-l" ] && cat {quoted_store} && exit 0\n'
            f'[ "$1" = "-" ] && cat > {quoted_store} && exit 0\nexit 1\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        ws_bin = tmp_path / "ws-ckpt"
        ws_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        ws_bin.chmod(0o755)
        plugin_root = Path(__file__).resolve().parents[2]
        code = (
            f"import os, sys; sys.path.insert(0, {str(plugin_root)!r}); "
            "from hermes.cron import CrontabManager; "
            "ws = os.environ['WS_CKPT_WORKSPACE']; "
            "assert CrontabManager.sync(ws, ['0 * * * *', '  0 * * * *  ']) is True; "
            "assert CrontabManager.sync(ws, ['0 * * * *']) is True; "
            "assert CrontabManager.list_installed(ws) == ['0 * * * *']"
        )
        env = {
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ.get('PATH', '')}",
            "TMPDIR": str(tmp_path),
            "WS_CKPT_WORKSPACE": "/tmp/\u6d4b\u8bd5",
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONUTF8": "0",
            "PYTHONCOERCECLOCALE": "0",
        }
        proc = sp.run([sys.executable, "-B", "-c", code], env=env, capture_output=True)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        final_bytes = store.read_bytes()
        assert final_bytes.startswith(raw_unrelated)
        assert final_bytes.count(b"0 * * * *") == 1
        assert final_bytes.count(b"\n") == 2
        assert "/tmp/\u6d4b\u8bd5".encode("utf-8") in final_bytes

    def test_sync_deduplicates_duplicate_schedules_and_preserves_order(self, monkeypatch):
        written: List[List[str]] = []
        monkeypatch.setattr("hermes.cron._read_crontab", lambda: [])
        monkeypatch.setattr("hermes.cron._write_crontab", lambda lines: written.append(lines) or True)
        monkeypatch.setattr("hermes.cron.shutil.which", lambda _name: "/usr/local/bin/ws-ckpt")
        monkeypatch.setattr(CrontabManager, "_with_lock", staticmethod(lambda fn: fn()))

        assert CrontabManager.sync("/tmp/ws", ["0 * * * *", "  0 * * * *  ", "30 2 * * *", "0 * * * *"]) is True
        assert len(written) == 1
        assert len(written[0]) == 2
        assert written[0][0].startswith("0 * * * * ")
        assert written[0][1].startswith("30 2 * * * ")

    def test_list_and_remove_handle_crlf_managed_line_preserving_unrelated_bytes(self, tmp_path):
        import shlex
        import subprocess as sp
        import sys
        from pathlib import Path

        store = tmp_path / "crontab.bin"
        raw_unrelated = b"15 3 * * * /bin/true # legacy-\x80\r0 1 * * * /bin/false\n"
        store.write_bytes(raw_unrelated)
        quoted_store = shlex.quote(str(store))
        stub = tmp_path / "crontab"
        stub.write_text(
            f'#!/bin/sh\n[ "$1" = "-l" ] && cat {quoted_store} && exit 0\n'
            f'[ "$1" = "-" ] && cat > {quoted_store} && exit 0\nexit 1\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        ws_bin = tmp_path / "ws-ckpt"
        ws_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        ws_bin.chmod(0o755)
        plugin_root = Path(__file__).resolve().parents[2]
        code_sync = (
            f"import os, sys; sys.path.insert(0, {str(plugin_root)!r}); "
            "from hermes.cron import CrontabManager; "
            "assert CrontabManager.sync(os.environ['WS_CKPT_WORKSPACE'], ['0 * * * *']) is True"
        )
        env = {
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ.get('PATH', '')}",
            "TMPDIR": str(tmp_path),
            "WS_CKPT_WORKSPACE": "/tmp/\u6d4b\u8bd5",
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONUTF8": "0",
            "PYTHONCOERCECLOCALE": "0",
        }
        proc = sp.run([sys.executable, "-B", "-c", code_sync], env=env, capture_output=True)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        content = store.read_bytes()
        assert content.startswith(raw_unrelated)
        managed_line = content[len(raw_unrelated):]
        assert managed_line.endswith(b"\n") and not managed_line.endswith(b"\r\n")
        # Simulate an external editor converting only the managed line to CRLF.
        store.write_bytes(raw_unrelated + managed_line[:-1] + b"\r\n")
        code_remove = (
            f"import os, sys; sys.path.insert(0, {str(plugin_root)!r}); "
            "from hermes.cron import CrontabManager; "
            "ws = os.environ['WS_CKPT_WORKSPACE']; "
            "assert CrontabManager.list_installed(ws) == ['0 * * * *']; "
            "assert CrontabManager.remove(ws) is True; "
            "assert CrontabManager.list_installed(ws) == []"
        )
        proc2 = sp.run([sys.executable, "-B", "-c", code_remove], env=env, capture_output=True)
        assert proc2.returncode == 0, proc2.stderr.decode("utf-8", "replace")
        assert store.read_bytes() == raw_unrelated
