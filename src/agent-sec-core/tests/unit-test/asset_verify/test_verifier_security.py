"""Regression tests for asset verification path and file-type safety."""

import hashlib
import json
import os
from pathlib import Path

import pytest

from agent_sec_cli.asset_verify import verifier
from agent_sec_cli.asset_verify.errors import ErrUnexpectedFile

HAS_SECURE_OPEN_SUPPORT = (
    hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
    and os.open in os.supports_dir_fd
)


def _make_skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    skill = tmp_path / "sample-skill"
    metadata = skill / ".skill-meta"
    metadata.mkdir(parents=True)

    content = b"print('verified')\n"
    (skill / "main.py").write_bytes(content)
    manifest = {
        "version": "0.1",
        "skill_name": skill.name,
        "algorithm": "SHA256",
        "files": [
            {
                "path": "main.py",
                "hash": hashlib.sha256(content).hexdigest(),
            }
        ],
    }
    (metadata / "Manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (metadata / ".skill.sig").write_bytes(b"test signature")
    monkeypatch.setattr(verifier, "verify_signature", lambda *args: True)
    return skill


@pytest.mark.skipif(not HAS_SECURE_OPEN_SUPPORT, reason="requires POSIX openat support")
def test_valid_package_verifies_signature_and_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = _make_skill(tmp_path, monkeypatch)
    signature_inputs: list[tuple[bytes, bytes]] = []

    def verify_signature(
        manifest_path: str, signature_path: str, *_args: object
    ) -> bool:
        signature_inputs.append(
            (Path(manifest_path).read_bytes(), Path(signature_path).read_bytes())
        )
        return True

    monkeypatch.setattr(verifier, "verify_signature", verify_signature)

    assert verifier.verify_skill(str(skill), ["trusted-key"])
    assert signature_inputs == [
        ((skill / ".skill-meta" / "Manifest.json").read_bytes(), b"test signature")
    ]


@pytest.mark.parametrize(
    "manifest_path",
    ["", "a//b", ".", "..", "../escape", "/etc/passwd", r"a\b", "C:foo"],
)
def test_manifest_rejects_unsafe_paths(tmp_path: Path, manifest_path: str) -> None:
    (tmp_path / "valid.txt").write_text("ok", encoding="utf-8")
    manifest = {"files": [{"path": manifest_path, "hash": "unused"}]}

    with pytest.raises(ErrUnexpectedFile):
        verifier.verify_manifest_hashes(str(tmp_path), manifest, "sample-skill")


def test_manifest_rejects_duplicate_file_entries(tmp_path: Path) -> None:
    (tmp_path / "file.txt").write_text("ok", encoding="utf-8")
    manifest = {
        "files": [
            {"path": "file.txt", "hash": "unused"},
            {"path": "file.txt", "hash": "unused"},
        ]
    }

    with pytest.raises(ErrUnexpectedFile):
        verifier.verify_manifest_hashes(str(tmp_path), manifest, "sample-skill")


@pytest.mark.skipif(not HAS_SECURE_OPEN_SUPPORT, reason="requires POSIX openat support")
def test_manifest_parser_rejects_duplicate_json_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = _make_skill(tmp_path, monkeypatch)
    manifest_path = skill / ".skill-meta" / "Manifest.json"
    manifest_path.write_text('{"files": [], "files": []}', encoding="utf-8")

    with pytest.raises(ErrUnexpectedFile):
        verifier.verify_skill(str(skill), [])


@pytest.mark.skipif(not HAS_SECURE_OPEN_SUPPORT, reason="requires POSIX openat support")
def test_symlinked_package_root_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = _make_skill(tmp_path, monkeypatch)
    package_link = tmp_path / "package-link"
    package_link.symlink_to(skill, target_is_directory=True)

    with pytest.raises(ErrUnexpectedFile):
        verifier.verify_skill(str(package_link), [])


@pytest.mark.skipif(not HAS_SECURE_OPEN_SUPPORT, reason="requires POSIX openat support")
def test_symlinked_manifest_parent_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = _make_skill(tmp_path, monkeypatch)
    metadata = skill / ".skill-meta"
    moved_metadata = tmp_path / "moved-meta"
    metadata.rename(moved_metadata)
    metadata.symlink_to(moved_metadata, target_is_directory=True)

    with pytest.raises(ErrUnexpectedFile):
        verifier.verify_skill(str(skill), [])


@pytest.mark.skipif(not HAS_SECURE_OPEN_SUPPORT, reason="requires POSIX openat support")
def test_symlinked_declared_file_is_rejected(tmp_path: Path) -> None:
    external_file = tmp_path / "external.txt"
    external_file.write_text("outside", encoding="utf-8")
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "payload.txt").symlink_to(external_file)
    manifest = {"files": [{"path": "payload.txt", "hash": "unused"}]}

    with pytest.raises(ErrUnexpectedFile):
        verifier.verify_manifest_hashes(str(skill), manifest, "sample-skill")


@pytest.mark.skipif(not HAS_SECURE_OPEN_SUPPORT, reason="requires POSIX openat support")
def test_symlinked_declared_parent_directory_is_rejected(tmp_path: Path) -> None:
    external_dir = tmp_path / "external"
    external_dir.mkdir()
    (external_dir / "payload.txt").write_text("outside", encoding="utf-8")
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "linked-dir").symlink_to(external_dir, target_is_directory=True)
    manifest = {"files": [{"path": "linked-dir/payload.txt", "hash": "unused"}]}

    with pytest.raises(ErrUnexpectedFile):
        verifier.verify_manifest_hashes(str(skill), manifest, "sample-skill")


@pytest.mark.parametrize(
    "metadata_name", [".skill-meta", "Manifest.json", ".skill.sig"]
)
@pytest.mark.skipif(not HAS_SECURE_OPEN_SUPPORT, reason="requires POSIX openat support")
def test_symlinked_signature_metadata_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    metadata_name: str,
) -> None:
    skill = _make_skill(tmp_path, monkeypatch)
    metadata = skill / ".skill-meta"
    if metadata_name == ".skill-meta":
        moved_metadata = tmp_path / "moved-meta"
        metadata.rename(moved_metadata)
        metadata.symlink_to(moved_metadata, target_is_directory=True)
    else:
        file_path = metadata / metadata_name
        moved_file = tmp_path / metadata_name
        file_path.rename(moved_file)
        file_path.symlink_to(moved_file)

    with pytest.raises(ErrUnexpectedFile):
        verifier.verify_skill(str(skill), [])


@pytest.mark.skipif(not HAS_SECURE_OPEN_SUPPORT, reason="requires POSIX openat support")
def test_collect_rejects_undeclared_symlink(tmp_path: Path) -> None:
    skill = tmp_path / "skill"
    skill.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    (skill / "linked.txt").symlink_to(outside)

    with pytest.raises(ErrUnexpectedFile):
        verifier.collect_signed_file_paths(str(skill))


@pytest.mark.skipif(
    not HAS_SECURE_OPEN_SUPPORT or not hasattr(os, "mkfifo"),
    reason="FIFO files require POSIX openat support",
)
def test_collect_rejects_undeclared_fifo(tmp_path: Path) -> None:
    skill = tmp_path / "skill"
    skill.mkdir()
    os.mkfifo(skill / "pipe")

    with pytest.raises(ErrUnexpectedFile):
        verifier.collect_signed_file_paths(str(skill))
