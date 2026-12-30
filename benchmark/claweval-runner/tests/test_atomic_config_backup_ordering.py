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

"""Offline regression tests for atomic_write_config ordering and init_config_defaults timeout."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import _common  # noqa: E402

BACKUPS = (".last-good", ".bak")


def _seed_v1(target: Path) -> dict:
    v1 = {"version": 1, "gateway": {"port": 18789}}
    raw = json.dumps(v1, indent=2, ensure_ascii=False) + "\n"
    target.write_text(raw, encoding="utf-8")
    if os.name == "posix":
        target.chmod(0o640)
    for suffix in BACKUPS:
        bak = Path(f"{target}{suffix}")
        bak.write_text(raw, encoding="utf-8")
        if os.name == "posix":
            bak.chmod(0o600)
    return v1


def _assert_v1_intact(target: Path, v1: dict) -> None:
    assert json.loads(target.read_text(encoding="utf-8")) == v1
    for suffix in BACKUPS:
        assert json.loads(Path(f"{target}{suffix}").read_text(encoding="utf-8")) == v1
    assert list(target.parent.glob(".openclaw-cfg-*")) == []


def test_primary_replace_failure_leaves_backups_and_primary_at_v1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "openclaw.json"
    v1 = _seed_v1(cfg)
    real_replace = os.replace
    replaced: list[str] = []

    def fail_primary(src, dst) -> None:
        dst_str = os.fspath(dst)
        replaced.append(dst_str)
        if dst_str == str(cfg.resolve()):
            raise PermissionError("primary file is locked")
        real_replace(src, dst)

    monkeypatch.setattr(_common.os, "replace", fail_primary)
    with pytest.raises(PermissionError, match="primary file is locked"):
        _common.atomic_write_config(cfg, {"version": 2, "gateway": {"port": 19999}})

    _assert_v1_intact(cfg, v1)
    assert replaced == [str(cfg.resolve())]


def test_primary_replace_interrupt_through_symlink_preserves_v1_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actual = tmp_path / "actual.json"
    link = tmp_path / "openclaw.json"
    v1 = _seed_v1(actual)
    try:
        link.symlink_to(actual.name)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    real_replace = os.replace
    replaced: list[str] = []

    def interrupt_primary(src, dst) -> None:
        dst_str = os.fspath(dst)
        replaced.append(dst_str)
        if dst_str == str(actual.resolve()):
            raise KeyboardInterrupt("simulated interrupt")
        real_replace(src, dst)

    monkeypatch.setattr(_common.os, "replace", interrupt_primary)
    with pytest.raises(KeyboardInterrupt, match="simulated interrupt"):
        _common.atomic_write_config(link, {"version": 2})

    assert link.is_symlink()
    if os.name == "posix":
        assert stat.S_IMODE(actual.stat().st_mode) == 0o640
    _assert_v1_intact(actual, v1)
    assert replaced == [str(actual.resolve())]


def test_atomic_write_config_commits_primary_before_refreshing_backups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actual = tmp_path / "actual.json"
    link = tmp_path / "openclaw.json"
    _seed_v1(actual)
    try:
        link.symlink_to(actual.name)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    v2 = {"version": 2, "note": "中文配置"}
    real_replace = os.replace
    order: list[str] = []
    primary_seen_during_backup: list[dict] = []

    def trace_replace(src, dst) -> None:
        dst_str = os.fspath(dst)
        order.append(dst_str)
        if dst_str.endswith(BACKUPS):
            primary_seen_during_backup.append(json.loads(actual.read_text(encoding="utf-8")))
        real_replace(src, dst)

    monkeypatch.setattr(_common.os, "replace", trace_replace)
    _common.atomic_write_config(link, v2)

    resolved = str(actual.resolve())
    assert order == [resolved, resolved + ".last-good", resolved + ".bak"]
    assert primary_seen_during_backup == [v2, v2]
    assert link.is_symlink()
    expected = (json.dumps(v2, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    assert actual.read_bytes() == expected
    for suffix in BACKUPS:
        bak = Path(f"{actual}{suffix}")
        assert bak.read_bytes() == expected
        if os.name == "posix":
            assert stat.S_IMODE(bak.stat().st_mode) == 0o600
    if os.name == "posix":
        assert stat.S_IMODE(actual.stat().st_mode) == 0o640
    assert list(tmp_path.glob(".openclaw-cfg-*")) == []


def test_backup_failure_after_primary_commit_preserves_v2_and_cleans_backup_temps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "openclaw.json"
    v1 = _seed_v1(cfg)
    real_replace = os.replace

    def fail_last_good(src, dst) -> None:
        if os.fspath(dst).endswith(".last-good"):
            raise OSError("backup write failed")
        real_replace(src, dst)

    monkeypatch.setattr(_common.os, "replace", fail_last_good)
    _common.atomic_write_config(cfg, {"version": 2})

    assert json.loads(cfg.read_text(encoding="utf-8")) == {"version": 2}
    assert json.loads(Path(f"{cfg}.last-good").read_text(encoding="utf-8")) == v1
    assert json.loads(Path(f"{cfg}.bak").read_text(encoding="utf-8")) == {"version": 2}
    assert list(tmp_path.glob(".openclaw-cfg-*")) == []

    def interrupt_bak(src, dst) -> None:
        if os.fspath(dst).endswith(".bak"):
            raise KeyboardInterrupt("backup interrupted")
        real_replace(src, dst)

    monkeypatch.setattr(_common.os, "replace", interrupt_bak)
    with pytest.raises(KeyboardInterrupt, match="backup interrupted"):
        _common.atomic_write_config(cfg, {"version": 3})

    assert json.loads(cfg.read_text(encoding="utf-8")) == {"version": 3}
    assert list(tmp_path.glob(".openclaw-cfg-*")) == []


@pytest.mark.parametrize(
    "bad_payload",
    [{"token": "\ud800"}, {"\udfff": "value"}, {"nested": ["ok", "bad\ud83d"]}],
    ids=["surrogate-value", "surrogate-key", "surrogate-nested"],
)
def test_lone_surrogate_raises_value_error_before_mkstemp_or_mkdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_payload: dict
) -> None:
    existing = tmp_path / "openclaw.json"
    v1 = _seed_v1(existing)
    nested_new = tmp_path / "uncreated" / "openclaw.json"
    mkstemp_calls: list[tuple] = []
    real_mkstemp = tempfile.mkstemp

    def track_mkstemp(*args, **kwargs):
        mkstemp_calls.append((args, kwargs))
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkstemp", track_mkstemp)
    with pytest.raises(ValueError):
        _common.atomic_write_config(existing, bad_payload)
    with pytest.raises(ValueError):
        _common.atomic_write_config(nested_new, bad_payload)

    assert mkstemp_calls == []
    assert not nested_new.parent.exists()
    _assert_v1_intact(existing, v1)


@pytest.mark.parametrize(
    "bad_timeout",
    [
        0, -5, -0.0, float("nan"), float("inf"), float("-inf"),
        True, False, _common.MAX_ENV_TIMEOUT_S + 1.0, 10**400, "10", None,
    ],
    ids=[
        "zero", "neg", "neg-zero", "nan", "inf", "neg-inf",
        "bool-true", "bool-false", "over-max", "overflow-int", "str", "none",
    ],
)
def test_init_config_defaults_rejects_invalid_timeout_before_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_timeout: object
) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text("{}\n", encoding="utf-8")
    run_calls: list[tuple] = []

    def record_run(cmd, **kwargs):
        run_calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(_common.subprocess, "run", record_run)
    with pytest.raises(ValueError, match="timeout"):
        _common.init_config_defaults(cfg, timeout=bad_timeout)  # type: ignore[arg-type]
    assert run_calls == []

    for valid_timeout in (0.25, 5, _common.MAX_ENV_TIMEOUT_S):
        _common.init_config_defaults(cfg, timeout=valid_timeout)
    assert [kw["timeout"] for _, kw in run_calls] == [0.25, 5, _common.MAX_ENV_TIMEOUT_S]
    assert type(run_calls[1][1]["timeout"]) is int
