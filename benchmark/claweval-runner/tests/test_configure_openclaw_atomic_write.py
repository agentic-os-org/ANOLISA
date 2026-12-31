"""Regression coverage for publishing the benchmark OpenClaw config."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "configure_openclaw.py"


def load_configure_openclaw() -> ModuleType:
    spec = importlib.util.spec_from_file_location("configure_openclaw", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_main_keeps_config_updates_and_output(tmp_path: Path, monkeypatch, capsys) -> None:
    module = load_configure_openclaw()
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "models": {
                    "providers": {
                        "fixture": {
                            "models": [{"id": "model-a", "contextWindow": 128000}]
                        }
                    }
                },
                "agents": {"defaults": {"params": {"temperature": 0.7}}},
                "gateway": {"port": 19000},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "OPENCLAW_CONFIG", config_path)

    module.main()

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    model = saved["models"]["providers"]["fixture"]["models"][0]
    assert model["contextWindow"] == 256000
    assert model["input"] == ["text", "image"]
    assert saved["agents"]["defaults"]["params"]["temperature"] == 0
    assert saved["gateway"]["port"] == 19000
    assert f"Updated {config_path}:" in capsys.readouterr().out
    assert list(tmp_path.glob(".openclaw.json.*.tmp")) == []


def test_partial_serialization_failure_preserves_original_and_cleans_temp(
    tmp_path: Path, monkeypatch
) -> None:
    module = load_configure_openclaw()
    config_path = tmp_path / "openclaw.json"
    original = b'{"keep": "the original bytes"}\n'
    config_path.write_bytes(original)

    def fail_after_partial_write(config, stream, **kwargs):
        stream.write('{"partial":')
        raise OSError("simulated write failure")

    monkeypatch.setattr(module.json, "dump", fail_after_partial_write)
    with pytest.raises(OSError, match="simulated write failure"):
        module.write_config_atomically({"new": True}, config_path)

    assert config_path.read_bytes() == original
    assert list(tmp_path.glob(".openclaw.json.*.tmp")) == []


def test_replace_failure_preserves_original_and_cleans_temp(
    tmp_path: Path, monkeypatch
) -> None:
    module = load_configure_openclaw()
    config_path = tmp_path / "openclaw.json"
    original = b'{"keep": "the original bytes"}'
    config_path.write_bytes(original)

    def fail_replace(source, target):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        module.write_config_atomically({"new": True}, config_path)

    assert config_path.read_bytes() == original
    assert list(tmp_path.glob(".openclaw.json.*.tmp")) == []


def test_atomic_replace_preserves_existing_mode_and_symlink(tmp_path: Path) -> None:
    if not hasattr(os, "symlink"):
        pytest.skip("symlinks are unavailable")

    module = load_configure_openclaw()
    target = tmp_path / "actual-config.json"
    target.write_text('{"old": true}', encoding="utf-8")
    target.chmod(0o640)
    link = tmp_path / "openclaw.json"
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")

    module.write_config_atomically({"new": True}, link)

    assert link.is_symlink()
    assert json.loads(target.read_text(encoding="utf-8")) == {"new": True}
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert list(tmp_path.glob(".actual-config.json.*.tmp")) == []


def _write_during_save(
    module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    config_path: Path | str,
    edit: object,
    *args: object,
) -> None:
    """Finish another writer's edit after the staged file has been flushed."""
    assert callable(edit)
    fsync = os.fsync

    def flush_then_edit(fd: int) -> None:
        fsync(fd)
        edit(*args)

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "fsync", flush_then_edit)
        with pytest.raises(OSError, match="changed"):
            module.write_config_atomically({"from": "first"}, config_path)


def test_writer_preserves_edits_during_flush(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_configure_openclaw()
    target = tmp_path / "openclaw.json"
    for newer in (b"", b'{"from":"another writer"}\n'):
        target.write_bytes(b'{"from":"original"}')
        _write_during_save(module, monkeypatch, target, target.write_bytes, newer)

        assert target.read_bytes() == newer
        assert list(tmp_path.iterdir()) == [target]


def test_writer_recognizes_a_new_inode_with_matching_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_configure_openclaw()
    target = tmp_path / "openclaw.json"
    incoming = tmp_path / "next.json"
    for newer in (b'{"id":1}', b'{"id":2}'):
        target.write_bytes(b'{"id":1}')
        before = target.stat()
        incoming.write_bytes(newer)
        os.utime(incoming, ns=(before.st_atime_ns, before.st_mtime_ns))
        replacement = incoming.stat()

        _write_during_save(module, monkeypatch, target, incoming.replace, target)

        assert os.path.samestat(replacement, target.stat())
        assert target.read_bytes() == newer
        assert list(tmp_path.iterdir()) == [target]


def test_writer_does_not_recreate_a_removed_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_configure_openclaw()
    for name in ("openclaw.json", "custom config.json"):
        target = tmp_path / name
        target.write_bytes(b"{}")
        _write_during_save(module, monkeypatch, str(target), target.unlink)
        assert list(tmp_path.iterdir()) == []


def test_first_save_keeps_a_file_created_while_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_configure_openclaw()
    for parent in (tmp_path, tmp_path / "new" / "profile"):
        target = parent / "openclaw.json"
        newer = b'{"profile":"new"}'
        _write_during_save(module, monkeypatch, target, target.write_bytes, newer)

        assert target.read_bytes() == newer
        assert list(parent.iterdir()) == [target]


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_writer_preserves_a_mode_change_during_flush(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_configure_openclaw()
    target = tmp_path / "openclaw.json"
    target.write_bytes(b"{}")
    for mode in (0o600, 0o400):
        target.chmod(0o640)
        _write_during_save(module, monkeypatch, target, target.chmod, mode)

        assert stat.S_IMODE(target.stat().st_mode) == mode
        assert target.read_bytes() == b"{}"
        assert list(tmp_path.iterdir()) == [target]


def test_first_save_rejects_a_late_broken_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_configure_openclaw()
    target = tmp_path / "openclaw.json"
    for name in ("missing.json", "missing/profile.json"):
        try:
            target.symlink_to(name)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
        target.unlink()

        _write_during_save(module, monkeypatch, target, target.symlink_to, name)

        assert target.readlink() == Path(name)
        assert list(tmp_path.iterdir()) == [target]
        target.unlink()


def test_writer_accepts_reads_while_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_configure_openclaw()
    target = tmp_path / "openclaw.json"
    fsync = os.fsync
    observed = []

    def read_during_flush(fd: int) -> None:
        fsync(fd)
        observed.append(json.loads(target.read_bytes()))

    monkeypatch.setattr(module.os, "fsync", read_during_flush)
    target.write_bytes(b'{"port":19000}')
    for port in (19001, 19002):
        module.write_config_atomically({"port": port}, target)
        assert observed[-1] == {"port": port - 1}
        assert json.loads(target.read_bytes()) == {"port": port}
        assert list(tmp_path.iterdir()) == [target]
