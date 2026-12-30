"""SemVer validation tests for the SkillFS raw release verifier."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "packaging"
    / "raw"
    / "verify-release.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("skillfs_verify_release", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module()


def _fixture(tmp_path: Path, version: object, contract_version: object | None = None):
    root = tmp_path / "source"
    (root / "packaging/anolisa/rpm").mkdir(parents=True)
    (root / "docs/skills/skillfs-mount").mkdir(parents=True)
    (root / "docs/skills/skillfs-mount/SKILL.md").write_text(
        "# SkillFS mount\n", encoding="utf-8"
    )
    if isinstance(version, str):
        cargo_version = f'"{version}"'
    else:
        cargo_version = str(version).lower()
    (root / "Cargo.toml").write_text(
        f"[workspace.package]\nversion = {cargo_version}\n", encoding="utf-8"
    )
    contract_version_value = version if contract_version is None else contract_version
    if isinstance(contract_version_value, str):
        contract_version_text = f'"{contract_version_value}"'
    else:
        contract_version_text = str(contract_version_value).lower()
    contract = root / "component.toml"
    contract.write_text(
        "[component]\n"
        'name = "skillfs"\n'
        f"version = {contract_version_text}\n"
        "[component.platform]\n"
        'os = ["linux"]\n'
        'arch = ["x86_64"]\n'
        "[component.layout]\n"
        'modes = ["system"]\n',
        encoding="utf-8",
    )
    (root / "packaging/anolisa/rpm/component.toml").write_text(
        "[component]\n"
        'name = "skillfs"\n'
        f"version = {contract_version_text}\n",
        encoding="utf-8",
    )
    return root, contract


@pytest.mark.parametrize(
    "version",
    [
        "0.7.1",
        "0.9.0-rc.1",
        "1.2.3+build.5",
        "1.2.3-0A",
        "1.2.3-0",
        "1.2.3-alpha.1+exp.sha.5114f85",
    ],
)
def test_valid_semver_versions_are_accepted(tmp_path: Path, version: str) -> None:
    root, contract = _fixture(tmp_path, version)
    assert MOD.verify(root, contract, "linux", "x86_64") == version


@pytest.mark.parametrize(
    "version",
    [
        "01.2.3",
        "1.02.3",
        "1.2.03",
        "1.2.3-..",
        "1.2.3+..",
        "1.2.3-01",
        "1.2.3-alpha.01",
        "1.2.3-",
        "1.2.3+",
        "1.2.3-alpha..1",
        "1.2.3+build..1",
        "1.2",
        "1.2.3.4",
    ],
)
def test_malformed_semver_versions_are_rejected(
    tmp_path: Path, version: str
) -> None:
    root, contract = _fixture(tmp_path, version)
    with pytest.raises(ValueError, match="invalid workspace version"):
        MOD.verify(root, contract, "linux", "x86_64")


def test_non_string_version_is_rejected(tmp_path: Path) -> None:
    root, contract = _fixture(tmp_path, 123)
    with pytest.raises(ValueError, match="invalid workspace version"):
        MOD.verify(root, contract, "linux", "x86_64")


def test_contract_identity_mismatch_still_rejected(tmp_path: Path) -> None:
    root, contract = _fixture(tmp_path, "0.7.1", contract_version="0.7.2")
    with pytest.raises(ValueError, match="raw contract identity"):
        MOD.verify(root, contract, "linux", "x86_64")
