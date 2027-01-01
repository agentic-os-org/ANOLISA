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

"""Offline regression tests for save_env_snapshot symlink, base64, filename, and atomic write safety."""

from __future__ import annotations

import base64
import json
import os
import unicodedata
from pathlib import Path

import pytest

from ce_runner import sandbox


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def test_save_env_snapshot_rejects_symlink_and_non_dir_snapshot_dir(
    tmp_path: Path,
) -> None:
    # 1. Symlink pointing to an existing outside directory must be rejected.
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    trace_1 = tmp_path / "trial1.jsonl"
    snap_link = tmp_path / "trial1_snapshot"
    try:
        snap_link.symlink_to(outside_dir, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    snapshot = {
        "file:/work/shot.png": {"encoding": "base64", "content": _b64(b"PNG-DATA")}
    }
    with pytest.raises(ValueError, match="symlink"):
        sandbox.save_env_snapshot(snapshot, str(trace_1), "T001")
    assert list(outside_dir.iterdir()) == []

    # 2. Broken symlink at snapshot_dir must also be rejected.
    trace_2 = tmp_path / "trial2.jsonl"
    broken_link = tmp_path / "trial2_snapshot"
    broken_link.symlink_to(tmp_path / "missing_target_dir", target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        sandbox.save_env_snapshot(snapshot, str(trace_2), "T001")
    assert not (tmp_path / "missing_target_dir").exists()

    # 3. Existing regular file at snapshot_dir must be rejected cleanly.
    trace_3 = tmp_path / "trial3.jsonl"
    blocker = tmp_path / "trial3_snapshot"
    blocker.write_text("occupied", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        sandbox.save_env_snapshot(snapshot, str(trace_3), "T001")
    assert blocker.read_text(encoding="utf-8") == "occupied"


def test_save_env_snapshot_rejects_symlink_targets_without_clobbering(
    tmp_path: Path,
) -> None:
    # 1. Pre-existing symlink for an extracted binary artifact.
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"ORIGINAL-SECRET")
    trace_path = tmp_path / "trial_bin.jsonl"
    snapshot_dir = tmp_path / "trial_bin_snapshot"
    snapshot_dir.mkdir()
    artifact_link = snapshot_dir / "chart.png"
    try:
        artifact_link.symlink_to(victim)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    snapshot = {
        "file:/work/chart.png": {"encoding": "base64", "content": _b64(b"ATTACKER")}
    }
    with pytest.raises(ValueError, match="symlink"):
        sandbox.save_env_snapshot(snapshot, str(trace_path), "T001")

    assert victim.read_bytes() == b"ORIGINAL-SECRET"
    assert artifact_link.is_symlink()
    assert not list(snapshot_dir.glob("*.tmp"))

    # 2. Broken symlink for an extracted binary artifact must also be rejected.
    broken_target = tmp_path / "would_be_created.bin"
    trace_broken = tmp_path / "trial_broken.jsonl"
    broken_dir = tmp_path / "trial_broken_snapshot"
    broken_dir.mkdir()
    broken_link = broken_dir / "chart.png"
    broken_link.symlink_to(broken_target)

    with pytest.raises(ValueError, match="symlink"):
        sandbox.save_env_snapshot(snapshot, str(trace_broken), "T001")

    assert not broken_target.exists()
    assert broken_link.is_symlink()
    assert not list(broken_dir.glob("*.tmp"))

    # 3. Pre-existing symlink at env_snapshot.json must be rejected.
    victim_json = tmp_path / "victim.json"
    victim_json.write_text('{"keep":true}', encoding="utf-8")
    trace_json = tmp_path / "trial_json.jsonl"
    json_dir = tmp_path / "trial_json_snapshot"
    json_dir.mkdir()
    json_link = json_dir / "env_snapshot.json"
    json_link.symlink_to(victim_json)

    with pytest.raises(ValueError, match="symlink"):
        sandbox.save_env_snapshot(snapshot, str(trace_json), "T001")

    assert victim_json.read_text(encoding="utf-8") == '{"keep":true}'
    assert json_link.is_symlink()
    assert not list(json_dir.glob("*.tmp"))


def test_save_env_snapshot_uses_strict_base64_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(sandbox, "log", warnings.append)

    trace_path = tmp_path / "strict_b64.jsonl"
    # Without validate=True, Python's b64decode silently strips non-alphabet bytes
    # and decodes all three invalid payloads below into corrupt binary files.
    snapshot = {
        "file:/bad/bangs.png": {"encoding": "base64", "content": "!!!YWJj!!!"},
        "file:/bad/spaces.png": {"encoding": "base64", "content": "YW Jj"},
        "file:/bad/punct.png": {
            "encoding": "base64",
            "content": "not!valid!base64ab",
        },
        "file:/bad/unicode.png": {"encoding": "base64", "content": "中文YWJj"},
        "file:/good/valid.png": {"encoding": "base64", "content": _b64(b"CLEAN-PNG")},
    }

    out_json = Path(sandbox.save_env_snapshot(snapshot, str(trace_path), "T001"))
    snapshot_dir = out_json.parent

    assert out_json.is_file()
    assert (snapshot_dir / "valid.png").read_bytes() == b"CLEAN-PNG"
    for bad_name in ("bangs.png", "spaces.png", "punct.png", "unicode.png"):
        assert not (snapshot_dir / bad_name).exists(), f"corrupt artifact written: {bad_name}"
    assert len([msg for msg in warnings if "invalid base64" in msg.lower()]) == 4
    assert not list(snapshot_dir.glob("*.tmp"))


def test_save_env_snapshot_sanitizes_control_chars_and_windows_reserved_names(
    tmp_path: Path,
) -> None:
    trace_path = tmp_path / "sanitize.jsonl"
    snapshot = {
        "file:/work/CON.png": {"encoding": "base64", "content": _b64(b"con-img")},
        "file:/work/nul": {"encoding": "base64", "content": _b64(b"nul-raw")},
        "file:/work/LPT1.tar.gz": {"encoding": "base64", "content": _b64(b"lpt1")},
        "file:/work/com9.bin": {"encoding": "base64", "content": _b64(b"com9")},
        "file:/work/aux .txt": {"encoding": "base64", "content": _b64(b"aux-space")},
        "file:/work/bad\x00name.png": {"encoding": "base64", "content": _b64(b"nul-ch")},
        "file:/work/line\nbreak\r\t.png": {
            "encoding": "base64",
            "content": _b64(b"ctrl-ch"),
        },
        "file:/work/nel\x85shot.png": {"encoding": "base64", "content": _b64(b"nel-ch")},
        "file:/work/a:b*c?.png": {"encoding": "base64", "content": _b64(b"win-ch")},
        "file:/work/trailing.png...": {"encoding": "base64", "content": _b64(b"dots")},
        "file:/a/dup\n1.png": {"encoding": "base64", "content": _b64(b"dup-a")},
        "file:/b/dup\r1.png": {"encoding": "base64", "content": _b64(b"dup-b")},
        # Pure control / dot / whitespace basenames must be skipped entirely.
        "file:/skip/\x00\n\r": {"encoding": "base64", "content": _b64(b"skip-1")},
        "file:/skip/...": {"encoding": "base64", "content": _b64(b"skip-2")},
        "file:/skip/   ": {"encoding": "base64", "content": _b64(b"skip-3")},
    }

    out_json = Path(sandbox.save_env_snapshot(snapshot, str(trace_path), "T001"))
    snapshot_dir = out_json.parent

    expected = {
        "_CON.png": b"con-img",
        "_nul": b"nul-raw",
        "_LPT1.tar.gz": b"lpt1",
        "_com9.bin": b"com9",
        "_aux .txt": b"aux-space",
        "bad_name.png": b"nul-ch",
        "line_break__.png": b"ctrl-ch",
        "nel_shot.png": b"nel-ch",
        "a_b_c_.png": b"win-ch",
        "trailing.png": b"dots",
        "dup_1.png": b"dup-a",
        "dup_1_2.png": b"dup-b",
    }

    actual_files = {p.name for p in snapshot_dir.iterdir()}
    assert actual_files == {"env_snapshot.json", *expected.keys()}

    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    for name, content in expected.items():
        assert (snapshot_dir / name).read_bytes() == content
        assert not any(unicodedata.category(ch) == "Cc" for ch in name)
        assert name.split(".", 1)[0].strip(" ").upper() not in reserved

    saved_json = json.loads(out_json.read_text(encoding="utf-8"))
    assert "file:/work/CON.png" in saved_json
    assert saved_json["env_snapshot_id"] == snapshot_dir.name


def test_save_env_snapshot_writes_binaries_atomically_and_cleans_temp_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace_path = tmp_path / "atomic.jsonl"
    first_snap = {
        "file:/work/chart.png": {"encoding": "base64", "content": _b64(b"OLD-BYTES")}
    }
    out_json = Path(sandbox.save_env_snapshot(first_snap, str(trace_path), "T001"))
    snapshot_dir = out_json.parent
    chart = snapshot_dir / "chart.png"
    assert chart.read_bytes() == b"OLD-BYTES"

    # 1. Replace failure during binary write preserves old artifact and deletes temp file.
    real_replace = os.replace
    replaced_targets: list[Path] = []

    def fail_on_chart_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        dst_path = Path(dst)
        replaced_targets.append(dst_path)
        if dst_path == chart:
            raise OSError("simulated disk full")
        real_replace(src, dst)

    monkeypatch.setattr(sandbox.os, "replace", fail_on_chart_replace)
    second_snap = {
        "file:/work/chart.png": {"encoding": "base64", "content": _b64(b"NEW-BYTES")}
    }
    with pytest.raises(OSError, match="simulated disk full"):
        sandbox.save_env_snapshot(second_snap, str(trace_path), "T001")

    assert chart in replaced_targets
    assert chart.read_bytes() == b"OLD-BYTES"
    assert not list(snapshot_dir.glob("*.tmp"))

    # 2. Successful rewrite replaces both env_snapshot.json and chart.png atomically.
    succeeded_targets: list[Path] = []

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        succeeded_targets.append(Path(dst))
        real_replace(src, dst)

    monkeypatch.setattr(sandbox.os, "replace", spy_replace)
    sandbox.save_env_snapshot(second_snap, str(trace_path), "T001")

    assert out_json in succeeded_targets
    assert chart in succeeded_targets
    assert chart.read_bytes() == b"NEW-BYTES"
    assert not list(snapshot_dir.glob("*.tmp"))
