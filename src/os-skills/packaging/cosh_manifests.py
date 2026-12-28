#!/usr/bin/env python3
"""Update or verify the checked-in COSH Skill lists against the release catalog."""

import argparse
import json
from pathlib import Path
from typing import List

from release_catalog import read_catalog


class _ObjectPairs(list):
    """JSON object pairs kept until duplicate keys can be reported with a path."""


def _collect_object_pairs(pairs: list) -> _ObjectPairs:
    return _ObjectPairs(pairs)


def _unique_value(value: object, path: str = "$") -> object:
    if isinstance(value, _ObjectPairs):
        result = {}
        for key, child in value:
            child_path = (
                f"{path}.{key}" if key.isidentifier() else f"{path}[{key!r}]"
            )
            if key in result:
                raise ValueError(f"duplicate JSON key {key!r} at {child_path}")
            result[key] = _unique_value(child, child_path)
        return result
    if isinstance(value, list):
        return [
            _unique_value(item, f"{path}[{index}]") for index, item in enumerate(value)
        ]
    return value


def _load_manifest(path: Path) -> dict:
    payload = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_collect_object_pairs,
    )
    try:
        manifest = _unique_value(payload)
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error
    if not isinstance(manifest, dict):
        raise ValueError(f"{path}: manifest must be a JSON object")
    return manifest


def sync_manifests(source: Path, *, write: bool) -> List[Path]:
    """Return manifests whose Skill lists differ from the release catalog."""
    released = read_catalog(source)
    categories = {path.parent for path in released}
    categories.update(
        path.parent.relative_to(source) for path in source.glob("*/cosh-extension.json")
    )
    expected = {Path("."): [path.as_posix() for path in released]}
    for category in sorted(categories):
        expected[category] = [path.name for path in released if path.parent == category]

    loaded = []
    changed = []
    for directory, skills in expected.items():
        path = source / directory / "cosh-extension.json"
        manifest = _load_manifest(path)
        loaded.append((path, manifest, skills))
        if manifest.get("skills") != skills:
            changed.append(path)
    if write:
        for path, manifest, skills in loaded:
            if manifest.get("skills") == skills:
                continue
            manifest["skills"] = skills
            path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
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
