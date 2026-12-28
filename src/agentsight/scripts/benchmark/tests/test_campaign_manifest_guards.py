"""Guard campaign identity, publication and optional host probes."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "campaign"))

import aggregate_report
import campaign_manifest as manifest
from test_benchmark import campaign_data

CONFIG = {"cmdline": {"allow": [{"rule": ["*python*", "*mock_llm_server.py*"]}]}}
GOVERNOR = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
MEMORY = Path("/proc/meminfo")
CGROUP = Path("/proc/self/cgroup")


@pytest.fixture
def campaign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, dict[str, Any]]:
    monkeypatch.setattr(manifest, "command_output", lambda command: None)
    binary = tmp_path / "binary"
    binary.write_bytes(b"benchmark")
    config = tmp_path / "config.json"
    config.write_text(json.dumps(CONFIG), encoding="utf-8")
    data: dict[str, Any] = {
        "versions": {
            "base": {
                "binary": str(binary),
                "config": str(config),
                "db": str(tmp_path / "run.db"),
            }
        },
        "thresholds": {"rate": 0.75},
    }
    source = tmp_path / "campaign.json"
    source.write_text(json.dumps(data), encoding="utf-8")
    return source, data


def test_bom_config_is_observed_and_frozen(
    campaign: tuple[Path, dict[str, Any]],
) -> None:
    source, data = campaign
    path = Path(data["versions"]["base"]["config"])
    path.write_text(json.dumps(CONFIG), encoding="utf-8-sig")
    assert manifest.read_json(path) == CONFIG
    assert manifest.observes_mock_server(path)
    frozen = manifest.frozen_inputs(source, data)
    assert (
        frozen["versions"]["base"]["config_sha256"]
        == hashlib.sha256(path.read_bytes()).hexdigest()
    )


@pytest.mark.parametrize(("start", "end"), [("[", "]"), ('{"child":', "}")])
@pytest.mark.parametrize("depth", [16, 128, 129, 512, 1500])
def test_depth_limit_includes_unrelated_metadata(
    tmp_path: Path, start: str, end: str, depth: int
) -> None:
    path = tmp_path / "config.json"
    extra = start * (depth - 1) + '"{[literal]}"' + end * (depth - 1)
    path.write_text(
        json.dumps(CONFIG)[:-1] + ',"extra":' + extra + "}", encoding="utf-8"
    )
    if depth <= 128:
        assert manifest.observes_mock_server(path)
        assert manifest.read_json(path)["cmdline"] == CONFIG["cmdline"]
    else:
        assert not manifest.observes_mock_server(path)
        with pytest.raises(ValueError):
            manifest.read_json(path)


def test_decoder_recursion_is_a_controlled_error(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("{}")
    with patch.object(json, "loads", side_effect=RecursionError):
        with pytest.raises(ValueError):
            manifest.read_json(path)
        assert not manifest.observes_mock_server(path)


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999", "-1e999"])
def test_nonfinite_numbers_in_config_are_invalid(tmp_path: Path, number: str) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(CONFIG)[:-1] + ',"extra":' + number + "}")
    with pytest.raises(ValueError):
        manifest.read_json(path)
    assert not manifest.observes_mock_server(path)


@pytest.mark.parametrize("number", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize("existing", [False, True])
def test_nonfinite_output_leaves_no_partial_files(
    tmp_path: Path, number: float, existing: bool
) -> None:
    path = tmp_path / "result.json"
    if existing:
        path.write_bytes(b"original")
    with pytest.raises(ValueError):
        manifest.write_json(path, {"nested": [{"value": number}]})
    assert list(tmp_path.iterdir()) == ([path] if existing else [])
    if existing:
        assert path.read_bytes() == b"original"


def test_depth_limit_is_symmetric_on_publication(tmp_path: Path) -> None:
    data: dict[str, Any] = {}
    for _ in range(128):
        data = {"key": data}
    with pytest.raises(ValueError):
        manifest.write_json(tmp_path / "deep.json", data)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "kind", ["file-link", "dangling", "parent", "directory", "fifo"]
)
def test_refuse_unsafe_publication_paths(tmp_path: Path, kind: str) -> None:
    outside = tmp_path / "external"
    outside.mkdir()
    sentinel = outside / "artifact.json"
    sentinel.write_bytes(b"keep")
    sentinel.chmod(0o600)
    path = tmp_path / "artifact.json"
    if kind == "parent":
        parent = tmp_path / "link"
        parent.symlink_to(outside, target_is_directory=True)
        path = parent / path.name
    elif kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.symlink_to(sentinel if kind == "file-link" else outside / "missing")
    with (
        patch.object(Path, "chmod", autospec=True) as chmod,
        pytest.raises((ValueError, OSError)),
    ):
        manifest.write_json(path, {"version": "new"})
    chmod.assert_not_called()
    assert list(outside.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"keep"
    assert not list(tmp_path.rglob("*.tmp"))
    if kind in ("file-link", "dangling"):
        assert path.is_symlink()


def test_create_new_directories_under_literal_tmp() -> None:
    with TemporaryDirectory(dir="/tmp") as scratch:
        root = Path("/tmp") / Path(scratch).name
        root.rmdir()  # Make /tmp the first existing ancestor, including on macOS.
        path = root / "nested/results/manifest.json"
        manifest.write_json(path, {"ok": 1})
        assert manifest.read_json(path) == {"ok": 1}
        assert all(not directory.is_symlink() for directory in path.parents[:3])


@pytest.mark.parametrize("child", ["nested/out.json", "a/b/out.json"])
@pytest.mark.parametrize("existing", [False, True])
def test_linked_ancestor_blocks_publication_before_mkdir(
    tmp_path: Path, child: str, existing: bool
) -> None:
    outside = tmp_path / "outside"
    target = (outside / child).parent if existing else outside
    target.mkdir(parents=True)
    link = tmp_path / "parent_link"
    link.symlink_to(outside, target_is_directory=True)
    with (
        patch.object(Path, "mkdir", autospec=True, side_effect=Path.mkdir) as mkdir,
        pytest.raises(ValueError, match="expected a real directory"),
    ):
        manifest.write_json(link / child, {"ok": 1})
    mkdir.assert_not_called()
    assert not list(target.iterdir())


@pytest.mark.parametrize("kind", ["ancestor", "parent", "file", "dangling"])
def test_literal_tmp_rejects_user_links(kind: str) -> None:
    with TemporaryDirectory(dir="/tmp") as scratch:
        root = Path("/tmp") / Path(scratch).name
        outside = root / "outside"
        outside.mkdir()
        sentinel = outside / "manifest.json"
        sentinel.write_bytes(b"original")
        path = root / "out/manifest.json"
        if kind in ("ancestor", "parent"):
            link = path.parent
            link.symlink_to(outside, target_is_directory=True)
            if kind == "ancestor":
                path = link / "nested/manifest.json"
        else:
            path.parent.mkdir()
            link = path
            link.symlink_to(sentinel if kind == "file" else outside / "missing")
        with pytest.raises(ValueError):
            manifest.write_json(path, {"ok": 1})
        assert link.is_symlink()
        assert sentinel.read_bytes() == b"original"
        assert list(outside.iterdir()) == [sentinel]


@pytest.mark.parametrize("kind", ["file", "dangling"])
def test_invalid_ancestor_blocks_creation(tmp_path: Path, kind: str) -> None:
    ancestor = tmp_path / "ancestor"
    if kind == "file":
        ancestor.touch()
    else:
        ancestor.symlink_to(tmp_path / "absent")
    with pytest.raises(ValueError):
        manifest.write_json(ancestor / "new/child/manifest.json", {})
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("child", ["data.json", "nested/data.json"])
def test_link_appearing_during_parent_creation_is_rejected(
    tmp_path: Path, child: str
) -> None:
    outside = tmp_path / "external"
    outside.mkdir()
    parent = tmp_path / "new"

    def insert_link(path: Path, **kwargs: Any) -> None:
        assert path == parent
        path.symlink_to(outside, target_is_directory=True)

    with patch.object(Path, "mkdir", insert_link), pytest.raises(ValueError):
        manifest.write_json(parent / child, {"version": 1})
    assert not list(outside.iterdir())


def test_existing_linked_manifest_cannot_authorize_resume(
    campaign: tuple[Path, dict[str, Any]],
) -> None:
    source, data = campaign
    external = source.with_name("external.json")
    external.write_text(json.dumps({"frozen": manifest.frozen_inputs(source, data)}))
    results = source.parent / "results"
    results.mkdir()
    output = results / "manifest.json"
    output.symlink_to(external)
    with pytest.raises(ValueError, match="regular output file"):
        manifest.ensure_manifest(results, source, data)
    assert output.is_symlink()


def test_preserves_output_permissions_and_syncs_once(tmp_path: Path) -> None:
    path = tmp_path / "new/child/data.json"
    manifest.write_json(path, {"test": 1})
    path.chmod(0o640)
    with patch.object(os, "fsync", wraps=os.fsync) as sync:
        manifest.write_json(path, {"test": 2})
    sync.assert_called_once()
    assert path.stat().st_mode & 0o777 == 0o640
    assert manifest.read_json(path) == {"test": 2}


@pytest.mark.parametrize(
    "versions", [None, False, 1, [], ["base"], "base", {}, {"base": None}]
)
def test_versions_must_be_populated(
    campaign: tuple[Path, dict[str, Any]], versions: Any
) -> None:
    source, data = campaign
    data["versions"] = versions
    with pytest.raises(ValueError):
        manifest.frozen_inputs(source, data)


def test_missing_versions_fails_closed(campaign: tuple[Path, dict[str, Any]]) -> None:
    source, data = campaign
    del data["versions"]
    with pytest.raises(ValueError, match="versions"):
        manifest.frozen_inputs(source, data)


def test_optional_digest_and_required_campaign_are_distinct(
    campaign: tuple[Path, dict[str, Any]],
) -> None:
    source, data = campaign
    frozen = manifest.frozen_inputs(source, data)
    assert frozen["campaign"] == str(source.resolve())
    assert frozen["campaign_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    source.unlink()
    assert manifest.sha256(source) is None
    with pytest.raises((FileNotFoundError, ValueError)):
        manifest.frozen_inputs(source, data)


@pytest.mark.parametrize("kind", ["directory", "link", "dangling", "fifo"])
def test_campaign_path_must_be_a_regular_file(
    campaign: tuple[Path, dict[str, Any]], kind: str
) -> None:
    source, data = campaign
    path = source.with_name("candidate.json")
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.symlink_to(source if kind == "link" else source.with_name("missing"))
    with pytest.raises((FileNotFoundError, ValueError)):
        manifest.frozen_inputs(path, data)


@pytest.mark.parametrize("label", ["campaign", "binary", "config", "source_config"])
@pytest.mark.parametrize("kind", ["ancestor", "link", "dangling"])
def test_linked_inputs_are_rejected_before_reading(
    campaign: tuple[Path, dict[str, Any]], label: str, kind: str
) -> None:
    source, data = campaign
    outside = source.parent / "outside"
    target = outside / "nested/config.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(CONFIG), encoding="utf-8")
    link = source.with_name("link")
    if kind == "ancestor":
        link.symlink_to(outside, target_is_directory=True)
        path = link / "nested/config.json"
    else:
        link.symlink_to(target if kind == "link" else outside / "missing")
        path = link
    if label == "campaign":
        source = path
    else:
        data["versions"]["base"][label] = str(path)
    with (
        patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened,
        pytest.raises(ValueError),
    ):
        manifest.frozen_inputs(source, data)
    opened.assert_not_called()


@pytest.mark.parametrize("specified", [True, False])
def test_source_metadata_remains_optional(
    campaign: tuple[Path, dict[str, Any]], specified: bool
) -> None:
    source, data = campaign
    if specified:
        data["versions"]["base"]["source_config"] = None
    version = manifest.frozen_inputs(source, data)["versions"]["base"]
    assert version["source_config"] is None
    assert version["source_config_sha256"] is None


@pytest.mark.parametrize(
    "kind", ["missing", "directory", "link", "dangling", "fifo", "empty", "invalid"]
)
def test_explicit_source_requires_a_regular_file(
    campaign: tuple[Path, dict[str, Any]], kind: str
) -> None:
    source, data = campaign
    path = source.with_name("source.json")
    if kind == "directory":
        path.mkdir()
    elif kind == "link":
        path.symlink_to(source)
    elif kind == "dangling":
        path.symlink_to(source.with_name("missing"))
    elif kind == "fifo":
        os.mkfifo(path)
    data["versions"]["base"]["source_config"] = {"empty": "", "invalid": False}.get(
        kind, str(path)
    )
    with pytest.raises((FileNotFoundError, ValueError)):
        manifest.frozen_inputs(source, data)


@pytest.mark.parametrize("label", ["campaign", "binary", "config", "source_config"])
@pytest.mark.parametrize("failure", [None, PermissionError("unreadable")])
def test_unavailable_input_hash_stops_freeze(
    campaign: tuple[Path, dict[str, Any]], label: str, failure: Exception | None
) -> None:
    source, data = campaign
    config = source.with_name("source.json")
    config.write_text("{}")
    version = data["versions"]["base"]
    version["source_config"] = str(config)
    unavailable = source if label == "campaign" else Path(version[label])
    original = manifest.sha256

    def digest(path: Path) -> str | None:
        if path == unavailable:
            if failure:
                raise failure
            return None
        return original(path)

    with (
        patch.object(manifest, "sha256", digest),
        pytest.raises(ValueError, match=label),
    ):
        manifest.frozen_inputs(source, data)


def test_source_drift_is_detected_and_failed_freeze_can_retry(
    campaign: tuple[Path, dict[str, Any]],
) -> None:
    source, data = campaign
    path = source.with_name("source.json")
    results = source.parent / "results"
    data["versions"]["base"]["source_config"] = str(path)
    path.write_bytes(b"first")
    data["thresholds"]["rate"] = math.nan
    with pytest.raises(ValueError):
        manifest.ensure_manifest(results, source, data)
    output = results / "manifest.json"
    assert not output.exists()
    data["thresholds"]["rate"] = 0.75
    manifest.ensure_manifest(results, source, data)
    before = output.read_bytes()
    version = json.loads(before)["frozen"]["versions"]["base"]
    assert version["source_config"] == str(path.resolve())
    assert version["source_config_sha256"] == hashlib.sha256(b"first").hexdigest()
    manifest.ensure_manifest(results, source, data)
    assert before == output.read_bytes()
    path.write_bytes(b"second")
    with pytest.raises(ValueError, match="changed after freeze"):
        manifest.ensure_manifest(results, source, data)
    assert output.read_bytes() == before


@pytest.mark.parametrize("unavailable", [None, MEMORY, CGROUP, GOVERNOR])
@pytest.mark.parametrize("error", [PermissionError, FileNotFoundError, OSError])
def test_host_probes_are_independent_utf8_reads(
    campaign: tuple[Path, dict[str, Any]],
    unavailable: Path | None,
    error: type[OSError],
) -> None:
    probes = {
        MEMORY: "MemFree: 12 kB\nMemTotal:    32768 kB\n",
        CGROUP: "0::/容器\n",
        GOVERNOR: "powersave\n",
    }
    original = Path.read_text
    visited = set()

    def read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path in probes:
            visited.add(path)
            assert kwargs["encoding"] == "utf-8"
            if path == unavailable:
                raise error("unavailable")
            return probes[path]
        return original(path, *args, **kwargs)

    with patch.object(Path, "read_text", read):
        host = manifest.environment_manifest(*campaign)["host"]
    assert visited == set(probes)
    assert host["memory_total"] == (None if unavailable == MEMORY else "32768 kB")
    assert host["cgroup"] == (None if unavailable == CGROUP else "0::/容器")
    assert host["cpu_governor"] == (None if unavailable == GOVERNOR else "powersave")


def test_missing_linux_interfaces_do_not_block_freeze(
    campaign: tuple[Path, dict[str, Any]],
) -> None:
    original_read = Path.read_text
    original_file = Path.is_file

    def read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path in (MEMORY, CGROUP, GOVERNOR):
            raise PermissionError
        return original_read(path, *args, **kwargs)

    def is_file(path: Path) -> bool:
        if path == Path("/sys/kernel/btf/vmlinux"):
            raise PermissionError
        return original_file(path)

    with patch.object(Path, "read_text", read), patch.object(Path, "is_file", is_file):
        host = manifest.environment_manifest(*campaign)["host"]
    assert all(host[key] is None for key in ("cpu_governor", "cgroup", "memory_total"))
    assert host["btf_available"] is False


def test_final_report_marks_unavailable_host_values(tmp_path: Path) -> None:
    data = campaign_data(tmp_path)
    source = tmp_path / "campaign.json"
    manifest.write_json(source, data)
    with (
        patch.object(manifest, "_host_text", return_value=None),
        patch.object(manifest, "command_output", return_value=None),
    ):
        environment = manifest.environment_manifest(source, data)
    host = environment["host"]
    assert all(host[key] is None for key in ("cpu_governor", "cgroup", "memory_total"))
    host["btf_available"] = False
    manifest.write_json(tmp_path / "manifest.json", environment)

    aggregate_report.write_final(tmp_path, data, [], {}, [], {}, {}, {})
    report = (tmp_path / "final-report.md").read_text(encoding="utf-8")
    assert "| 内存 | — |" in report
    assert "| CPU governor | — |" in report
    assert "| BTF | False |" in report
    assert "| None |" not in report
