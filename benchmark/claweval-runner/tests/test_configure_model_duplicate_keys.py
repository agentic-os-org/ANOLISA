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

"""Regression tests for repeated YAML keys in configure_model.py."""

from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "configure_model.py"
CONFIG_NAMES = (
    "config.yaml",
    "config_general.yaml",
    "config_multimodal.yaml",
    "config_user_agent.yaml",
)
SECRET = "fixture-secret"
# Each case repeats a key; the numbers are the lines of the repeat and the first use.
DUPLICATES = {
    "section": ("judge:\n  enabled: false\njudge:\n  model_id: old\n", 3, 1),
    "role-field": ("model:\n  timeout: 60\n  timeout: 120\n", 3, 2),
    "unrelated-section": (f"other:\n  {SECRET}: {SECRET}\n  {SECRET}: b\n", 3, 2),
    "in-list": ("other:\n  - {a: 1}\n  - {a: 1, b: 2, a: 3}\n", 3, 3),
    "quoted": ('other:\n  key: 1\n  "key": 2\n', 3, 2),
    "same-number": ("other:\n  1: a\n  0x1: b\n", 3, 2),
    "same-boolean": ("other:\n  true: a\n  yes: b\n", 3, 2),
    "equals-sign": ("other:\n  =: a\n  '=': b\n", 3, 2),
    "unused-anchor": ("base: &base\n  a: 1\n  a: 2\nother: 1\n", 3, 2),
    "beside-merge": ("base: &b {a: 1}\nother:\n  <<: *b\n  a: 2\n  a: 3\n", 5, 4),
}
DISTINCT = {
    "same-key-in-two-sections": "model:\n  timeout: 1\njudge:\n  timeout: 2\n",
    "alias": "model: &m\n  timeout: 20\njudge: *m\n",
    "merge-override": "base: &b\n  enabled: true\njudge:\n  <<: *b\n  enabled: false\n",
    "override-before-merge": "base: &b\n  enabled: true\njudge:\n  enabled: false\n  <<: *b\n",
    "merge-chain": (
        "a: &a {x: 1, y: 1}\nb: &b\n  <<: *a\n  x: 2\n"
        "judge:\n  <<: *b\n  y: 3\nmodel: {<<: *b, x: 4}\n"
    ),
    "merge-list": "a: &a {x: 1}\nb: &b {x: 2}\nother:\n  <<: [*a, *b]\n  x: 3\n",
    "two-merges": "a: &a {x: 1}\nb: &b {y: 2}\nother:\n  <<: *a\n  <<: *b\n",
    "text-and-number": "other:\n  1: a\n  '1': b\n",
    "null-key": "other:\n  ~: a\n  '': b\n",
}


def _write_configs(root: Path, last: str) -> dict[str, tuple[bytes, int]]:
    """Write four configs, of which only the last one updated has *last*."""
    for name in CONFIG_NAMES:
        (root / name).write_text(f"# note\nprior: {name}\n", encoding="utf-8")
        (root / name).chmod(0o640)
    (root / CONFIG_NAMES[-1]).write_text(last, encoding="utf-8")
    return _snapshot(root)


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.name: (
            os.readlink(path).encode() if path.is_symlink() else path.read_bytes(),
            stat.S_IMODE(path.lstat().st_mode),
        )
        for path in root.iterdir()
    }


def _run(root: Path, interactive: bool = False) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(root), "USERPROFILE": str(root), "PYTHONUTF8": "1"}
    env.pop("JUDGE_MODEL_ID", None)
    args = [sys.executable, "-B", str(SCRIPT), "--config-dir", str(root)]
    if not interactive:
        args += ["--api-key", "new-key"]
    # The prompts are the API key, then seven answers that accept the defaults.
    return subprocess.run(
        args, input="new-key\n" + "\n" * 7 if interactive else None,
        env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )


@pytest.fixture(scope="module")
def module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("configure_model_duplicates", SCRIPT)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


@pytest.mark.parametrize(("content", "line", "first"), DUPLICATES.values(), ids=DUPLICATES)
def test_duplicate_key_is_rejected(
    module: ModuleType, tmp_path: Path, content: str, line: int, first: int
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(content, encoding="utf-8")

    with pytest.raises(module.ConfigFileError) as caught:
        module.load_yaml(config)

    message = str(caught.value)
    assert str(config) in message
    assert f"duplicate key at line {line}, column " in message
    assert f"(first used at line {first})" in message
    assert SECRET not in message


@pytest.mark.parametrize("content", DISTINCT.values(), ids=DISTINCT)
def test_other_yaml_loads_as_before(module: ModuleType, tmp_path: Path, content: str) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(content, encoding="utf-8")

    assert module.load_yaml(config) == yaml.safe_load(content)


@pytest.mark.parametrize("interactive", [False, True], ids=["cli", "interactive"])
@pytest.mark.parametrize("case", ["section", "unrelated-section"])
def test_no_config_changes_if_the_last_one_has_a_duplicate(
    tmp_path: Path, case: str, interactive: bool
) -> None:
    before = _write_configs(tmp_path, DUPLICATES[case][0])

    result = _run(tmp_path, interactive)

    assert result.returncode == 1
    assert _snapshot(tmp_path) == before
    assert "config_user_agent.yaml: duplicate key at line 3" in result.stderr
    assert "Traceback" not in result.stderr
    assert "Updated:" not in result.stdout
    assert SECRET not in result.stdout + result.stderr


def test_shared_config_with_a_duplicate_is_unchanged(tmp_path: Path) -> None:
    (tmp_path / "shared.yaml").write_text(DUPLICATES["section"][0], encoding="utf-8")
    (tmp_path / "config_general.yaml").write_text("prior: true\n", encoding="utf-8")
    try:
        for name in ("config.yaml", "config_user_agent.yaml"):
            (tmp_path / name).symlink_to("shared.yaml")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")
    before = _snapshot(tmp_path)

    result = _run(tmp_path)

    assert result.returncode == 1
    assert _snapshot(tmp_path) == before
    assert "duplicate key" in result.stderr


@pytest.mark.parametrize("interactive", [False, True], ids=["cli", "interactive"])
def test_override_of_a_merged_key_is_saved(tmp_path: Path, interactive: bool) -> None:
    _write_configs(tmp_path, DISTINCT["merge-override"])

    result = _run(tmp_path, interactive)

    assert result.returncode == 0, result.stderr
    for name in CONFIG_NAMES:
        saved = yaml.safe_load((tmp_path / name).read_text(encoding="utf-8"))
        assert saved["model"]["api_key"] == "new-key"
    assert saved["judge"]["enabled"] is False
    assert saved["base"] == {"enabled": True}
