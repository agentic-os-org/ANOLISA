#!/usr/bin/env python3
"""Update or verify the checked-in COSH Skill lists against the release catalog."""

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from release_catalog import read_catalog


class _ManifestObject(dict):
    """JSON object that keeps its decoded pairs to detect repeated keys."""

    def __init__(self, pairs: List[Tuple[str, Any]]) -> None:
        super().__init__()
        self.pairs = pairs
        for key, value in pairs:
            self.setdefault(key, value)


def _child_path(parent: str, key: str) -> str:
    """Append one object key to a JSON path."""
    if key.isidentifier():
        return f"{parent}.{key}"
    return f"{parent}[{json.dumps(key, ensure_ascii=False)}]"


def _duplicate_key(value: Any, path: str = "$") -> Optional[Tuple[str, str]]:
    """Return the first repeated object key and its JSON path, if any."""
    if isinstance(value, _ManifestObject):
        seen = set()
        for key, child in value.pairs:
            child_path = _child_path(path, key)
            if key in seen:
                return key, child_path
            seen.add(key)
            found = _duplicate_key(child, child_path)
            if found is not None:
                return found
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found = _duplicate_key(child, f"{path}[{index}]")
            if found is not None:
                return found
    return None


def _load_manifest(path: Path) -> Dict[str, Any]:
    """Read a COSH manifest without allowing duplicate object members."""
    manifest = json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=_ManifestObject
    )
    duplicate = _duplicate_key(manifest)
    if duplicate is not None:
        key, json_path = duplicate
        raise ValueError(
            f"{path}: duplicate COSH manifest key {key!r} at {json_path}"
        )
    return manifest


def _manifest_expectations(source: Path, released: List[Path]) -> Dict[Path, List[str]]:
    """Map each checked-in manifest directory to its catalog Skill names."""
    categories = {path.parent for path in released}
    categories.update(
        path.parent.relative_to(source) for path in source.glob("*/cosh-extension.json")
    )
    expected = {Path("."): [path.as_posix() for path in released]}
    for category in sorted(categories):
        expected[category] = [
            path.name for path in released if path.parent == category
        ]
    return expected


def _write_manifest(path: Path, manifest: Dict[str, Any], skills: List[str]) -> None:
    """Write one validated manifest with the catalog-owned Skill list."""
    manifest["skills"] = skills
    path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def sync_manifests(source: Path, *, write: bool) -> List[Path]:
    """Return manifests whose Skill lists differ from the release catalog."""
    released = read_catalog(source)
    expected = _manifest_expectations(source, released)

    changed = []
    pending = []
    for directory, skills in expected.items():
        path = source / directory / "cosh-extension.json"
        manifest = _load_manifest(path)
        if manifest.get("skills") != skills:
            changed.append(path)
            pending.append((path, manifest, skills))
    if write:
        for path, manifest, skills in pending:
            _write_manifest(path, manifest, skills)
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write", action="store_true", help="Update each manifest's Skill list."
    )
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1]
    try:
        changed = sync_manifests(source, write=args.write)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    if changed and not args.write:
        print(
            "COSH manifests differ from packaging/released-skills.txt. Run this script with --write."
        )
        for path in changed:
            print(path.relative_to(source))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
