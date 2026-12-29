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

"""Regression tests for config names that share one file through symlinks."""

from __future__ import annotations

import importlib.util
import itertools
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner.run_task import (  # noqa: E402
    get_judge_config,
    get_model_config,
    get_user_agent_config,
)

SCRIPT = REPO_ROOT / "scripts" / "configure_model.py"
ORIGINAL = b"""\
# shared settings
model: {temperature: 0.25}
judge: {timeout: 90}
defaults: {trace_dir: traces}
"""
MODEL, JUDGE, USER_AGENT = (
    {"api_key": f"key-{role}", "base_url": f"https://{role}.example/v1", "model_id": role}
    for role in ("agent", "judge", "simulated-user")
)

# Link name -> link target. The one name that is not a link is the real file.
LAYOUTS = {
    "general-to-config": {"config_general.yaml": "config.yaml"},
    "config-to-general": {"config.yaml": "config_general.yaml"},
    "both-to-third-file": {
        "config.yaml": "shared.yaml",
        "config_general.yaml": "shared.yaml",
    },
    "chain": {
        "config.yaml": "config_general.yaml",
        "config_general.yaml": "config_multimodal.yaml",
    },
    "user-agent-to-multimodal": {"config_user_agent.yaml": "config_multimodal.yaml"},
}


@pytest.fixture
def module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("configure_model_shared", SCRIPT)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def _link(link: Path, target: str | Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")


def _shared_layout(config_dir: Path, layout: str) -> tuple[list[Path], Path]:
    """Create one real file plus its links; return the config paths and the file."""
    links = LAYOUTS[layout]
    real = config_dir / (set(links.values()) - set(links)).pop()
    real.write_bytes(ORIGINAL)
    real.chmod(0o640)
    for name, target in links.items():
        _link(config_dir / name, target)
    names = {*links, real.name} - {"shared.yaml"}
    return [config_dir / name for name in sorted(names)], real


def _assert_effective_roles(path: Path) -> None:
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert get_model_config(saved) == MODEL
    assert get_user_agent_config(saved) == USER_AGENT
    judge = get_judge_config(saved)
    assert (judge["api_key"], judge["model"]) == (JUDGE["api_key"], JUDGE["model_id"])
    assert saved["model"]["temperature"] == 0.25
    assert saved["judge"]["timeout"] == 90
    assert saved["defaults"] == {"trace_dir": "traces"}


@pytest.mark.parametrize("layout", LAYOUTS)
def test_shared_file_keeps_every_role_in_any_order(
    module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    real_save = module.save_yaml
    for index in itertools.count():
        config_dir = tmp_path / str(index)
        config_dir.mkdir()
        paths, real = _shared_layout(config_dir, layout)
        orders = list(itertools.permutations(paths))
        if index == len(orders):
            break
        saves: list[Path] = []
        monkeypatch.setattr(
            module, "save_yaml", lambda path, data: (saves.append(path), real_save(path, data))
        )

        module.update_config_files(list(orders[index]), MODEL, JUDGE, USER_AGENT)

        assert len(saves) == 1
        for path in paths:
            _assert_effective_roles(path)
        assert {p.name for p in config_dir.iterdir() if p.is_symlink()} == set(LAYOUTS[layout])
        assert not real.is_symlink()
        if os.name == "posix":
            assert stat.S_IMODE(real.stat().st_mode) == 0o640


@pytest.mark.parametrize("interactive", [False, True])
def test_entry_points_select_the_configured_user_agent(
    tmp_path: Path, interactive: bool
) -> None:
    paths, _ = _shared_layout(tmp_path, "general-to-config")
    args = [sys.executable, str(SCRIPT), "--config-dir", str(tmp_path)]
    answers = ""
    if interactive:
        answers = "\n".join(
            [MODEL["api_key"], "n", JUDGE["api_key"], USER_AGENT["api_key"]]
            + [role[key] for role in (MODEL, JUDGE, USER_AGENT) for key in ("model_id", "base_url")]
        ) + "\n"
    else:
        args += ["--api-key", "key", "--model-id", "agent", "--judge-model-id", "judge"]
    result = subprocess.run(
        args, input=answers, capture_output=True, text=True, encoding="utf-8", timeout=30
    )
    assert result.returncode == 0, result.stderr
    for name in ("config.yaml", "config_general.yaml"):
        assert name in result.stdout
    for path in paths:
        if interactive:
            _assert_effective_roles(path)
        else:
            saved = yaml.safe_load(path.read_text(encoding="utf-8"))
            assert get_user_agent_config(saved)["model_id"] == "agent"
            assert get_judge_config(saved)["model"] == "judge"


def test_same_file_through_a_linked_directory_is_written_once(
    module: ModuleType, tmp_path: Path
) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    _link(tmp_path / "linked", real_dir, directory=True)
    (real_dir / "shared.yaml").write_bytes(ORIGINAL)
    _link(real_dir / "config_general.yaml", "shared.yaml")
    _link(real_dir / "config.yaml", "shared.yaml")

    paths = [real_dir / "config.yaml", tmp_path / "linked" / "config_general.yaml"]
    module.update_config_files(paths, MODEL, JUDGE, USER_AGENT)

    for path in paths:
        _assert_effective_roles(path)


@pytest.mark.parametrize("layout", LAYOUTS)
def test_later_failure_restores_shared_file(
    module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    paths, real = _shared_layout(tmp_path, layout)
    other = tmp_path / "other.yaml"
    other.write_bytes(ORIGINAL)
    before = sorted(p.name for p in tmp_path.iterdir())
    real_save = module.save_yaml

    def fail_for_other(path: Path, data: dict) -> None:
        if path == other:
            # The shared file must already be published for this to test rollback.
            assert real.read_bytes() != ORIGINAL
            raise OSError("disk full")
        real_save(path, data)

    monkeypatch.setattr(module, "save_yaml", fail_for_other)
    with pytest.raises(OSError, match="disk full"):
        module.update_config_files([*paths, other], MODEL, JUDGE, USER_AGENT)

    assert real.read_bytes() == other.read_bytes() == ORIGINAL
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert {p.name for p in tmp_path.iterdir() if p.is_symlink()} == set(LAYOUTS[layout])
    if os.name == "posix":
        assert stat.S_IMODE(real.stat().st_mode) == 0o640


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux file size limits")
def test_cli_write_limit_rolls_back_without_rewriting_original(tmp_path: Path) -> None:
    first = tmp_path / "config.yaml"
    other = tmp_path / "config_general.yaml"
    # YAML drops the first file's long comment, so its update fits the limit.
    # Restoring the original after a later failure would exceed it again.
    before = b"# " + b"x" * 4096 + b"\r\nmodel: {}\r\n"
    unchanged = b"note: " + b"y" * 4096 + b"\n"
    first.write_bytes(before)
    other.write_bytes(unchanged)
    code = """
import resource, runpy, sys
resource.setrlimit(resource.RLIMIT_FSIZE, (1024, 1024))
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            code,
            str(SCRIPT),
            "--config-dir",
            str(tmp_path),
            "--non-interactive",
        ],
        env={
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(tmp_path),
            "MODEL_API_KEY": "fixture-only",
        },
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 1
    assert b"Errno 27" in result.stderr
    assert b"Updated:" not in result.stdout and b"Traceback" not in result.stderr
    assert first.read_bytes() == before
    assert other.read_bytes() == unchanged
    assert set(tmp_path.iterdir()) == {first, other}


def test_late_storage_failure_needs_no_new_rollback_file(
    module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, real = _shared_layout(tmp_path, "both-to-third-file")
    other = tmp_path / "other.yaml"
    other.write_bytes(ORIGINAL)
    before = sorted(p.name for p in tmp_path.iterdir())
    save = module.save_yaml

    def no_space(*args: object, **kwargs: object) -> None:
        raise OSError("disk still full")

    def fail_late(path: Path, data: dict) -> None:
        if path == other:
            assert real.read_bytes() != ORIGINAL
            monkeypatch.setattr(module.tempfile, "mkstemp", no_space)
            raise OSError("second save failed")
        save(path, data)

    monkeypatch.setattr(module, "save_yaml", fail_late)
    with pytest.raises(OSError, match="second save failed"):
        module.update_config_files([*paths, other], MODEL, JUDGE, USER_AGENT)
    assert real.read_bytes() == other.read_bytes() == ORIGINAL
    assert all(path.is_symlink() for path in paths)
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_blocked_rollback_keeps_private_recovery_copy(
    module: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first, other = tmp_path / "config.yaml", tmp_path / "config_general.yaml"
    first.write_bytes(ORIGINAL)
    other.write_bytes(ORIGINAL)
    replace = os.replace
    first.chmod(0o644)
    first_written = False

    def block_later_writes(src: str, dst: Path) -> None:
        nonlocal first_written
        if dst == other:
            raise OSError("second save failed")
        if first_written:
            raise PermissionError("restore denied")
        replace(src, dst)
        first_written = True

    monkeypatch.setattr(os, "replace", block_later_writes)
    with pytest.raises(OSError, match="second save failed"):
        module.update_config_files([first, other], MODEL, JUDGE)
    (recovery,) = tmp_path.glob("*.restore")
    assert recovery.read_bytes() == other.read_bytes() == ORIGINAL
    if os.name == "posix":
        assert stat.S_IMODE(recovery.stat().st_mode) == 0o600
    assert str(recovery) in capsys.readouterr().err


def test_staging_copy_fallback_updates_and_cleans_up(
    module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, general = tmp_path / "config.yaml", tmp_path / "config_general.yaml"
    config.write_bytes(ORIGINAL)
    general.write_bytes(ORIGINAL)
    config.chmod(0o640)

    def no_hard_links(*args: object, **kwargs: object) -> None:
        raise OSError("hard links unavailable")

    monkeypatch.setattr(module.os, "link", no_hard_links)
    module.update_config_files([config, general], MODEL, JUDGE, USER_AGENT)

    _assert_effective_roles(config)
    saved_general = yaml.safe_load(general.read_text(encoding="utf-8"))
    assert get_model_config(saved_general) == MODEL
    assert "user_agent_model" not in saved_general
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config.yaml", "config_general.yaml"]
    if os.name == "posix":
        assert stat.S_IMODE(config.stat().st_mode) == 0o640


def test_staging_failure_aborts_before_writing_any_config(
    module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, general = tmp_path / "config.yaml", tmp_path / "config_general.yaml"
    config.write_bytes(ORIGINAL)
    general.write_bytes(ORIGINAL)

    def no_hard_links(*args: object, **kwargs: object) -> None:
        raise OSError("hard links unavailable")

    def no_copy(*args: object, **kwargs: object) -> None:
        raise OSError("copy failed")

    monkeypatch.setattr(module.os, "link", no_hard_links)
    monkeypatch.setattr(module.shutil, "copyfileobj", no_copy)
    with pytest.raises(OSError, match="copy failed"):
        module.update_config_files([config, general], MODEL, JUDGE)
    assert config.read_bytes() == general.read_bytes() == ORIGINAL
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config.yaml", "config_general.yaml"]


def test_new_file_named_twice_is_removed_on_failure(
    module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created, other = tmp_path / "config.yaml", tmp_path / "other.yaml"
    other.write_bytes(ORIGINAL)
    real_save = module.save_yaml

    def fail_for_other(path: Path, data: dict) -> None:
        if path == other:
            raise OSError("disk full")
        real_save(path, data)

    monkeypatch.setattr(module, "save_yaml", fail_for_other)
    with pytest.raises(OSError, match="disk full"):
        module.update_config_files([created, created, other], MODEL, JUDGE, USER_AGENT)
    assert [p.name for p in tmp_path.iterdir()] == ["other.yaml"]


def test_separate_and_hard_linked_files_keep_their_own_roles(
    module: ModuleType, tmp_path: Path
) -> None:
    config, general, hard_link = (
        tmp_path / name for name in ("config.yaml", "config_general.yaml", "config_multimodal.yaml")
    )
    config.write_bytes(ORIGINAL)
    general.write_bytes(ORIGINAL)
    try:
        os.link(config, hard_link)
    except OSError as exc:
        pytest.skip(f"hard links are unavailable: {exc}")

    module.update_config_files([config, general, hard_link], MODEL, JUDGE, USER_AGENT)

    # Atomic replacement gives every hard-linked name its own file, as before.
    _assert_effective_roles(config)
    for path in (general, hard_link):
        assert "user_agent_model" not in yaml.safe_load(path.read_text(encoding="utf-8"))


def test_symlink_loop_is_reported_without_writing(module: ModuleType, tmp_path: Path) -> None:
    config, general = tmp_path / "config.yaml", tmp_path / "config_general.yaml"
    _link(config, general.name)
    _link(general, config.name)

    with pytest.raises(module.ConfigFileError, match="Failed to read YAML config"):
        module.update_config_files([config, general], MODEL, JUDGE, USER_AGENT)
    assert config.is_symlink() and general.is_symlink()
