"""Tests for hermes plugin config module."""

import os
from pathlib import Path
import sys
import types
from unittest.mock import patch

import pytest

from hermes.config import (
    HermesPluginConfig,
    MSG_TRUNCATE_LEN,
    _read_yaml_config,
    load_config,
)


def _hermes_cli_with(section):
    """A stand-in `hermes_cli` whose `plugins.ws-ckpt` section is `section`.

    `_read_yaml_config` imports `hermes_cli.config` at call time, so patching
    `sys.modules` is enough and the real module stays importable elsewhere.
    """
    package = types.ModuleType("hermes_cli")
    package.__path__ = []  # `from hermes_cli.config import ...` needs a package
    config_module = types.ModuleType("hermes_cli.config")
    config_module.load_config = lambda: {"plugins": {"ws-ckpt": section}}
    config_module.cfg_get = lambda config, *keys, default=None: (
        config.get(keys[0]).get(keys[1], default)
        if isinstance(config.get(keys[0]), dict)
        else default
    )
    package.config = config_module
    return {"hermes_cli": package, "hermes_cli.config": config_module}


class TestNonMappingYamlSection:
    """`_read_yaml_config` must yield a mapping whatever the section holds.

    The section comes from a file a user edits by hand, so any YAML value can
    appear there. The docstring contracts "dict, or {} on failure"; `or {}`
    covered only falsy values, so a scalar or list reached `load_config`, which
    calls `.get()` on it and raised AttributeError during plugin import --
    taking down every ws-ckpt tool and hook, not just the workspace field.
    """

    @pytest.mark.parametrize("section", ["just-a-scalar", ["a", "b"], 7, True])
    def test_truthy_non_mapping_section_reads_as_empty(self, section):
        # Every value here is truthy, so `or {}` passed it through unchanged.
        with patch.dict(sys.modules, _hermes_cli_with(section)), \
                patch.dict(os.environ, {}, clear=True):
            assert _read_yaml_config() == {}

    def test_load_config_survives_a_non_mapping_section(self):
        # Without the isinstance guard this raises
        # AttributeError: 'str' object has no attribute 'get'.
        with patch.dict(sys.modules, _hermes_cli_with("just-a-scalar")), \
                patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.workspace == ""
        assert cfg.auto_checkpoint is False

    def test_a_mapping_section_still_reaches_load_config(self):
        # Keeps the two cases above honest: if the stub stopped taking effect,
        # `_read_yaml_config` would fall into `except Exception` and both would
        # pass for the wrong reason.
        section = {"workspace": "/tmp/project", "autoCheckpoint": True}
        with patch.dict(sys.modules, _hermes_cli_with(section)), \
                patch.dict(os.environ, {}, clear=True):
            assert _read_yaml_config() == section
            cfg = load_config()
        assert cfg.workspace == "/tmp/project"
        assert cfg.auto_checkpoint is True


class TestMsgTruncateLen:
    def test_value(self):
        assert MSG_TRUNCATE_LEN == 80


class TestHermesPluginConfig:
    def test_dataclass_fields(self):
        cfg = HermesPluginConfig(workspace="/tmp/ws", auto_checkpoint=True)
        assert cfg.workspace == "/tmp/ws"
        assert cfg.auto_checkpoint is True


class TestLoadConfig:
    @patch("hermes.config._read_yaml_config", return_value={})
    def test_defaults_no_env(self, _mock_yaml):
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.workspace == ""
        assert cfg.auto_checkpoint is False

    @patch("hermes.config._read_yaml_config", return_value={})
    def test_env_workspace(self, _mock_yaml):
        with patch.dict(os.environ, {"WS_CKPT_WORKSPACE": "/env/ws"}, clear=True):
            cfg = load_config()
        assert cfg.workspace == "/env/ws"

    @patch("hermes.config._read_yaml_config", return_value={"workspace": "/yaml/ws"})
    def test_yaml_workspace_fallback(self, _mock_yaml):
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.workspace == "/yaml/ws"

    @patch("hermes.config._read_yaml_config", return_value={"workspace": "/yaml/ws"})
    def test_env_overrides_yaml_workspace(self, _mock_yaml):
        with patch.dict(os.environ, {"WS_CKPT_WORKSPACE": "/env/ws"}, clear=True):
            cfg = load_config()
        assert cfg.workspace == "/env/ws"

    @patch("hermes.config._read_yaml_config", return_value={})
    @pytest.mark.parametrize("val", ["true", "1", "yes", "on"])
    def test_env_auto_checkpoint_truthy(self, _mock_yaml, val):
        with patch.dict(os.environ, {"WS_CKPT_AUTO_CHECKPOINT": val}, clear=True):
            cfg = load_config()
        assert cfg.auto_checkpoint is True

    @patch("hermes.config._read_yaml_config", return_value={})
    @pytest.mark.parametrize("val", ["false", "0", "no", "off", "random"])
    def test_env_auto_checkpoint_falsy(self, _mock_yaml, val):
        with patch.dict(os.environ, {"WS_CKPT_AUTO_CHECKPOINT": val}, clear=True):
            cfg = load_config()
        assert cfg.auto_checkpoint is False

    @patch("hermes.config._read_yaml_config", return_value={"autoCheckpoint": True})
    def test_yaml_auto_checkpoint(self, _mock_yaml):
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.auto_checkpoint is True

    @patch("hermes.config._read_yaml_config", return_value={"autoCheckpoint": True})
    def test_env_overrides_yaml_auto_checkpoint(self, _mock_yaml):
        with patch.dict(os.environ, {"WS_CKPT_AUTO_CHECKPOINT": "false"}, clear=True):
            cfg = load_config()
        assert cfg.auto_checkpoint is False

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("false", False), (" OFF ", False), ("0", False), ("typo", False),
         (" true ", True), ("yes", True), (False, False), (True, True)],
    )
    def test_yaml_auto_checkpoint_requires_an_affirmative_value(self, value, expected):
        with patch("hermes.config._read_yaml_config", return_value={"autoCheckpoint": value}), \
             patch.dict(os.environ, {"WS_CKPT_AUTO_CHECKPOINT": ""}, clear=True):
            assert load_config().auto_checkpoint is expected

    @patch("hermes.config._read_yaml_config", return_value={"workspace": "  "})
    def test_whitespace_workspace_treated_as_empty(self, _mock_yaml):
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.workspace == ""

    @patch("hermes.config._read_yaml_config", return_value={"workspace": None})
    def test_none_workspace(self, _mock_yaml):
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.workspace == ""

    @patch("hermes.config._read_yaml_config", return_value={"cronSchedules": ["0 * * * *", "5 4 * * *"]})
    def test_cron_schedules_valid(self, _mock_yaml):
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.cron_schedules == ["0 * * * *", "5 4 * * *"]

    @patch("builtins.print")
    @patch("hermes.config._read_yaml_config", return_value={"cronSchedules": ["0 * * * *", "bad"]})
    def test_cron_schedules_invalid_filtered(self, _mock_yaml, mock_print):
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.cron_schedules == ["0 * * * *"]
        mock_print.assert_called_once()
        assert "bad" in mock_print.call_args[0][0]

    @patch("hermes.config._read_yaml_config", return_value={"cronSchedules": "not a list"})
    def test_cron_schedules_not_list_ignored(self, _mock_yaml):
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.cron_schedules == []

    @patch("hermes.config._read_yaml_config", return_value={"cronSchedules": []})
    def test_cron_schedules_empty(self, _mock_yaml):
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.cron_schedules == []

    @patch("hermes.config._read_yaml_config", return_value={})
    def test_cron_schedules_default(self, _mock_yaml):
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.cron_schedules == []

    def test_workspace_accepts_pathlike(self):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"workspace": Path("/yaml/ws")},
        ), patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.workspace == "/yaml/ws"

    @pytest.mark.parametrize(
        "value",
        [True, False, ["/a", "/b"], {"path": "/a"}, ("/a",), 123, 3.14],
    )
    def test_workspace_ignores_bool_numeric_and_composite_values(self, value):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"workspace": value},
        ), patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.workspace == ""

    def test_env_workspace_overrides_invalid_yaml_workspace(self):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"workspace": ["bad"]},
        ), patch.dict(os.environ, {"WS_CKPT_WORKSPACE": "/env/ws"}, clear=True):
            cfg = load_config()
        assert cfg.workspace == "/env/ws"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (1, True),
            (0, False),
            (2, False),
            (["true"], False),
            ({"enabled": True}, False),
            (None, False),
        ],
    )
    def test_auto_checkpoint_accepts_int_scalars_and_rejects_composites(
        self, value, expected
    ):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"autoCheckpoint": value},
        ), patch.dict(os.environ, {}, clear=True):
            assert load_config().auto_checkpoint is expected

    @patch("builtins.print")
    def test_cron_schedules_rejects_non_string_entries(self, mock_print):
        entries = [
            "0 * * * *",
            ["0", "*", "*", "*", "*"],
            {"a": "1 2", "b": 3},
            True,
            False,
            123,
            None,
            "",
        ]
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"cronSchedules": entries},
        ), patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.cron_schedules == ["0 * * * *"]
        mock_print.assert_called_once()
        printed = mock_print.call_args[0][0]
        assert "['0', '*', '*', '*', '*']" in printed
        assert "True" in printed

    @patch("builtins.print")
    def test_env_nul_workspace_does_not_fallback_to_yaml_or_cwd(self, mock_print):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"workspace": "/valid/yaml/ws"},
        ), patch("hermes.config.os.environ", {"WS_CKPT_WORKSPACE": "/bad\x00env"}):
            cfg = load_config()
        assert cfg.workspace == ""
        assert any("NUL" in call.args[0] for call in mock_print.call_args_list)

    @pytest.mark.parametrize("bad_ws", ["/bad\x00yaml", "\x00", Path("/bad\x00path")])
    @patch("builtins.print")
    def test_yaml_nul_workspace_treated_as_unusable(self, mock_print, bad_ws):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"workspace": bad_ws},
        ), patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.workspace == ""
        assert any("NUL" in call.args[0] for call in mock_print.call_args_list)

    @pytest.mark.parametrize("valid_ws", ["./relative-ws", "ws-default", Path("/abs/ws")])
    def test_valid_workspace_formats_preserved(self, valid_ws):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"workspace": valid_ws},
        ), patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.workspace == str(valid_ws)

    @pytest.mark.parametrize(
        "bad_ws",
        [
            "/ws\n* * * * * evil",
            "/ws\n",
            "\n/ws",
            "/ws\rname",
            "/ws\r",
            "/ws\tdir",
            "\t/ws",
            "\t",
            "/ws\x7fdel",
            Path("/ws\n"),
        ],
    )
    @patch("builtins.print")
    def test_workspace_control_chars_rejected(self, mock_print, bad_ws):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"workspace": bad_ws},
        ), patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.workspace == ""
        assert mock_print.called

    @pytest.mark.parametrize("bad_env", ["/bad\n", "\n/bad", "\t", "/bad\t", "\r/bad"])
    @patch("builtins.print")
    def test_env_edge_control_chars_do_not_fallback_to_yaml(self, mock_print, bad_env):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"workspace": "/valid/yaml/ws"},
        ), patch.dict(os.environ, {"WS_CKPT_WORKSPACE": bad_env}, clear=True):
            cfg = load_config()
        assert cfg.workspace == ""
        assert mock_print.called

    def test_yaml_leading_trailing_spaces_still_trimmed(self):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"workspace": "  /valid/ws  "},
        ), patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.workspace == "/valid/ws"

    def test_trailing_newline_workspace_does_not_sync_cron(self):
        import hermes
        from types import SimpleNamespace

        ctx = SimpleNamespace(
            register_tool=lambda *a, **kw: None,
            register_hook=lambda *a, **kw: None,
            register_command=lambda *a, **kw: None,
        )
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"workspace": "/valid/ws\n", "cronSchedules": ["0 * * * *"]},
        ), patch.dict(os.environ, {}, clear=True), patch(
            "hermes.cron._read_crontab"
        ) as mock_read, patch(
            "hermes.cron._write_crontab"
        ) as mock_write:
            hermes.register(ctx)
        mock_read.assert_not_called()
        mock_write.assert_not_called()

    @patch("builtins.print")
    def test_cron_schedules_trim_whitespace_and_ignore_blank(self, mock_print):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={
                "workspace": "/ws",
                "cronSchedules": ["  0 * * * *  ", "   ", "\t"],
            },
        ), patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.cron_schedules == ["0 * * * *"]
        assert not mock_print.called

    @patch("builtins.print")
    def test_cron_schedules_reject_newline_padded_and_dedupe_entries(self, mock_print):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={
                "workspace": "/ws",
                "cronSchedules": [
                    "0 * * * *\n",
                    "\r30 2 * * *",
                    "0 * * * *",
                    "  0 * * * *  ",
                    "15 4 * * *",
                ],
            },
        ), patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.cron_schedules == ["0 * * * *", "15 4 * * *"]
        assert any("Ignoring invalid cron expression" in str(c) for c in mock_print.call_args_list)

    @patch("builtins.print")
    def test_all_rejected_cron_schedules_warns_about_existing_jobs(self, mock_print):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"workspace": "/ws", "cronSchedules": ["* * * * *\n"]},
        ), patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.cron_schedules == []
        printed = "\n".join(str(c) for c in mock_print.call_args_list)
        assert "Ignoring invalid cron expression" in printed
        assert "previously installed cron jobs may still be active" in printed
        assert "cronSchedules set []" in printed

    @patch("builtins.print")
    def test_non_list_cron_schedules_emits_diagnostic(self, mock_print):
        for raw_val, expected_type in (
            ("0 * * * *", "str"),
            (42, "int"),
            (True, "bool"),
            ({"0 * * * *": True}, "dict"),
        ):
            mock_print.reset_mock()
            with patch(
                "hermes.config._read_yaml_config",
                return_value={"workspace": "/ws", "cronSchedules": raw_val},
            ), patch.dict(os.environ, {}, clear=True):
                cfg = load_config()
            assert cfg.cron_schedules == []
            assert any(
                f"non-list cronSchedules configuration: {expected_type}" in str(c)
                for c in mock_print.call_args_list
            )
            assert any(
                "previously installed cron jobs may still be active" in str(c)
                for c in mock_print.call_args_list
            )

    @patch("builtins.print")
    def test_cron_schedules_warns_on_non_string_items_and_preserves_first_seen_order(self, mock_print):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={
                "workspace": "/ws",
                "cronSchedules": [
                    "\t30 2 * * *\t",
                    None,
                    123,
                    {"expr": "0 * * * *"},
                    "0 * * * *",
                    "  30 2 * * *  ",
                    "0 * * * *\n",
                    "45 6 * * 1-5",
                    "45 6 * * 1-5",
                ],
            },
        ), patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.cron_schedules == ["30 2 * * *", "0 * * * *", "45 6 * * 1-5"]
        assert any("Ignoring invalid cron expression" in str(c) for c in mock_print.call_args_list)

    @patch("builtins.print")
    def test_cron_schedules_none_omitted_without_diagnostic(self, mock_print):
        with patch(
            "hermes.config._read_yaml_config",
            return_value={"workspace": "/ws", "cronSchedules": None},
        ), patch.dict(os.environ, {}, clear=True):
            cfg = load_config()
        assert cfg.cron_schedules == []
        assert not mock_print.called
