"""Package paths and file types accepted by asset verification."""

import hashlib
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from agent_sec_cli.asset_verify import verifier
from agent_sec_cli.asset_verify.errors import ErrUnexpectedFile
from agent_sec_cli.asset_verify.verifier import (
    verify_manifest_hashes,
    verify_skill,
)


@pytest.mark.parametrize(
    "path",
    ["", "../item", "/item", "C:/item", "dir\\item", "dir//item", "./item", "dir/"],
)
def test_noncanonical_manifest_path(tmp_path, path):
    with pytest.raises(ErrUnexpectedFile):
        verify_manifest_hashes(
            str(tmp_path), {"files": [{"path": path, "hash": ""}]}, "skill"
        )


@pytest.mark.parametrize("kind", ["file_link", "directory_link", "fifo"])
@pytest.mark.parametrize("declared", [True, False])
def test_package_entries_must_be_regular(tmp_path, kind, declared):
    root = tmp_path / "skill"
    root.mkdir()
    entry = root / "entry"
    path = "entry"
    if kind == "file_link":
        target = tmp_path / "target"
        target.touch()
        entry.symlink_to(target)
    elif kind == "directory_link":
        entry.symlink_to(tmp_path, target_is_directory=True)
        path = "entry/item"
    else:
        os.mkfifo(entry)
    files = [{"path": path, "hash": ""}] if declared else []
    with pytest.raises(ErrUnexpectedFile):
        verify_manifest_hashes(str(root), {"files": files}, root.name)


def test_signing_directory_link(tmp_path):
    root = tmp_path / "skill"
    root.mkdir()
    (root / ".skill-meta").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ErrUnexpectedFile):
        verify_skill(str(root), [])


def _skill_manifest(root):
    root.mkdir()
    content = b"skill"
    (root / "SKILL.md").write_bytes(content)
    return {
        "files": [{"path": "SKILL.md", "hash": hashlib.sha256(content).hexdigest()}]
    }


@pytest.mark.parametrize("replacement", ["symlink", "directory"])
def test_directory_replaced_before_descent(tmp_path, monkeypatch, replacement):
    root = tmp_path / "skill"
    manifest = _skill_manifest(root)
    extra = root / "extra"
    extra.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    real_stat = os.stat
    replaced = False

    def swap_after_stat(name, *args, **kwargs):
        nonlocal replaced
        result = real_stat(name, *args, **kwargs)
        if (
            not replaced
            and name == "extra"
            and kwargs.get("dir_fd") is not None
            and kwargs.get("follow_symlinks") is False
        ):
            replaced = True
            extra.rmdir()
            if replacement == "symlink":
                (outside / "unsigned.txt").touch()
                extra.symlink_to(outside, target_is_directory=True)
            else:
                # Pre-created and empty: only the identity check can detect the swap.
                outside.rename(extra)
        return result

    monkeypatch.setattr(os, "stat", swap_after_stat)
    with pytest.raises(ErrUnexpectedFile, match="extra"):
        verify_manifest_hashes(str(root), manifest, root.name)
    assert replaced


def test_duplicate_manifest_path(tmp_path):
    root = tmp_path / "skill"
    manifest = _skill_manifest(root)
    manifest["files"].append(manifest["files"][0].copy())
    with pytest.raises(ErrUnexpectedFile, match="SKILL.md"):
        verify_manifest_hashes(str(root), manifest, root.name)


def test_signed_manifest_snapshot(tmp_path, monkeypatch):
    root = tmp_path / "skill"
    manifest = _skill_manifest(root)
    meta = root / ".skill-meta"
    meta.mkdir()
    source = meta / "Manifest.json"
    original = json.dumps(manifest).encode()
    source.write_bytes(original)
    (meta / ".skill.sig").write_bytes(b"signature")

    def verify_snapshot(manifest_path, sig_path, trusted_keys, skill_name):
        source.write_text('{"files":[]}', encoding="utf-8")
        assert Path(manifest_path).read_bytes() == original
        assert Path(sig_path).read_bytes() == b"signature"
        return True

    check_hashes = Mock(wraps=verify_manifest_hashes)
    monkeypatch.setattr(verifier, "verify_signature", verify_snapshot)
    monkeypatch.setattr(verifier, "verify_manifest_hashes", check_hashes)
    assert verify_skill(str(root), []) == (True, root.name)
    assert source.read_bytes() != original
    check_hashes.assert_called_once_with(str(root), manifest, root.name)


def test_skill_root_link(tmp_path):
    root = tmp_path / "skill"
    target = tmp_path / "target"
    target.mkdir()
    root.symlink_to(target, target_is_directory=True)
    with pytest.raises(ErrUnexpectedFile):
        verifier.collect_signed_file_paths(str(root))
    with pytest.raises(ErrUnexpectedFile):
        verify_skill(str(root), [])


def test_intermediate_directory_link(tmp_path):
    root = tmp_path / "skill"
    root.mkdir()
    (tmp_path / "file.txt").touch()
    (root / "sub").symlink_to(tmp_path, target_is_directory=True)
    entry = {"path": "sub/file.txt", "hash": hashlib.sha256(b"").hexdigest()}
    with pytest.raises(ErrUnexpectedFile, match="sub/file.txt"):
        verify_manifest_hashes(str(root), {"files": [entry]}, root.name)


@pytest.mark.parametrize("name", ["Manifest.json", ".skill.sig"])
def test_metadata_file_link(tmp_path, name):
    root = tmp_path / "skill"
    meta = root / ".skill-meta"
    meta.mkdir(parents=True)
    target = tmp_path / "target"
    target.touch()
    if name == ".skill.sig":
        (meta / "Manifest.json").write_bytes(b"{}")
    (meta / name).symlink_to(target)
    with pytest.raises(ErrUnexpectedFile, match=name):
        verify_skill(str(root), [])
