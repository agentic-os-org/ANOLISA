"""Package paths and file types accepted by asset verification."""

import os

import pytest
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
