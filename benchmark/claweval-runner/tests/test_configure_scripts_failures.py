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

"""Regression tests for configure_model.py and configure_openclaw.py failure modes."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
CONFIGURE_MODEL_SCRIPT = SCRIPTS_DIR / "configure_model.py"
CONFIGURE_OPENCLAW_SCRIPT = SCRIPTS_DIR / "configure_openclaw.py"


def _load_script(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_script(
    script: Path,
    *args: str,
    env_overrides: dict[str, str] | None = None,
    stdin_text: str = "",
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, str(script), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=cwd,
        timeout=30,
    )


# ---------------------------------------------------------------------------
# configure_model.py regression tests
# ---------------------------------------------------------------------------


def test_configure_model_load_yaml_rejects_malformed_non_mapping_and_directory(tmp_path: Path) -> None:
    module = _load_script("configure_model_err", CONFIGURE_MODEL_SCRIPT)

    missing = tmp_path / "missing.yaml"
    assert module.load_yaml(missing) == {}

    empty_file = tmp_path / "empty.yaml"
    empty_file.write_text("# comment only\n", encoding="utf-8")
    assert module.load_yaml(empty_file) == {}

    list_yaml = tmp_path / "list.yaml"
    list_yaml.write_text("- item1\n- item2\n", encoding="utf-8")
    with pytest.raises(module.ConfigFileError, match="Expected YAML mapping"):
        module.load_yaml(list_yaml)

    scalar_yaml = tmp_path / "scalar.yaml"
    scalar_yaml.write_text("just-a-string\n", encoding="utf-8")
    with pytest.raises(module.ConfigFileError, match="Expected YAML mapping"):
        module.load_yaml(scalar_yaml)

    broken_yaml = tmp_path / "broken.yaml"
    broken_yaml.write_text("model:\n  api_key: [unclosed\n", encoding="utf-8")
    with pytest.raises(module.ConfigFileError, match="Failed to read YAML config"):
        module.load_yaml(broken_yaml)

    bad_utf8 = tmp_path / "bad_utf8.yaml"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x80")
    with pytest.raises(module.ConfigFileError, match="Failed to read YAML config"):
        module.load_yaml(bad_utf8)

    dir_path = tmp_path / "config_dir"
    dir_path.mkdir()
    with pytest.raises(module.ConfigFileError, match="is a directory"):
        module.load_yaml(dir_path)


def test_configure_model_save_yaml_atomic_preserves_original_on_write_and_replace_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script("configure_model_atomic", CONFIGURE_MODEL_SCRIPT)
    config_path = tmp_path / "config.yaml"
    original = b"model:\n  api_key: keep-original\n"
    config_path.write_bytes(original)

    def fail_dump(data, stream, **kwargs):
        stream.write("model:\n  partial:")
        raise OSError("disk full")

    with monkeypatch.context() as mp:
        mp.setattr(module.yaml, "dump", fail_dump)
        with pytest.raises(OSError, match="disk full"):
            module.save_yaml(config_path, {"model": {"api_key": "new"}})
    assert config_path.read_bytes() == original
    assert list(tmp_path.glob(".config.yaml.*.tmp")) == []

    with monkeypatch.context() as mp:
        mp.setattr(module.os, "replace", lambda src, dst: (_ for _ in ()).throw(OSError("replace failed")))
        with pytest.raises(OSError, match="replace failed"):
            module.save_yaml(config_path, {"model": {"api_key": "new"}})
    assert config_path.read_bytes() == original
    assert list(tmp_path.glob(".config.yaml.*.tmp")) == []


def test_configure_model_save_yaml_creates_parent_sets_0600_and_preserves_symlink_mode(tmp_path: Path) -> None:
    module = _load_script("configure_model_mode", CONFIGURE_MODEL_SCRIPT)

    nested_new = tmp_path / "new-dir" / "sub" / "config.yaml"
    module.save_yaml(nested_new, {"model": {"api_key": "sk-secret", "note": "中文说明"}})
    assert nested_new.is_file()
    loaded = yaml.safe_load(nested_new.read_text(encoding="utf-8"))
    assert loaded["model"]["note"] == "中文说明"
    if os.name == "posix":
        assert stat.S_IMODE(nested_new.stat().st_mode) == 0o600

    if os.name == "posix" and hasattr(os, "symlink"):
        real_target = tmp_path / "real_config.yaml"
        real_target.write_text("model:\n  api_key: old\n", encoding="utf-8")
        real_target.chmod(0o640)
        link = tmp_path / "config.yaml"
        link.symlink_to(real_target)
        module.save_yaml(link, {"model": {"api_key": "new"}})
        assert link.is_symlink()
        assert yaml.safe_load(real_target.read_text(encoding="utf-8"))["model"]["api_key"] == "new"
        assert stat.S_IMODE(real_target.stat().st_mode) == 0o640


def test_configure_model_update_normalizes_null_modalities_and_enabled(tmp_path: Path) -> None:
    module = _load_script("configure_model_nulls", CONFIGURE_MODEL_SCRIPT)
    cfg = tmp_path / "config.yaml"
    cfg.write_text("model:\n  input_modalities: null\njudge:\n  enabled: null\n", encoding="utf-8")

    role = {"api_key": "sk-1", "base_url": "https://api.example/v1", "model_id": "m1"}
    module.update_config_file(cfg, role, role, role)
    saved = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert saved["model"]["input_modalities"] == ["text", "image"]
    assert saved["judge"]["enabled"] is True


@pytest.mark.parametrize("bad_key", ["", "   ", "\t\n"])
def test_configure_model_cli_rejects_empty_or_whitespace_api_key_without_hanging(
    tmp_path: Path, bad_key: str
) -> None:
    res = _run_script(
        CONFIGURE_MODEL_SCRIPT,
        "--config-dir", str(tmp_path),
        "--api-key", bad_key,
    )
    assert res.returncode == 1
    assert "--api-key is required" in res.stderr
    assert not (tmp_path / "config.yaml").exists()


def test_configure_model_cli_strips_whitespace_overrides_and_handles_utf8_under_c_locale(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("# 中文注释\nmodel:\n  note: 评测模型\n", encoding="utf-8")

    res = _run_script(
        CONFIGURE_MODEL_SCRIPT,
        "--config-dir", str(tmp_path),
        "--api-key", "  sk-valid-key  ",
        "--base-url", "   ",
        "--model-id", "\t ",
        "--judge-model-id", "  ",
        env_overrides={
            "LC_ALL": "C",
            "LANG": "C",
            "MODEL_BASE_URL": "   ",
            "MODEL_ID": "\t ",
            "JUDGE_MODEL_ID": "   ",
        },
    )
    assert res.returncode == 0, res.stderr
    saved = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert saved["model"]["api_key"] == "sk-valid-key"
    assert saved["model"]["base_url"] == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert saved["model"]["model_id"] == "qwen3.6-plus"
    assert saved["model"]["note"] == "评测模型"
    assert saved["judge"]["model_id"] == "qwen3.6-plus"


def test_configure_model_cli_preserves_corrupt_yaml_and_exits_nonzero(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    original = "not-a-mapping\n"
    cfg.write_text(original, encoding="utf-8")

    res = _run_script(
        CONFIGURE_MODEL_SCRIPT,
        "--config-dir", str(tmp_path),
        "--api-key", "sk-valid",
    )
    assert res.returncode == 1
    assert "Expected YAML mapping" in res.stderr
    assert cfg.read_text(encoding="utf-8") == original


def test_configure_model_interactive_handles_eof_and_blank_separate_role_keys(tmp_path: Path) -> None:
    # Immediate EOF aborts cleanly with exit code 1 (no traceback).
    eof_res = _run_script(CONFIGURE_MODEL_SCRIPT, "--config-dir", str(tmp_path), stdin_text="")
    assert eof_res.returncode == 1
    assert "interactive input aborted" in eof_res.stderr
    assert "Traceback" not in eof_res.stderr

    # Answering 'n' then pressing Enter on judge/user-agent keys keeps primary api_key instead of writing "".
    answers = "\n".join([
        "sk-primary-key",
        "n",
        "",
        "",
        "",
        "",
        "",
        "",
        "",
        "",
    ]) + "\n"
    ok_res = _run_script(CONFIGURE_MODEL_SCRIPT, "--config-dir", str(tmp_path), stdin_text=answers)
    assert ok_res.returncode == 0, ok_res.stderr
    saved = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert saved["model"]["api_key"] == "sk-primary-key"
    assert saved["judge"]["api_key"] == "sk-primary-key"
    assert saved["user_agent_model"]["api_key"] == "sk-primary-key"


# ---------------------------------------------------------------------------
# configure_openclaw.py regression tests
# ---------------------------------------------------------------------------


def test_configure_openclaw_honours_env_var_and_utf8_under_c_locale(tmp_path: Path) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(
        json.dumps(
            {
                "models": {
                    "providers": {
                        "dashscope": {
                            "models": [{"id": "通义千问", "contextWindow": 32000}]
                        }
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    env = {"OPENCLAW_CONFIG": str(cfg), "LC_ALL": "C", "LANG": "C", "CE_RESERVE_TOKENS": " 64000 "}
    res1 = _run_script(CONFIGURE_OPENCLAW_SCRIPT, env_overrides=env)
    assert res1.returncode == 0, res1.stderr
    # Second run must also read back the UTF-8 output cleanly under LC_ALL=C.
    res2 = _run_script(CONFIGURE_OPENCLAW_SCRIPT, env_overrides=env)
    assert res2.returncode == 0, res2.stderr

    saved = json.loads(cfg.read_text(encoding="utf-8"))
    model = saved["models"]["providers"]["dashscope"]["models"][0]
    assert model["id"] == "通义千问"
    assert model["contextWindow"] == 256000
    assert model["input"] == ["text", "image"]
    assert saved["agents"]["defaults"]["compaction"]["reserveTokensFloor"] == 64000
    assert saved["gateway"]["port"] == 18789


def test_configure_openclaw_handles_null_and_malformed_nested_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script("configure_openclaw_nulls", CONFIGURE_OPENCLAW_SCRIPT)
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(
        json.dumps(
            {
                "models": {
                    "providers": {
                        "broken_provider": None,
                        "bad_models_list": {"models": "not-a-list"},
                        "mixed": {
                            "models": [
                                None,
                                "str-entry",
                                {"id": "m-str-input", "input": "text"},
                                {"id": "m-null-input", "input": None},
                                {"id": "m-image-only", "input": "image"},
                                {"id": "m-existing", "input": ["text", "image"]},
                            ]
                        },
                    }
                },
                "agents": {
                    "defaults": {
                        "compaction": None,
                        "heartbeat": False,
                        "params": "invalid",
                    }
                },
                "gateway": {
                    "http": None,
                    "port": None,
                },
                "commands": None,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "OPENCLAW_CONFIG", cfg)
    monkeypatch.delenv("CE_RESERVE_TOKENS", raising=False)

    module.main()

    saved = json.loads(cfg.read_text(encoding="utf-8"))
    mixed_models = saved["models"]["providers"]["mixed"]["models"]
    assert mixed_models[2]["input"] == ["text", "image"]
    assert mixed_models[3]["input"] == ["text", "image"]
    assert mixed_models[4]["input"] == ["image"]
    assert mixed_models[5]["input"] == ["text", "image"]
    assert saved["agents"]["defaults"]["heartbeat"] == {"every": "0m"}
    assert saved["agents"]["defaults"]["compaction"]["reserveTokensFloor"] == 40000
    assert saved["agents"]["defaults"]["params"]["temperature"] == 0
    assert saved["agents"]["defaults"]["skipBootstrap"] is True
    assert saved["gateway"]["http"]["endpoints"]["chatCompletions"]["enabled"] is True
    assert saved["gateway"]["http"]["endpoints"]["chatCompletions"]["images"]["allowUrl"] is True
    assert saved["gateway"]["http"]["endpoints"]["chatCompletions"]["images"]["allowedMimes"] == [
        "image/jpeg", "image/png", "image/gif", "image/webp"
    ]
    assert saved["gateway"]["http"]["endpoints"]["chatCompletions"]["images"]["allowedMimes"] is not module._ALLOWED_IMAGE_MIMES
    assert saved["gateway"]["port"] == 18789
    assert saved["commands"] == {"mcp": True, "plugins": True}


@pytest.mark.parametrize("bad_port", [None, True, False, 0, -5, 70000, "18789"])
def test_configure_openclaw_replaces_invalid_gateway_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_port: object
) -> None:
    module = _load_script("configure_openclaw_port", CONFIGURE_OPENCLAW_SCRIPT)
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(json.dumps({"gateway": {"port": bad_port}}), encoding="utf-8")
    monkeypatch.setattr(module, "OPENCLAW_CONFIG", cfg)

    module.main()
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["gateway"]["port"] == 18789


@pytest.mark.parametrize("bad_tokens", ["abc", "0", "-100", "12.5"])
def test_configure_openclaw_rejects_invalid_ce_reserve_tokens(tmp_path: Path, bad_tokens: str) -> None:
    cfg = tmp_path / "openclaw.json"
    original = '{"gateway": {"port": 19000}}'
    cfg.write_text(original, encoding="utf-8")

    res = _run_script(
        CONFIGURE_OPENCLAW_SCRIPT,
        env_overrides={"OPENCLAW_CONFIG": str(cfg), "CE_RESERVE_TOKENS": bad_tokens},
    )
    assert res.returncode == 1
    assert "CE_RESERVE_TOKENS" in res.stderr
    assert "Traceback" not in res.stderr
    assert cfg.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("content", "expected_err"),
    [
        (None, "failed to load"),
        (b"{broken-json", "failed to load"),
        (b"\xff\xfe\x00", "failed to load"),
        (b"[1, 2, 3]", "expected JSON object"),
        (b"null", "expected JSON object"),
    ],
)
def test_configure_openclaw_exits_cleanly_on_missing_corrupt_or_non_object_json(
    tmp_path: Path, content: bytes | None, expected_err: str
) -> None:
    cfg = tmp_path / "openclaw.json"
    if content is not None:
        cfg.write_bytes(content)

    res = _run_script(
        CONFIGURE_OPENCLAW_SCRIPT,
        env_overrides={"OPENCLAW_CONFIG": str(cfg)},
    )
    assert res.returncode == 1
    assert expected_err in res.stderr
    assert "Traceback" not in res.stderr
    if content is not None:
        assert cfg.read_bytes() == content


def test_configure_openclaw_write_atomically_handles_dangling_symlink_and_new_parent(tmp_path: Path) -> None:
    module = _load_script("configure_openclaw_new", CONFIGURE_OPENCLAW_SCRIPT)
    nested = tmp_path / "missing-parent" / "openclaw.json"
    module.write_config_atomically({"gateway": {"port": 18789}}, nested)
    assert json.loads(nested.read_text(encoding="utf-8")) == {"gateway": {"port": 18789}}

    if os.name == "posix" and hasattr(os, "symlink"):
        dangling_target = tmp_path / "targets" / "actual.json"
        link = tmp_path / "dangling-openclaw.json"
        link.symlink_to(dangling_target)
        module.write_config_atomically({"ok": True}, link)
        assert link.is_symlink()
        assert json.loads(dangling_target.read_text(encoding="utf-8")) == {"ok": True}
        assert stat.S_IMODE(dangling_target.stat().st_mode) == 0o600


def test_configure_model_updates_all_present_config_files_and_replaces_non_dict_roles(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("model: invalid\njudge: 123\nuser_agent_model: [bad]\n", encoding="utf-8")
    (tmp_path / "config_general.yaml").write_text("model:\n  temperature: 0.3\n", encoding="utf-8")
    (tmp_path / "config_multimodal.yaml").write_text("judge:\n  enabled: false\n", encoding="utf-8")
    (tmp_path / "config_user_agent.yaml").write_text("user_agent_model:\n  temperature: 0.9\n", encoding="utf-8")

    res = _run_script(
        CONFIGURE_MODEL_SCRIPT,
        "--config-dir", str(tmp_path),
        "--api-key", "sk-multi-key",
        "--base-url", "https://custom.example/v1",
        "--model-id", "custom-model",
        "--judge-model-id", "custom-judge",
    )
    assert res.returncode == 0, res.stderr

    for fname in ("config.yaml", "config_general.yaml", "config_multimodal.yaml", "config_user_agent.yaml"):
        saved = yaml.safe_load((tmp_path / fname).read_text(encoding="utf-8"))
        assert saved["model"]["api_key"] == "sk-multi-key"
        assert saved["model"]["base_url"] == "https://custom.example/v1"
        assert saved["model"]["model_id"] == "custom-model"
        assert saved["judge"]["model_id"] == "custom-judge"

    general = yaml.safe_load((tmp_path / "config_general.yaml").read_text(encoding="utf-8"))
    assert general["model"]["temperature"] == 0.3
    assert "user_agent_model" not in general

    multimodal = yaml.safe_load((tmp_path / "config_multimodal.yaml").read_text(encoding="utf-8"))
    assert multimodal["judge"]["enabled"] is False

    ua_cfg = yaml.safe_load((tmp_path / "config_user_agent.yaml").read_text(encoding="utf-8"))
    assert ua_cfg["user_agent_model"]["temperature"] == 0.9
    assert ua_cfg["user_agent_model"]["api_key"] == "sk-multi-key"


def test_configure_model_cli_uses_judge_env_and_rejects_directory_target(tmp_path: Path) -> None:
    res = _run_script(
        CONFIGURE_MODEL_SCRIPT,
        "--config-dir", str(tmp_path),
        "--api-key", "sk-env-judge",
        env_overrides={"JUDGE_MODEL_ID": "  env-judge-model  "},
    )
    assert res.returncode == 0, res.stderr
    saved = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert saved["judge"]["model_id"] == "env-judge-model"

    bad_dir = tmp_path / "bad_cfg_dir"
    (bad_dir / "config.yaml").mkdir(parents=True)
    err_res = _run_script(
        CONFIGURE_MODEL_SCRIPT,
        "--config-dir", str(bad_dir),
        "--api-key", "sk-env-judge",
    )
    assert err_res.returncode == 1
    assert "is a directory" in err_res.stderr
    assert "Traceback" not in err_res.stderr


def test_configure_model_interactive_rejects_blank_initial_key_and_supports_custom_role_keys(
    tmp_path: Path,
) -> None:
    blank_res = _run_script(
        CONFIGURE_MODEL_SCRIPT,
        "--config-dir", str(tmp_path),
        stdin_text="   \n",
    )
    assert blank_res.returncode == 1
    assert "API key is required" in blank_res.stderr

    answers = "\n".join([
        "sk-main",
        "no",
        "sk-judge-custom",
        "sk-ua-custom",
        "my-model",
        "https://m.example/v1",
        "my-judge",
        "https://j.example/v1",
        "my-ua",
        "https://u.example/v1",
    ]) + "\n"
    res = _run_script(CONFIGURE_MODEL_SCRIPT, "--config-dir", str(tmp_path), stdin_text=answers)
    assert res.returncode == 0, res.stderr
    saved = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert saved["model"] == {
        "api_key": "sk-main",
        "base_url": "https://m.example/v1",
        "model_id": "my-model",
        "input_modalities": ["text", "image"],
    }
    assert saved["judge"] == {
        "api_key": "sk-judge-custom",
        "base_url": "https://j.example/v1",
        "model_id": "my-judge",
        "enabled": True,
    }
    assert saved["user_agent_model"] == {
        "api_key": "sk-ua-custom",
        "base_url": "https://u.example/v1",
        "model_id": "my-ua",
    }


def test_configure_openclaw_handles_top_level_null_sections_and_blank_reserve_tokens(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(
        json.dumps(
            {
                "models": None,
                "agents": None,
                "gateway": None,
                "commands": "not-a-dict",
            }
        ),
        encoding="utf-8",
    )
    res = _run_script(
        CONFIGURE_OPENCLAW_SCRIPT,
        env_overrides={"OPENCLAW_CONFIG": str(cfg), "CE_RESERVE_TOKENS": "   "},
    )
    assert res.returncode == 0, res.stderr
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["models"] == {"providers": {}}
    assert saved["agents"]["defaults"]["compaction"]["reserveTokensFloor"] == 40000
    assert saved["agents"]["defaults"]["heartbeat"] == {"every": "0m"}
    assert saved["agents"]["defaults"]["params"]["temperature"] == 0
    assert saved["agents"]["defaults"]["skipBootstrap"] is True
    assert saved["gateway"]["port"] == 18789
    assert saved["gateway"]["http"]["endpoints"]["chatCompletions"]["enabled"] is True
    assert saved["commands"] == {"mcp": True, "plugins": True}


def test_configure_openclaw_exits_cleanly_on_write_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_script("configure_openclaw_write_err", CONFIGURE_OPENCLAW_SCRIPT)
    cfg = tmp_path / "openclaw.json"
    cfg.write_text('{"gateway": {"port": 18789}}', encoding="utf-8")
    monkeypatch.setattr(module, "OPENCLAW_CONFIG", cfg)
    monkeypatch.setattr(
        module,
        "write_config_atomically",
        lambda config, path: (_ for _ in ()).throw(PermissionError("read-only fs")),
    )

    with pytest.raises(SystemExit) as exc_info:
        module.main()
    assert exc_info.value.code == 1
    assert "failed to write" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Blank config path rejection and transactional multi-file updates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("blank_dir", ["", "   ", "\t"])
@pytest.mark.parametrize("cli_mode", [True, False])
def test_configure_model_rejects_blank_config_dir_before_touching_files(
    tmp_path: Path, blank_dir: str, cli_mode: bool
) -> None:
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    args = [CONFIGURE_MODEL_SCRIPT, "--config-dir", blank_dir]
    if cli_mode:
        args += ["--api-key", "sk-must-not-be-written"]

    res = _run_script(*args, stdin_text="", cwd=workdir)
    assert res.returncode == 1
    assert "--config-dir must not be empty" in res.stderr
    assert "Traceback" not in res.stderr
    assert list(workdir.iterdir()) == []

    equals_res = _run_script(
        CONFIGURE_MODEL_SCRIPT, f"--config-dir={blank_dir}", "--api-key", "sk-must-not-be-written", cwd=workdir
    )
    assert equals_res.returncode == 1
    assert "--config-dir must not be empty" in equals_res.stderr
    assert list(workdir.iterdir()) == []


def test_configure_model_rejects_blank_config_dir_in_module_entrypoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_script("configure_model_blank_dir", CONFIGURE_MODEL_SCRIPT)
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    monkeypatch.setattr(sys, "argv", ["configure_model.py", "--config-dir", "", "--api-key", "sk-secret"])
    with pytest.raises(SystemExit) as cli_exc:
        module.main()
    assert cli_exc.value.code == 1
    assert "--config-dir must not be empty" in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", ["configure_model.py", "--config-dir", "  "])
    with pytest.raises(SystemExit) as interactive_exc:
        module.main()
    assert interactive_exc.value.code == 1
    assert "--config-dir must not be empty" in capsys.readouterr().err
    assert list(workdir.iterdir()) == []


@pytest.mark.parametrize("blank_args", [["--config", ""], ["--config", "   "], ["--config="]])
def test_configure_openclaw_rejects_blank_config_without_rewriting_default(
    tmp_path: Path, blank_args: list[str]
) -> None:
    home = tmp_path / "home"
    default_cfg = home / ".openclaw" / "openclaw.json"
    default_cfg.parent.mkdir(parents=True)
    original = '{"models": {"providers": {"p": {"models": [{"id": "m", "contextWindow": 1000}]}}}}\n'
    default_cfg.write_text(original, encoding="utf-8")

    res = _run_script(
        CONFIGURE_OPENCLAW_SCRIPT,
        *blank_args,
        env_overrides={"HOME": str(home), "USERPROFILE": str(home), "OPENCLAW_CONFIG": ""},
    )
    assert res.returncode == 1
    assert "--config must not be empty" in res.stderr
    assert "Traceback" not in res.stderr
    assert default_cfg.read_text(encoding="utf-8") == original


def test_configure_openclaw_module_main_rejects_blank_config_without_touching_env_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_script("configure_openclaw_blank", CONFIGURE_OPENCLAW_SCRIPT)
    env_cfg = tmp_path / "env-openclaw.json"
    original = '{"gateway": {"port": 19000}}'
    env_cfg.write_text(original, encoding="utf-8")
    monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
    monkeypatch.setattr(module, "OPENCLAW_CONFIG", module._DEFAULT_OPENCLAW_CONFIG)

    with pytest.raises(SystemExit) as exc_info:
        module.main(["--config", "  "])
    assert exc_info.value.code == 1
    assert "--config must not be empty" in capsys.readouterr().err
    assert env_cfg.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("blank_args", [["--config", ""], ["--config", "   "], ["--config="]])
def test_check_judge_multimodal_rejects_blank_config_instead_of_env_fallback(
    tmp_path: Path, blank_args: list[str]
) -> None:
    res = _run_script(
        SCRIPTS_DIR / "check_judge_multimodal.py",
        *blank_args,
        env_overrides={
            "JUDGE_MODEL_ID": "env-judge",
            "JUDGE_API_KEY": "sk-env",
            "JUDGE_BASE_URL": "https://env.example/v1",
        },
    )
    assert res.returncode == 1
    assert "--config must not be empty" in (res.stdout + res.stderr)
    assert "Judge model: env-judge" not in res.stdout
    assert "Traceback" not in (res.stdout + res.stderr)


def test_check_judge_multimodal_omitted_config_still_uses_env_fallback(monkeypatch) -> None:
    module = _load_script("check_judge_multimodal_env", SCRIPTS_DIR / "check_judge_multimodal.py")
    monkeypatch.setenv("JUDGE_MODEL_ID", "env-judge")
    monkeypatch.setenv("JUDGE_API_KEY", "sk-env")
    captured: dict[str, str] = {}

    def fake_check(model, base_url, api_key):
        captured.update(model=model, base_url=base_url, api_key=api_key)
        return True

    monkeypatch.setattr(module, "check_multimodal", fake_check)
    with pytest.raises(SystemExit) as exc_info:
        module.main([])
    assert exc_info.value.code == 0
    assert captured["model"] == "env-judge"


def test_configure_model_validates_all_configs_before_writing_any_file(tmp_path: Path) -> None:
    valid_cfg = tmp_path / "config.yaml"
    original_valid = "model:\n  api_key: sk-original\n  model_id: old-model\n"
    valid_cfg.write_text(original_valid, encoding="utf-8")
    broken_cfg = tmp_path / "config_general.yaml"
    broken_cfg.write_text("model:\n  api_key: [unclosed\n", encoding="utf-8")

    res = _run_script(
        CONFIGURE_MODEL_SCRIPT,
        "--config-dir", str(tmp_path),
        "--api-key", "sk-new-key",
    )
    assert res.returncode == 1
    assert "Failed to read YAML config" in res.stderr
    assert "Traceback" not in res.stderr
    assert valid_cfg.read_text(encoding="utf-8") == original_valid
    assert broken_cfg.read_text(encoding="utf-8") == "model:\n  api_key: [unclosed\n"


def test_configure_model_update_config_files_rolls_back_when_later_save_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script("configure_model_txn", CONFIGURE_MODEL_SCRIPT)
    first = tmp_path / "config.yaml"
    second = tmp_path / "config_general.yaml"
    first_original = b"model:\n  api_key: sk-original\n"
    second_original = b"model:\n  api_key: sk-original\n  temperature: 0.3\n"
    first.write_bytes(first_original)
    second.write_bytes(second_original)

    real_save = module.save_yaml
    calls: list[Path] = []

    def flaky_save(path, data):
        target = module._expand_path(path)
        calls.append(target)
        if target.name == "config_general.yaml":
            raise OSError("disk full")
        return real_save(path, data)

    role = {"api_key": "sk-new", "base_url": "https://api.example/v1", "model_id": "m1"}
    monkeypatch.setattr(module, "save_yaml", flaky_save)
    with pytest.raises(OSError, match="disk full"):
        module.update_config_files([first, second], role, role, role)

    assert [p.name for p in calls] == ["config.yaml", "config_general.yaml"]
    assert first.read_bytes() == first_original
    assert second.read_bytes() == second_original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config.yaml", "config_general.yaml"]


def test_configure_model_update_config_files_rollback_removes_new_first_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script("configure_model_txn_new", CONFIGURE_MODEL_SCRIPT)
    first = tmp_path / "config.yaml"
    second = tmp_path / "config_general.yaml"
    second_original = b"model:\n  temperature: 0.3\n"
    second.write_bytes(second_original)

    real_save = module.save_yaml

    def flaky_save(path, data):
        if module._expand_path(path).name == "config_general.yaml":
            raise OSError("read-only fs")
        return real_save(path, data)

    role = {"api_key": "sk-new", "base_url": "https://api.example/v1", "model_id": "m1"}
    monkeypatch.setattr(module, "save_yaml", flaky_save)
    with pytest.raises(OSError, match="read-only fs"):
        module.update_config_files([first, second], role, role, role)

    assert not first.exists()
    assert second.read_bytes() == second_original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config_general.yaml"]


def test_configure_model_cli_multi_file_update_is_all_or_nothing_under_save_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_script("configure_model_cli_txn", CONFIGURE_MODEL_SCRIPT)
    first = tmp_path / "config.yaml"
    second = tmp_path / "config_multimodal.yaml"
    first_original = b"model:\n  api_key: sk-original\n"
    second_original = b"judge:\n  enabled: false\n"
    first.write_bytes(first_original)
    second.write_bytes(second_original)

    real_save = module.save_yaml

    def flaky_save(path, data):
        if module._expand_path(path).name == "config_multimodal.yaml":
            raise OSError("disk full")
        return real_save(path, data)

    monkeypatch.setattr(module, "save_yaml", flaky_save)
    monkeypatch.setattr(
        "sys.argv",
        ["configure_model.py", "--config-dir", str(tmp_path), "--api-key", "sk-new"],
    )
    with pytest.raises(SystemExit) as exc_info:
        module.main()
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "Error: disk full" in captured.err
    assert "Updated:" not in captured.out
    assert first.read_bytes() == first_original
    assert second.read_bytes() == second_original


@pytest.mark.parametrize("blank_home", ["", "   "])
def test_configure_openclaw_rejects_unavailable_home_for_default_and_tilde_paths(
    tmp_path: Path, blank_home: str
) -> None:
    blank_env = {
        "HOME": blank_home, "USERPROFILE": blank_home,
        "HOMEPATH": blank_home, "HOMEDRIVE": "", "OPENCLAW_CONFIG": "",
    }
    cases = (
        ([], blank_env),
        (["--config", "~/openclaw.json"], blank_env),
        ([], {**blank_env, "OPENCLAW_CONFIG": "~/openclaw.json"}),
    )
    for cli_args, env_overrides in cases:
        res = _run_script(CONFIGURE_OPENCLAW_SCRIPT, *cli_args, env_overrides=env_overrides, cwd=tmp_path)
        assert res.returncode == 1
        assert "cannot expand home directory" in res.stderr
        assert "Traceback" not in res.stderr

    explicit_cfg = tmp_path / "explicit.json"
    explicit_cfg.write_text('{"gateway": {"port": 18789}}', encoding="utf-8")
    assert _run_script(CONFIGURE_OPENCLAW_SCRIPT, "--config", str(explicit_cfg), env_overrides=blank_env).returncode == 0


def test_configure_openclaw_preserves_literal_spaces_dot_tilde_and_rejects_blank_or_nul(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_script("configure_openclaw_paths", CONFIGURE_OPENCLAW_SCRIPT)
    monkeypatch.setattr(module, "OPENCLAW_CONFIG", module._DEFAULT_OPENCLAW_CONFIG)

    with pytest.raises(ValueError, match="--config must not be empty"):
        module.resolve_config_path("")
    with pytest.raises(SystemExit) as nul_exc:
        module.main(["--config", "bad\x00openclaw.json"])
    assert nul_exc.value.code == 1
    assert "NUL bytes" in capsys.readouterr().err

    spaced = str(tmp_path / "openclaw.json ")
    monkeypatch.setenv("OPENCLAW_CONFIG", spaced)
    assert str(module.resolve_config_path()) == spaced
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)

    fake_home = tmp_path / "home"
    home_cfg = fake_home / "openclaw.json"
    home_cfg.parent.mkdir(parents=True)
    home_cfg.write_text('{"gateway": {"port": 19001}}', encoding="utf-8")
    local_tilde = tmp_path / "~" / "openclaw.json"
    local_tilde.parent.mkdir(parents=True)
    local_tilde.write_text('{"gateway": {"port": 19002}}', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    module.main(["--config", "./~/openclaw.json"])
    assert json.loads(local_tilde.read_text(encoding="utf-8"))["agents"]["defaults"]["skipBootstrap"] is True
    assert json.loads(home_cfg.read_text(encoding="utf-8")) == {"gateway": {"port": 19001}}


def test_configure_openclaw_write_recursion_keeps_file_and_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_script("configure_openclaw_write_recursion", CONFIGURE_OPENCLAW_SCRIPT)
    config_path = tmp_path / "openclaw.json"
    original = b'{"gateway": {"port": 19000}}\n'
    config_path.write_bytes(original)
    config_path.chmod(0o640)
    mode = stat.S_IMODE(config_path.stat().st_mode)

    def fail_dump(*args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(module.json, "dump", fail_dump)
    with pytest.raises(SystemExit) as stopped:
        module.main(["--config", str(config_path)])

    assert stopped.value.code == 1
    captured = capsys.readouterr()
    assert "failed to write" in captured.err
    assert "nested too deeply to serialize" in captured.err
    assert "Traceback" not in captured.err
    assert config_path.read_bytes() == original
    assert stat.S_IMODE(config_path.stat().st_mode) == mode
    assert [p.name for p in tmp_path.iterdir()] == ["openclaw.json"]
