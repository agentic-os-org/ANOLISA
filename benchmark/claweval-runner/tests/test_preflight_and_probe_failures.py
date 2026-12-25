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

"""Regression tests for ClawEval preflight checks and model probe scripts.

Covers failure symptoms fixed across:
- ``ce_runner.preflight``: ANSI/indented doctor output, non-UTF-8 subprocess
  bytes under C locales, ``PermissionError``/``OSError`` execution failures,
  malformed ``task.yaml`` shapes, and host-escaping fixture paths.
- ``scripts/check_api_key.py``: malformed/directory/non-mapping YAML configs,
  non-string/whitespace credentials, invalid ``--timeout``/``--max-tokens``,
  empty ``choices`` gateway responses, and ASCII-locale stdout output.
- ``scripts/check_judge_multimodal.py``: text-only refusal phrases that omit
  ``NO_IMAGE``, structured list content, empty ``choices``, ``judge: null``
  and invalid YAML configs, and ASCII-locale CLI output.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from ce_runner import preflight  # noqa: E402


def _load_script_module(name: str, filename: str):
    path = SCRIPTS_DIR / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def api_key_mod():
    return _load_script_module("ce_test_check_api_key_mod", "check_api_key.py")


@pytest.fixture(scope="module")
def multimodal_mod():
    return _load_script_module("ce_test_check_judge_multimodal_mod", "check_judge_multimodal.py")


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _write_yaml(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _ascii_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    env["PYTHONUTF8"] = "0"
    env["PYTHONCOERCECLOCALE"] = "0"
    return env


# ---------------------------------------------------------------------------
# ce_runner.preflight: openclaw plugins & docker checks
# ---------------------------------------------------------------------------


class TestPreflightSubprocessFailures:
    def test_openclaw_detects_ansi_colored_and_indented_plugin_errors(self):
        out = (
            "\x1b[1;31mPlugin errors:\x1b[0m\n"
            "  \x1b[31m- alpha [load]: missing package exports\x1b[0m\r\n"
            "\t- beta [init]: failed to initialize runtime\r\n"
        )
        with patch.object(preflight.subprocess, "run", return_value=_completed(stdout=out)) as m:
            errs = preflight.check_openclaw_plugins()
        assert errs == [
            "plugin 'alpha' failed to load: missing package exports",
            "plugin 'beta' failed to init: failed to initialize runtime",
        ]
        kwargs = m.call_args.kwargs
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"

    def test_openclaw_detects_ansi_wrapped_fatal_marker_without_plugin_line(self):
        err = "\x1b[31mFailed to start CLI:\x1b[0m syntax error in bundle\r\n"
        with patch.object(preflight.subprocess, "run", return_value=_completed(stderr=err, returncode=1)):
            errs = preflight.check_openclaw_plugins()
        assert errs == ["openclaw reported 'Failed to start CLI'"]

    def test_openclaw_ignores_osc_sequences_and_keeps_healthy_nonzero_exit_ok(self):
        out = "\x1b]0;openclaw doctor\x07\x1b[32m✓ All plugins loaded cleanly\x1b[0m\r\n"
        with patch.object(preflight.subprocess, "run", return_value=_completed(stdout=out, returncode=1)):
            assert preflight.check_openclaw_plugins() == []

    def test_openclaw_permission_error_returns_actionable_error(self):
        with patch.object(preflight.subprocess, "run", side_effect=PermissionError("Permission denied")):
            errs = preflight.check_openclaw_plugins()
        assert len(errs) == 1
        assert "failed to execute 'openclaw plugins doctor'" in errs[0]
        assert "Permission denied" in errs[0]

    def test_docker_uses_utf8_replace_and_strips_ansi_from_tail(self):
        err = (
            "\x1b[33mClient: Docker Engine\x1b[0m\r\n"
            "\r\n"
            "\x1b[31mERROR: permission denied while trying to connect\x1b[0m   \r\n"
            "   \r\n"
        )
        with patch.object(preflight.subprocess, "run", return_value=_completed(stderr=err, returncode=1)) as m:
            errs = preflight.check_docker()
        assert errs == [
            "docker daemon not reachable: ERROR: permission denied while trying to connect"
        ]
        kwargs = m.call_args.kwargs
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"

    def test_docker_empty_output_nonzero_exit_reports_exit_code(self):
        with patch.object(preflight.subprocess, "run", return_value=_completed(stdout="  \n", stderr="", returncode=126)):
            errs = preflight.check_docker()
        assert errs == ["docker daemon not reachable: exit code 126"]

    def test_docker_oserror_returns_actionable_error(self):
        with patch.object(preflight.subprocess, "run", side_effect=PermissionError("EACCES")):
            errs = preflight.check_docker()
        assert len(errs) == 1
        assert "failed to execute 'docker info'" in errs[0]
        assert "EACCES" in errs[0]

    @pytest.mark.skipif(os.name == "nt", reason="POSIX shell shim test for C locale & EACCES")
    def test_real_subprocess_under_ascii_locale_handles_non_utf8_and_non_executable_shim(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        openclaw_bin = bin_dir / "openclaw"
        openclaw_bin.write_bytes(
            b"#!/bin/sh\n"
            b"printf '\\033[31m  - broken [load]: \\xff\\xfe bad utf8 \\xe2\\x9c\\x97\\033[0m\\n'\n"
            b"exit 0\n"
        )
        openclaw_bin.chmod(0o755)

        docker_bin = bin_dir / "docker"
        docker_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        docker_bin.chmod(0o644)  # non-executable -> PermissionError

        code = (
            f"import json, sys; sys.path.insert(0, {str(SRC_DIR)!r}); "
            "from ce_runner.preflight import check_openclaw_plugins, check_docker; "
            "print(json.dumps({'oc': check_openclaw_plugins(), 'dk': check_docker()}))"
        )
        env = _ascii_env()
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        res = subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=True,
        )
        payload = json.loads(res.stdout)
        assert len(payload["oc"]) == 1
        assert payload["oc"][0].startswith("plugin 'broken' failed to load:")
        assert len(payload["dk"]) == 1
        assert "failed to execute 'docker info'" in payload["dk"][0]


# ---------------------------------------------------------------------------
# ce_runner.preflight: find_missing_fixtures malformed YAML & path traversal
# ---------------------------------------------------------------------------


class TestFindMissingFixturesEdgeCases:
    def test_empty_or_non_mapping_task_yaml_is_skipped_without_crash(self, tmp_path):
        td_empty = tmp_path / "tasks" / "T_EMPTY"
        _write_yaml(td_empty / "task.yaml", "")
        td_list = tmp_path / "tasks" / "T_LIST"
        _write_yaml(td_list / "task.yaml", "- item1\n- item2\n")
        td_scalar = tmp_path / "tasks" / "T_SCALAR"
        _write_yaml(td_scalar / "task.yaml", "just-a-string\n")

        assert preflight.find_missing_fixtures([str(td_empty), str(td_list), str(td_scalar)]) == {}

    def test_non_dict_environment_section_does_not_raise_attribute_error(self, tmp_path):
        td = tmp_path / "tasks" / "T_BAD_ENV"
        _write_yaml(td / "task.yaml", yaml.safe_dump({"task_id": "T_BAD_ENV", "environment": "docker"}))
        assert preflight.find_missing_fixtures([str(td)]) == {}

    def test_bare_string_sandbox_files_checked_as_single_path_not_characters(self, tmp_path):
        td = tmp_path / "tasks" / "T_STR"
        tyaml = _write_yaml(
            td / "task.yaml",
            yaml.safe_dump({"task_id": "T_STR", "sandbox_files": "fixtures/demo.csv"}),
        )
        assert preflight.find_missing_fixtures([str(td)]) == {str(tyaml): ["fixtures/demo.csv"]}

        (td / "fixtures").mkdir()
        (td / "fixtures" / "demo.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        assert preflight.find_missing_fixtures([str(td)]) == {}

    def test_non_string_and_blank_fixture_entries_reported_missing_without_type_error(self, tmp_path):
        td = tmp_path / "tasks" / "T_TYPES"
        tyaml = _write_yaml(
            td / "task.yaml",
            yaml.safe_dump({
                "task_id": "T_TYPES",
                "sandbox_files": ["fixtures/ok.txt", None, 42, {"src": "x"}, "   "],
            }),
        )
        (td / "fixtures").mkdir()
        (td / "fixtures" / "ok.txt").write_text("ok", encoding="utf-8")

        result = preflight.find_missing_fixtures([str(td)])
        assert result == {str(tyaml): ["None", "42", "{'src': 'x'}", "   "]}

    def test_absolute_path_cannot_bypass_missing_fixture_check(self, tmp_path):
        outside = tmp_path / "outside_secret.txt"
        outside.write_text("host-file", encoding="utf-8")

        project = tmp_path / "project"
        td = project / "tasks" / "T_ABS"
        tyaml = _write_yaml(
            td / "task.yaml",
            yaml.safe_dump({"task_id": "T_ABS", "sandbox_files": [str(outside.resolve())]}),
        )
        result = preflight.find_missing_fixtures([str(td)])
        assert result == {str(tyaml): [str(outside.resolve())]}

    def test_parent_traversal_escaping_project_root_is_rejected_even_when_target_exists(self, tmp_path):
        outside = tmp_path / "outside.bin"
        outside.write_bytes(b"secret")

        project = tmp_path / "project"
        td = project / "tasks" / "T_ESC"
        rel_escape = "../../../outside.bin"
        tyaml = _write_yaml(
            td / "task.yaml",
            yaml.safe_dump({"task_id": "T_ESC", "sandbox_files": [rel_escape]}),
        )
        # Target physically exists at (td / rel_escape), yet escapes project root.
        assert (td / rel_escape).exists()
        assert preflight.find_missing_fixtures([str(td)]) == {str(tyaml): [rel_escape]}

    def test_sibling_relative_path_staying_within_project_root_still_resolves(self, tmp_path):
        project = tmp_path / "project"
        shared = project / "tasks" / "shared"
        shared.mkdir(parents=True)
        (shared / "asset.bin").write_bytes(b"\x01")

        td = project / "tasks" / "T_SIB"
        _write_yaml(
            td / "task.yaml",
            yaml.safe_dump({"task_id": "T_SIB", "sandbox_files": ["../shared/asset.bin"]}),
        )
        assert preflight.find_missing_fixtures([str(td)]) == {}

    def test_non_list_non_str_sandbox_files_reported_without_crash(self, tmp_path):
        td = tmp_path / "tasks" / "T_INT_FIELD"
        tyaml = _write_yaml(
            td / "task.yaml",
            yaml.safe_dump({"task_id": "T_INT_FIELD", "sandbox_files": 999}),
        )
        assert preflight.find_missing_fixtures([str(td)]) == {str(tyaml): ["999"]}

    def test_legacy_environment_fixtures_rejects_escape_and_accepts_bare_string(self, tmp_path):
        outside = tmp_path / "secret.mp4"
        outside.write_bytes(b"video")

        project = tmp_path / "project"
        td_esc = project / "tasks" / "T_ENV_ESC"
        ty_esc = _write_yaml(
            td_esc / "task.yaml",
            yaml.safe_dump({"task_id": "T_ENV_ESC", "environment": {"fixtures": ["../../../secret.mp4"]}}),
        )
        assert preflight.find_missing_fixtures([str(td_esc)]) == {str(ty_esc): ["../../../secret.mp4"]}

        td_str = project / "tasks" / "T_ENV_STR"
        _write_yaml(
            td_str / "task.yaml",
            yaml.safe_dump({"task_id": "T_ENV_STR", "environment": {"fixtures": "fixtures/clip.mp4"}}),
        )
        (td_str / "fixtures").mkdir()
        (td_str / "fixtures" / "clip.mp4").write_bytes(b"mp4")
        assert preflight.find_missing_fixtures([str(td_str)]) == {}

    def test_exists_oserror_treated_as_missing_instead_of_crashing(self, tmp_path):
        td = tmp_path / "tasks" / "T_OSERR"
        tyaml = _write_yaml(
            td / "task.yaml",
            yaml.safe_dump({"task_id": "T_OSERR", "sandbox_files": ["fixtures/data.bin"]}),
        )
        with patch.object(Path, "is_file", side_effect=OSError("ELOOP")):
            assert preflight.find_missing_fixtures([str(td)]) == {str(tyaml): ["fixtures/data.bin"]}


# ---------------------------------------------------------------------------
# scripts/check_api_key.py: config validation, CLI args, empty choices, locale
# ---------------------------------------------------------------------------


class TestCheckApiKeyFailures:
    def test_malformed_yaml_returns_exit_2_without_traceback(self, api_key_mod, tmp_path, capsys):
        cfg = _write_yaml(tmp_path / "bad.yaml", "model: [unterminated\n")
        rc = api_key_mod.main(["--config", str(cfg)])
        assert rc == 2
        assert "invalid config" in capsys.readouterr().err

    def test_directory_config_returns_exit_2(self, api_key_mod, tmp_path, capsys):
        cfg_dir = tmp_path / "config_dir"
        cfg_dir.mkdir()
        rc = api_key_mod.main(["--config", str(cfg_dir)])
        assert rc == 2
        assert "directory" in capsys.readouterr().err.lower()

    def test_non_mapping_yaml_root_returns_exit_2(self, api_key_mod, tmp_path, capsys):
        cfg = _write_yaml(tmp_path / "list.yaml", "- model\n- judge\n")
        rc = api_key_mod.main(["--config", str(cfg)])
        assert rc == 2
        assert "YAML mapping" in capsys.readouterr().err

    def test_non_mapping_role_section_returns_exit_2(self, api_key_mod, tmp_path, capsys):
        cfg = _write_yaml(tmp_path / "bad_role.yaml", "model: qwen3\n")
        rc = api_key_mod.main(["--config", str(cfg)])
        assert rc == 2
        assert "section 'model' must be a mapping" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "yaml_text,expected_field",
        [
            ("model:\n  api_key: 123456\n  base_url: https://a/v1\n  model_id: m1\n", "api_key"),
            ("model:\n  api_key: sk-ok\n  base_url: [https://a/v1]\n  model_id: m1\n", "base_url"),
            ("model:\n  api_key: sk-ok\n  base_url: https://a/v1\n  model_id: [m1]\n", "model_id"),
            ("judge:\n  api_key: true\n  base_url: https://a/v1\n  model_id: j1\n", "api_key"),
        ],
    )
    def test_non_string_yaml_credential_fields_return_exit_2(
        self, api_key_mod, tmp_path, capsys, yaml_text, expected_field
    ):
        cfg = _write_yaml(tmp_path / "bad_types.yaml", yaml_text)
        rc = api_key_mod.main(["--config", str(cfg)])
        assert rc == 2
        err = capsys.readouterr().err
        assert expected_field in err
        assert "must be a string" in err

    def test_whitespace_only_yaml_fields_are_skipped_and_valid_fields_trimmed(self, api_key_mod, tmp_path):
        cfg = _write_yaml(
            tmp_path / "ws.yaml",
            "model:\n"
            "  api_key: '   '\n"
            "  base_url: https://a/v1\n"
            "  model_id: m1\n"
            "judge:\n"
            "  api_key: '  sk-judge-123456789  '\n"
            "  base_url: ' https://b/v1 '\n"
            "  model_id: '  qwen-vl  '\n",
        )
        targets = api_key_mod.collect_targets_from_config(cfg)
        assert targets == [{
            "role": "judge",
            "api_key": "sk-judge-123456789",
            "base_url": "https://b/v1",
            "model_id": "qwen-vl",
        }]

    def test_mask_handles_non_string_and_whitespace_defensively(self, api_key_mod):
        assert api_key_mod._mask(None) == "<empty>"
        assert api_key_mod._mask("   ") == "<empty>"
        assert api_key_mod._mask(12345) == "***"
        assert api_key_mod._mask("  sk-1234567890abcd  ") == "sk-1...abcd"

    @pytest.mark.parametrize(
        "argv",
        [
            ["--api-key", "   ", "--base-url", "https://a/v1", "--model-id", "m1"],
            ["--api-key", "sk-ok", "--base-url", "   ", "--model-id", "m1"],
            ["--api-key", "sk-ok", "--base-url", "https://a/v1", "--model-id", "   "],
            ["--api-key", "sk-ok", "--base-url", "https://a/v1", "--model-id", "m1", "--timeout", "0"],
            ["--api-key", "sk-ok", "--base-url", "https://a/v1", "--model-id", "m1", "--timeout", "-2"],
            ["--api-key", "sk-ok", "--base-url", "https://a/v1", "--model-id", "m1", "--timeout", "nan"],
            ["--api-key", "sk-ok", "--base-url", "https://a/v1", "--model-id", "m1", "--timeout", "inf"],
            ["--api-key", "sk-ok", "--base-url", "https://a/v1", "--model-id", "m1", "--max-tokens", "0"],
            ["--api-key", "sk-ok", "--base-url", "https://a/v1", "--model-id", "m1", "--max-tokens", "-3"],
        ],
    )
    def test_invalid_cli_arguments_return_exit_2(self, api_key_mod, capsys, argv):
        rc = api_key_mod.main(argv)
        assert rc == 2
        assert "Error:" in capsys.readouterr().err

    def test_test_one_handles_empty_choices_and_gateway_error_without_index_error(self, api_key_mod):
        target = {"role": "cli", "api_key": "sk-test", "base_url": "https://a/v1", "model_id": "m1"}

        def _run_with_resp(resp_obj):
            fake_client = MagicMock()
            fake_client.chat.completions.create.return_value = resp_obj
            fake_openai = SimpleNamespace(OpenAI=MagicMock(return_value=fake_client))
            with patch.dict(sys.modules, {"openai": fake_openai}):
                return api_key_mod.test_one(target, timeout=5.0, max_tokens=5)

        empty_res = _run_with_resp(SimpleNamespace(choices=[]))
        assert empty_res["ok"] is False
        assert "empty choices" in empty_res["error"]

        gw_res = _run_with_resp(SimpleNamespace(choices=None, error={"message": "invalid key"}))
        assert gw_res["ok"] is False
        assert "gateway error" in gw_res["error"]

        no_msg_res = _run_with_resp(SimpleNamespace(choices=[SimpleNamespace(message=None)]))
        assert no_msg_res["ok"] is False
        assert "missing message" in no_msg_res["error"]

        list_res = _run_with_resp(
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=[{"type": "text", "text": "pong"}]))])
        )
        assert list_res["ok"] is True
        assert list_res["reply"] == "pong"

    def test_test_one_reports_client_construction_error_without_raising(
        self, api_key_mod
    ):
        target = {
            "role": "model",
            "api_key": "sk-test",
            "base_url": "https://a/v1",
            "model_id": "m1",
        }
        fake_openai = SimpleNamespace(
            OpenAI=MagicMock(side_effect=ValueError("Invalid port"))
        )
        with patch.dict(sys.modules, {"openai": fake_openai}):
            result = api_key_mod.test_one(target, timeout=5.0, max_tokens=5)

        assert result["ok"] is False
        assert result["error"] == "ValueError: Invalid port"
        assert result["latency_ms"] >= 0
        assert result["reply"] == ""

    def test_main_continues_after_client_construction_error(
        self, api_key_mod, tmp_path, capsys
    ):
        cfg = _write_yaml(
            tmp_path / "config.yaml",
            "model:\n  api_key: sk-bad\n  base_url: https://bad.invalid:bad/v1\n  model_id: m1\n"
            "judge:\n  api_key: sk-good\n  base_url: https://good.invalid/v1\n  model_id: j1\n",
        )
        good_client = MagicMock()
        good_client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="pong"))]
        )

        def make_client(**kwargs):
            if "bad.invalid" in kwargs["base_url"]:
                raise ValueError("Invalid port: 'bad'")
            return good_client

        fake_openai = SimpleNamespace(OpenAI=make_client)
        with patch.dict(sys.modules, {"openai": fake_openai}):
            rc = api_key_mod.main(["--config", str(cfg)])

        out = capsys.readouterr().out
        assert rc == 1
        assert "[model] m1" in out and "Invalid port: 'bad'" in out
        assert "[judge] j1" in out and "OK" in out
        assert "Summary: 1/2 passed" in out

    def test_ascii_stdout_does_not_crash_on_non_ascii_reply(self, api_key_mod, tmp_path):
        fake_site = tmp_path / "fake_site"
        fake_site.mkdir()
        (fake_site / "openai.py").write_text(
            "from types import SimpleNamespace\n"
            "class _Comp:\n"
            "    def create(self, **kw):\n"
            "        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='你好世界'))])\n"
            "class OpenAI:\n"
            "    def __init__(self, **kw): self.chat = SimpleNamespace(completions=_Comp())\n",
            encoding="utf-8",
        )
        env = _ascii_env()
        env["PYTHONPATH"] = f"{fake_site}{os.pathsep}{env.get('PYTHONPATH', '')}"
        res = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "check_api_key.py"),
             "--api-key", "sk-1234567890abcd", "--base-url", "https://example.invalid/v1", "--model-id", "m1"],
            env=env, capture_output=True, timeout=15,
        )
        assert res.returncode == 0 and b"Summary: 1/1 passed" in res.stdout

    def test_invalid_utf8_config_returns_exit_2_without_traceback(self, api_key_mod, tmp_path, capsys):
        cfg = tmp_path / "invalid_utf8.yaml"
        cfg.write_bytes(b"model:\n  api_key: \xff\xfe\n")
        assert api_key_mod.main(["--config", str(cfg)]) == 2
        assert "invalid config" in capsys.readouterr().err

    def test_cli_trims_whitespace_around_direct_credentials(self, api_key_mod):
        fake_result = {"ok": True, "error": "", "latency_ms": 3, "reply": "ok"}
        with patch.object(api_key_mod, "test_one", return_value=fake_result) as m:
            rc = api_key_mod.main([
                "--api-key", "  sk-trimmed  ", "--base-url", "  https://api.example/v1  ", "--model-id", "  qwen3  ",
            ])
        assert rc == 0
        assert m.call_args.args[0] == {
            "role": "cli", "api_key": "sk-trimmed", "base_url": "https://api.example/v1", "model_id": "qwen3",
        }

    def test_dedupe_merges_roles_after_trimming_yaml_whitespace(self, api_key_mod, tmp_path):
        cfg = _write_yaml(
            tmp_path / "dedupe_ws.yaml",
            "model:\n  api_key: ' sk-same '\n  base_url: 'https://a/v1 '\n  model_id: ' m1'\n"
            "judge:\n  api_key: sk-same\n  base_url: https://a/v1\n  model_id: m1\n",
        )
        deduped = api_key_mod.dedupe_targets(api_key_mod.collect_targets_from_config(cfg))
        assert len(deduped) == 1 and deduped[0]["role"] == "model+judge"

    def test_user_agent_model_partial_section_uses_judge_fallback(self, api_key_mod, tmp_path):
        cfg = _write_yaml(
            tmp_path / "ua_partial.yaml",
            "model:\n  api_key: sk-model\n  base_url: https://m/v1\n  model_id: m1\n"
            "judge:\n  api_key: sk-judge\n  base_url: https://j/v1\n  model_id: j1\n"
            "user_agent_model:\n  model_id: ua1\n",
        )
        targets = api_key_mod.collect_targets_from_config(cfg)
        assert targets[-1] == {
            "role": "user_agent_model",
            "api_key": "sk-judge",
            "base_url": "https://j/v1",
            "model_id": "ua1",
        }

    def test_user_agent_model_blank_fields_fall_back_to_judge_and_dedupe(
        self, api_key_mod, tmp_path
    ):
        cfg = _write_yaml(
            tmp_path / "ua_blank.yaml",
            "model:\n  api_key: sk-model\n  base_url: https://m/v1\n  model_id: m1\n"
            "judge:\n  api_key: sk-judge\n  base_url: https://j/v1\n  model_id: j1\n"
            "user_agent_model:\n  api_key: '   '\n  base_url: '  '\n  model_id: ''\n",
        )
        deduped = api_key_mod.dedupe_targets(api_key_mod.collect_targets_from_config(cfg))
        assert [t["role"] for t in deduped] == ["model", "judge+user_agent_model"]
        assert deduped[1]["api_key"] == "sk-judge"

    def test_user_agent_model_non_string_field_returns_exit_2(
        self, api_key_mod, tmp_path, capsys
    ):
        cfg = _write_yaml(
            tmp_path / "ua_bad_type.yaml",
            "judge:\n  api_key: sk-judge\n  base_url: https://j/v1\n  model_id: j1\n"
            "user_agent_model:\n  api_key: 12345\n  model_id: ua1\n",
        )
        assert api_key_mod.main(["--config", str(cfg)]) == 2
        err = capsys.readouterr().err
        assert "section 'user_agent_model' field 'api_key' must be a string" in err


# ---------------------------------------------------------------------------
# scripts/check_judge_multimodal.py: vision refusals, empty choices, YAML null
# ---------------------------------------------------------------------------


class TestCheckJudgeMultimodalFailures:
    @staticmethod
    def _factory_for_resp(resp):
        client = MagicMock()
        client.chat.completions.create.return_value = resp
        return lambda m, b, k: client

    @pytest.mark.parametrize(
        "refusal",
        [
            "Sorry, no image was provided in your message.",
            "I cannot see any image.",
            "I can't view images as I am a text-only assistant.",
            "As a text-only model, I am unable to see or inspect pictures.",
            "I don't see any image attached.",
            "I do not have access to the image you mentioned.",
            "Unable to process images in this mode.",
            "There is no picture attached.",
            "The image is not visible to me.",
            "NO IMAGE",
        ],
    )
    def test_text_only_refusal_phrases_return_false(self, multimodal_mod, refusal):
        resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=refusal))])
        assert multimodal_mod.check_multimodal("text-llm", "http://x", "k", self._factory_for_resp(resp)) is False

    @pytest.mark.parametrize(
        "content",
        [
            "red",
            "Crimson",
            "The image is bright red.",
            [{"type": "text", "text": "red"}],
            [{"type": "text", "text": "The color is"}, {"type": "text", "text": "red"}],
        ],
    )
    def test_valid_vision_responses_and_structured_parts_return_true(self, multimodal_mod, content):
        resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
        assert multimodal_mod.check_multimodal("vl-llm", "http://x", "k", self._factory_for_resp(resp)) is True

    def test_structured_list_refusal_returns_false(self, multimodal_mod):
        resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=[{"type": "text", "text": "I cannot see any image here."}]))]
        )
        assert multimodal_mod.check_multimodal("text-llm", "http://x", "k", self._factory_for_resp(resp)) is False

    @pytest.mark.parametrize("resp", [
        SimpleNamespace(choices=[]),
        SimpleNamespace(choices=None),
        SimpleNamespace(choices=[SimpleNamespace(message=None)]),
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=12345))]),
    ])
    def test_empty_or_malformed_choices_return_false_without_crash(self, multimodal_mod, resp):
        assert multimodal_mod.check_multimodal("vl-llm", "http://x", "k", self._factory_for_resp(resp)) is False

    def test_yaml_with_null_judge_section_exits_cleanly_without_attribute_error(self, multimodal_mod, tmp_path, capsys):
        cfg = _write_yaml(tmp_path / "null_judge.yaml", "judge:\n  # commented out\n")
        with pytest.raises(SystemExit) as exc_info:
            multimodal_mod.main(["--config", str(cfg)])
        assert exc_info.value.code == 1 and "[ERROR] Judge model not specified." in capsys.readouterr().out

    def test_yaml_with_whitespace_credentials_rejected_cleanly(self, multimodal_mod, tmp_path, capsys):
        cfg = _write_yaml(tmp_path / "ws_judge.yaml", "judge:\n  model_id: '  qwen-vl  '\n  api_key: '   '\n")
        with pytest.raises(SystemExit) as exc_info:
            multimodal_mod.main(["--config", str(cfg)])
        assert exc_info.value.code == 1 and "[ERROR] API key not specified." in capsys.readouterr().out

    @pytest.mark.parametrize("filename,content,expected_substr", [
        ("bad.yaml", "judge: [broken\n", "Failed to load config"),
        ("list.yaml", "- item\n", "root must be a YAML mapping"),
        ("bad_judge.yaml", "judge: not-a-mapping\n", "Invalid 'judge' section"),
        ("bad_type.yaml", "judge:\n  model_id: 123\n  api_key: sk-x\n", "Invalid 'judge.model_id'"),
    ])
    def test_invalid_yaml_configs_exit_1_with_error_message(
        self, multimodal_mod, tmp_path, capsys, filename, content, expected_substr
    ):
        cfg = _write_yaml(tmp_path / filename, content)
        with pytest.raises(SystemExit) as exc_info:
            multimodal_mod.main(["--config", str(cfg)])
        assert exc_info.value.code == 1 and expected_substr in capsys.readouterr().out

    def test_missing_or_directory_config_exits_1_with_error_message(self, multimodal_mod, tmp_path, capsys):
        with pytest.raises(SystemExit) as exc_missing:
            multimodal_mod.main(["--config", str(tmp_path / "nope.yaml")])
        assert exc_missing.value.code == 1 and "Failed to load config" in capsys.readouterr().out

        cfg_dir = tmp_path / "dir_cfg"
        cfg_dir.mkdir()
        with pytest.raises(SystemExit) as exc_dir:
            multimodal_mod.main(["--config", str(cfg_dir)])
        assert exc_dir.value.code == 1 and "directory" in capsys.readouterr().out.lower()

    def test_cli_subprocess_under_ascii_locale_handles_utf8_config_path_and_error(self, tmp_path):
        cfg = _write_yaml(tmp_path / "配置.yaml", "judge:\n")
        res = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "check_judge_multimodal.py"), "--config", str(cfg)],
            env=_ascii_env(), capture_output=True, timeout=15,
        )
        out = res.stdout + res.stderr
        assert res.returncode == 1 and b"[ERROR] Judge model not specified." in out and b"Traceback" not in out

    def test_invalid_utf8_config_exits_1_without_traceback(self, multimodal_mod, tmp_path, capsys):
        cfg = tmp_path / "bad_utf8.yaml"
        cfg.write_bytes(b"judge:\n  model_id: \xff\xfe\n")
        with pytest.raises(SystemExit) as exc_info:
            multimodal_mod.main(["--config", str(cfg)])
        assert exc_info.value.code == 1 and "Failed to load config" in capsys.readouterr().out

    def test_main_config_cli_overrides_and_pass_fail_exit_codes(self, multimodal_mod, tmp_path, capsys):
        cfg = _write_yaml(
            tmp_path / "ok.yaml",
            "judge:\n  model_id: ' qwen-vl '\n  base_url: ' https://b/v1 '\n  api_key: ' sk-cfg '\n",
        )
        with patch.object(multimodal_mod, "check_multimodal", return_value=True) as m_pass:
            with pytest.raises(SystemExit) as exc_pass:
                multimodal_mod.main(["--config", str(cfg), "--api-key", "  sk-override  "])
        assert exc_pass.value.code == 0 and m_pass.call_args.args == ("qwen-vl", "https://b/v1", "sk-override")
        assert "PASS:" in capsys.readouterr().out

        with patch.object(multimodal_mod, "check_multimodal", return_value=False):
            with pytest.raises(SystemExit) as exc_fail:
                multimodal_mod.main(["--config", str(cfg)])
        assert exc_fail.value.code == 1 and "FAIL:" in capsys.readouterr().out

    def test_env_whitespace_credentials_rejected_and_default_base_url_used(
        self, multimodal_mod, monkeypatch, capsys
    ):
        monkeypatch.setenv("JUDGE_MODEL_ID", "   ")
        monkeypatch.setenv("JUDGE_API_KEY", "sk-env")
        monkeypatch.setenv("JUDGE_BASE_URL", "   ")
        with pytest.raises(SystemExit) as exc_blank:
            multimodal_mod.main([])
        assert exc_blank.value.code == 1 and "[ERROR] Judge model not specified." in capsys.readouterr().out

        monkeypatch.setenv("JUDGE_MODEL_ID", "  qwen-vl-max  ")
        with patch.object(multimodal_mod, "check_multimodal", return_value=True) as m_env:
            with pytest.raises(SystemExit) as exc_ok:
                multimodal_mod.main([])
        assert exc_ok.value.code == 0
        assert m_env.call_args.args == (
            "qwen-vl-max", "https://dashscope.aliyuncs.com/compatible-mode/v1", "sk-env",
        )
