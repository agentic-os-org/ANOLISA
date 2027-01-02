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

"""Tests for scripts/check_api_key.py."""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_api_key.py"


@pytest.fixture(scope="module")
def script_mod():
    spec = importlib.util.spec_from_file_location("test_api_key_script", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["test_api_key_script"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_collect_targets_reads_three_roles(script_mod, tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "model:\n"
        "  api_key: k1\n"
        "  base_url: https://a/v1\n"
        "  model_id: m1\n"
        "judge:\n"
        "  api_key: k2\n"
        "  base_url: https://b/v1\n"
        "  model_id: m2\n"
        "user_agent_model:\n"
        "  api_key: k1\n"
        "  base_url: https://a/v1\n"
        "  model_id: m1\n"
    )
    targets = script_mod.collect_targets_from_config(cfg)
    assert [t["role"] for t in targets] == ["model", "judge", "user_agent_model"]


def test_collect_targets_skips_incomplete_role(script_mod, tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "model:\n"
        "  api_key: k1\n"
        "  base_url: https://a/v1\n"
        "  model_id: m1\n"
        "judge:\n"
        "  api_key: k2\n"
    )
    targets = script_mod.collect_targets_from_config(cfg)
    assert [t["role"] for t in targets] == ["model"]


def test_collect_targets_resolves_partial_user_agent_model_from_judge(script_mod, tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "model:\n  api_key: k1\n  base_url: https://a/v1\n  model_id: m1\n"
        "judge:\n  api_key: k2\n  base_url: https://b/v1\n  model_id: m2\n"
        "user_agent_model:\n  model_id: ua-model\n"
    )
    targets = script_mod.collect_targets_from_config(cfg)
    assert [t["role"] for t in targets] == ["model", "judge", "user_agent_model"]
    assert targets[2] == {
        "role": "user_agent_model",
        "api_key": "k2",
        "base_url": "https://b/v1",
        "model_id": "ua-model",
    }


def test_collect_targets_user_agent_model_blank_fields_fall_back_per_field(script_mod, tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "judge:\n  api_key: k2\n  base_url: https://b/v1\n  model_id: m2\n"
        "user_agent_model:\n"
        "  api_key: '   '\n"
        "  base_url: https://ua/v1\n"
        "  model_id: '  '\n"
    )
    targets = script_mod.collect_targets_from_config(cfg)
    assert [t["role"] for t in targets] == ["judge", "user_agent_model"]
    assert targets[1] == {
        "role": "user_agent_model",
        "api_key": "k2",
        "base_url": "https://ua/v1",
        "model_id": "m2",
    }


def test_collect_targets_skips_partial_user_agent_model_without_judge_fallback(script_mod, tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "model:\n  api_key: k1\n  base_url: https://a/v1\n  model_id: m1\n"
        "judge:\n  api_key: k2\n"
        "user_agent_model:\n  model_id: ua-model\n"
    )
    targets = script_mod.collect_targets_from_config(cfg)
    assert [t["role"] for t in targets] == ["model"]


def test_collect_targets_empty_user_agent_model_falls_back_to_judge(script_mod, tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "judge:\n  api_key: k2\n  base_url: https://b/v1\n  model_id: m2\n"
        "user_agent_model: {}\n"
    )
    targets = script_mod.collect_targets_from_config(cfg)
    assert [t["role"] for t in targets] == ["judge", "user_agent_model"]
    assert targets[1] == {
        "role": "user_agent_model",
        "api_key": "k2",
        "base_url": "https://b/v1",
        "model_id": "m2",
    }
    deduped = script_mod.dedupe_targets(targets)
    assert len(deduped) == 1
    assert deduped[0]["role"] == "judge+user_agent_model"


def test_dedupe_merges_roles(script_mod):
    raw = [
        {"role": "model", "api_key": "k", "base_url": "u", "model_id": "m"},
        {"role": "judge", "api_key": "k", "base_url": "u", "model_id": "m"},
        {"role": "user_agent_model", "api_key": "k2", "base_url": "u", "model_id": "m"},
    ]
    deduped = script_mod.dedupe_targets(raw)
    assert len(deduped) == 2
    assert deduped[0]["role"] == "model+judge"
    assert deduped[1]["role"] == "user_agent_model"


def test_mask_short_and_long(script_mod):
    assert script_mod._mask("") == "<empty>"
    assert script_mod._mask("short") == "***"
    assert script_mod._mask("sk-1234567890abcd") == "sk-1...abcd"


def test_main_cli_requires_base_url_and_model_id(script_mod, capsys):
    rc = script_mod.main(["--api-key", "sk-x"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "--base-url" in err and "--model-id" in err


def test_main_config_missing_returns_2(script_mod, tmp_path, capsys):
    rc = script_mod.main(["--config", str(tmp_path / "missing.yaml")])
    assert rc == 2
    assert "config not found" in capsys.readouterr().err


def test_main_runs_with_cli_target_success(script_mod, capsys):
    fake_result = {"ok": True, "error": "", "latency_ms": 12, "reply": "pong"}
    with patch.object(script_mod, "test_one", return_value=fake_result) as m:
        rc = script_mod.main([
            "--api-key", "sk-x",
            "--base-url", "https://a/v1",
            "--model-id", "m1",
        ])
    assert rc == 0
    assert m.call_count == 1
    out = capsys.readouterr().out
    assert "1/1 passed" in out


def test_main_dedupes_yaml_roles_by_default(script_mod, tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "model:\n  api_key: k\n  base_url: u\n  model_id: m\n"
        "judge:\n  api_key: k\n  base_url: u\n  model_id: m\n"
        "user_agent_model:\n  api_key: k\n  base_url: u\n  model_id: m\n"
    )
    fake_result = {"ok": True, "error": "", "latency_ms": 1, "reply": "x"}
    with patch.object(script_mod, "test_one", return_value=fake_result) as m:
        rc = script_mod.main(["--config", str(cfg)])
    assert rc == 0
    assert m.call_count == 1


def test_main_no_dedupe_runs_each_role(script_mod, tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "model:\n  api_key: k\n  base_url: u\n  model_id: m\n"
        "judge:\n  api_key: k\n  base_url: u\n  model_id: m\n"
        "user_agent_model:\n  api_key: k\n  base_url: u\n  model_id: m\n"
    )
    fake_result = {"ok": True, "error": "", "latency_ms": 1, "reply": "x"}
    with patch.object(script_mod, "test_one", return_value=fake_result) as m:
        rc = script_mod.main(["--config", str(cfg), "--no-dedupe"])
    assert rc == 0
    assert m.call_count == 3


def test_main_probes_resolved_partial_user_agent_model(script_mod, tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "model:\n  api_key: k-model\n  base_url: https://model/v1\n  model_id: model-a\n"
        "judge:\n  api_key: k-judge\n  base_url: https://judge/v1\n  model_id: judge-a\n"
        "user_agent_model:\n  model_id: ua-model\n"
    )
    fake_result = {"ok": True, "error": "", "latency_ms": 1, "reply": "pong"}
    with patch.object(script_mod, "test_one", return_value=fake_result) as mock_test:
        rc = script_mod.main(["--config", str(cfg)])
    assert rc == 0
    probed = [call.args[0] for call in mock_test.call_args_list]
    assert [t["role"] for t in probed] == ["model", "judge", "user_agent_model"]
    assert probed[2] == {
        "role": "user_agent_model",
        "api_key": "k-judge",
        "base_url": "https://judge/v1",
        "model_id": "ua-model",
    }


def test_main_returns_1_on_failure(script_mod):
    fake_result = {"ok": False, "error": "AuthError: bad key", "latency_ms": 5, "reply": ""}
    with patch.object(script_mod, "test_one", return_value=fake_result):
        rc = script_mod.main([
            "--api-key", "sk-x",
            "--base-url", "https://a/v1",
            "--model-id", "m1",
        ])
    assert rc == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["--base-url", "https://staging.example/v1"],
        ["--model-id", "qwen-max"],
        ["--base-url", "https://staging.example/v1", "--model-id", "qwen-max"],
        ["--base-url", "   "],
    ],
)
def test_main_partial_direct_flags_do_not_fallback_to_config(
    script_mod, tmp_path, capsys, monkeypatch, argv
):
    default_cfg = tmp_path / "config.yaml"
    default_cfg.write_text(
        "model:\n  api_key: sk-default\n  base_url: https://default/v1\n  model_id: m0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(script_mod, "DEFAULT_CONFIG", default_cfg)
    with patch.object(script_mod, "test_one") as mock_test:
        rc = script_mod.main(argv)
    assert rc == 2
    assert "--api-key" in capsys.readouterr().err
    mock_test.assert_not_called()


@pytest.mark.parametrize(
    "bad_cfg,expected",
    [("", "must not be empty"), ("   ", "must not be empty"), ("bad\x00cfg.yaml", "NUL")],
)
def test_main_rejects_blank_or_nul_config_without_probing(
    script_mod, capsys, bad_cfg, expected
):
    with patch.object(script_mod, "test_one") as mock_test:
        rc = script_mod.main(["--config", bad_cfg])
    assert rc == 2
    assert expected in capsys.readouterr().err
    mock_test.assert_not_called()


def test_main_config_expands_tilde_and_preserves_spaces(script_mod, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    cfg = tmp_path / "my configs" / "probe config.yaml"
    cfg.parent.mkdir()
    cfg.write_text(
        "model:\n  api_key: sk-home\n  base_url: https://home/v1\n  model_id: m-home\n",
        encoding="utf-8",
    )
    fake_result = {"ok": True, "error": "", "latency_ms": 2, "reply": "pong"}
    with patch.object(script_mod, "test_one", return_value=fake_result) as mock_test:
        rc = script_mod.main(["--config", "~/my configs/probe config.yaml"])
    assert rc == 0
    assert mock_test.call_args.args[0]["model_id"] == "m-home"


@pytest.mark.parametrize("blank_home", ["", "   ", "\x85bad", None])
def test_main_rejects_tilde_config_when_home_unavailable_or_blank(
    script_mod, tmp_path, monkeypatch, capsys, blank_home
):
    for var in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
        if blank_home is None:
            monkeypatch.delenv(var, raising=False)
        else:
            monkeypatch.setenv(var, blank_home)
    if blank_home is None:
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: (_ for _ in ()).throw(RuntimeError("no home"))))
    (tmp_path / "config.yaml").write_text(
        "model:\n  api_key: sk-cwd\n  base_url: https://cwd/v1\n  model_id: m-cwd\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    with patch.object(script_mod, "test_one") as mock_test:
        rc = script_mod.main(["--config", "~/config.yaml"])
    assert rc == 2 and "home directory" in capsys.readouterr().err
    mock_test.assert_not_called()


def test_main_preserves_literal_dot_tilde_and_edge_spaces(
    script_mod, tmp_path, monkeypatch
):
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    (home_dir / "config.yaml").write_text(
        "model:\n  api_key: sk-home\n  base_url: https://home/v1\n  model_id: m-home\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    work = tmp_path / "work"
    literal = work / "~" / "config.yaml"
    literal.parent.mkdir(parents=True)
    literal.write_text(
        "model:\n  api_key: sk-lit\n  base_url: https://lit/v1\n  model_id: m-lit\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(work)
    fake_result = {"ok": True, "error": "", "latency_ms": 1, "reply": "pong"}
    with patch.object(script_mod, "test_one", return_value=fake_result) as mock_test:
        rc = script_mod.main(["--config", "./~/config.yaml"])
    assert rc == 0 and mock_test.call_args.args[0]["model_id"] == "m-lit"
    assert script_mod._expand_path("./~/config.yaml").is_absolute()
    assert script_mod._expand_path("  spaced.yaml  ") == Path("  spaced.yaml  ")


@pytest.mark.parametrize("bad_cfg", ["bad\ncfg.yaml", "bad\x1bcfg.yaml", "bad\x7fcfg.yaml", "bad\x85cfg.yaml"])
def test_main_rejects_control_chars_in_config_before_probing(script_mod, capsys, bad_cfg):
    with patch.object(script_mod, "test_one") as mock_test:
        rc = script_mod.main([
            "--config", bad_cfg, "--api-key", "sk-x", "--base-url", "https://a/v1", "--model-id", "m1",
        ])
    assert rc == 2 and "control characters" in capsys.readouterr().err
    mock_test.assert_not_called()


def test_main_rejects_trailing_sep_dir_and_nondir_ancestor_before_probing(
    script_mod, tmp_path, capsys
):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("model:\n  api_key: sk-x\n  base_url: https://a/v1\n  model_id: m1\n", encoding="utf-8")
    for bad_cfg, expected in ((f"{cfg}/", "directory"), (str(tmp_path), "directory"), (str(cfg / "nested.yaml"), "non-directory ancestor")):
        with patch.object(script_mod, "test_one") as mock_test:
            rc = script_mod.main([
                "--config", bad_cfg, "--api-key", "sk-x", "--base-url", "https://a/v1", "--model-id", "m1",
            ])
        assert rc == 2 and expected in capsys.readouterr().err
        mock_test.assert_not_called()


def test_main_trailing_backslash_uses_platform_separators(
    script_mod, tmp_path, monkeypatch, capsys
):
    yaml_body = (
        "model:\n  api_key: sk-bs\n  base_url: https://bs/v1\n  model_id: m-bs\n"
    )
    if os.name == "nt":
        posix_cfg = tmp_path / "config.json"
        raw_backslash = f"{posix_cfg}\\"
    else:
        posix_cfg = tmp_path / "config.json\\"
        raw_backslash = str(posix_cfg)
    posix_cfg.write_text(yaml_body, encoding="utf-8")
    win_cfg = tmp_path / "win_config.json"
    win_cfg.write_text(yaml_body, encoding="utf-8")

    monkeypatch.setattr(os, "sep", "/")
    monkeypatch.setattr(os, "altsep", None)
    fake_result = {"ok": True, "error": "", "latency_ms": 1, "reply": "pong"}
    with patch.object(script_mod, "test_one", return_value=fake_result) as mock_test:
        rc = script_mod.main(["--config", raw_backslash])
    assert rc == 0 and mock_test.call_args.args[0]["model_id"] == "m-bs"

    with patch.object(script_mod, "test_one") as mock_test:
        rc = script_mod.main(["--config", f"{posix_cfg}/"])
    assert rc == 2 and "directory" in capsys.readouterr().err
    mock_test.assert_not_called()

    monkeypatch.setattr(os, "sep", "\\")
    monkeypatch.setattr(os, "altsep", "/")
    for bad_cfg in (f"{win_cfg}/", f"{win_cfg}\\"):
        with patch.object(script_mod, "test_one") as mock_test:
            rc = script_mod.main(["--config", bad_cfg])
        assert rc == 2 and "directory" in capsys.readouterr().err
        mock_test.assert_not_called()


def test_mask_redacts_short_keys_up_to_12_chars(script_mod):
    assert script_mod._mask("123456789") == "***"
    assert script_mod._mask("123456789012") == "***"
    assert script_mod._mask("sk-1234567890abcd") == "sk-1...abcd"


def test_run_redacts_embedded_url_credentials(script_mod, capsys):
    targets = [{
        "role": "model",
        "api_key": "sk-1234567890abcd",
        "base_url": "https://alice:s3cr3t@api.example.com:8443/v1",
        "model_id": "m1",
    }]
    fake_result = {"ok": True, "error": "", "latency_ms": 1, "reply": "pong"}
    with patch.object(script_mod, "test_one", return_value=fake_result):
        rc = script_mod.run(targets, timeout=5.0, max_tokens=8)
    assert rc == 0
    out = capsys.readouterr().out
    assert "alice" not in out
    assert "s3cr3t" not in out
    assert "https://***@api.example.com:8443/v1" in out


def test_run_fails_closed_when_url_parsing_fails(script_mod, capsys):
    malformed = "https://alice:s3cr3t@[bad/v1"
    assert script_mod._redact_url(malformed) == "<invalid-url>"
    targets = [{
        "role": "model",
        "api_key": "sk-1234567890abcd",
        "base_url": malformed,
        "model_id": "m1",
    }]
    fake_result = {"ok": False, "error": "ValueError: invalid URL", "latency_ms": 1, "reply": ""}
    with patch.object(script_mod, "test_one", return_value=fake_result):
        rc = script_mod.run(targets, timeout=5.0, max_tokens=8)
    assert rc == 1
    out = capsys.readouterr().out
    assert "alice" not in out
    assert "s3cr3t" not in out
    assert "<invalid-url>" in out


def test_test_one_disables_openai_sdk_retries(script_mod):
    import types
    from unittest.mock import MagicMock

    captured = {}

    class FakeOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            resp = MagicMock()
            resp.choices = [MagicMock(message=MagicMock(content="pong"))]
            self.chat = MagicMock()
            self.chat.completions.create.return_value = resp

    fake_openai = types.ModuleType("openai")
    fake_openai.OpenAI = FakeOpenAI
    target = {
        "role": "model",
        "api_key": "sk-1234567890abcd",
        "base_url": "https://api.example.com/v1",
        "model_id": "m1",
    }
    with patch.dict(sys.modules, {"openai": fake_openai}):
        res = script_mod.test_one(target, timeout=7.5, max_tokens=4)
    assert res["ok"] is True
    assert captured["timeout"] == 7.5
    assert captured["max_retries"] == 0
