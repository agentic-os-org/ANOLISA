#!/usr/bin/env python3
"""Update or verify the checked-in COSH Skill lists against the release catalog."""

import argparse
import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from release_catalog import read_catalog


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON number: {value}")


def _parse_manifest(text: str, path: Path) -> Dict[str, Any]:
    """Parse one manifest without converting numeric literals to binary floats."""
    try:
        manifest = json.loads(
            text, parse_float=Decimal, parse_constant=_reject_constant
        )
    except (TypeError, ValueError) as error:
        raise ValueError(f"invalid COSH manifest {path}: {error}") from error
    if not isinstance(manifest, dict):
        raise ValueError(f"invalid COSH manifest {path}: top level must be an object")
    return manifest


def _read_manifest(path: Path) -> Tuple[str, Dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ValueError(f"cannot read COSH manifest {path}: {error}") from error
    return text, _parse_manifest(text, path)


def _skip_space(text: str, index: int) -> int:
    while index < len(text) and text[index].isspace():
        index += 1
    return index


def _skills_value_span(text: str) -> Optional[Tuple[int, int]]:
    """Return the source span of the last top-level ``skills`` value."""
    decoder = json.JSONDecoder(parse_float=Decimal, parse_constant=_reject_constant)
    index = _skip_space(text, 0)
    if index >= len(text) or text[index] != "{":
        raise ValueError("COSH manifest top level must be an object")
    index += 1
    found = None
    while True:
        index = _skip_space(text, index)
        if index >= len(text):
            raise ValueError("COSH manifest object is not closed")
        if text[index] == "}":
            return found
        key, index = decoder.raw_decode(text, index)
        if not isinstance(key, str):
            raise ValueError("COSH manifest object key is not a string")
        index = _skip_space(text, index)
        if index >= len(text) or text[index] != ":":
            raise ValueError("COSH manifest object member has no colon")
        value_start = _skip_space(text, index + 1)
        _, value_end = decoder.raw_decode(text, value_start)
        if key == "skills":
            found = (value_start, value_end)
        index = _skip_space(text, value_end)
        if index < len(text) and text[index] == ",":
            index += 1
            continue
        if index < len(text) and text[index] == "}":
            return found
        raise ValueError("COSH manifest object member is not comma-separated")


def _object_end(text: str) -> int:
    decoder = json.JSONDecoder(parse_float=Decimal, parse_constant=_reject_constant)
    start = _skip_space(text, 0)
    _, end = decoder.raw_decode(text, start)
    return end - 1


def _without_skills(manifest: Dict[str, Any]) -> Dict[str, Any]:
    metadata = dict(manifest)
    metadata.pop("skills", None)
    return metadata


def _render_skills(text: str, skills: List[str]) -> str:
    replacement = json.dumps(skills, ensure_ascii=False)
    span = _skills_value_span(text)
    if span is not None:
        start, end = span
        return text[:start] + replacement + text[end:]
    close = _object_end(text)
    opening = _skip_space(text, 0)
    has_members = bool(text[opening + 1 : close].strip())
    prefix = text[:close].rstrip()
    separator = "," if has_members else ""
    return prefix + separator + '"skills": ' + replacement + text[close:]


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

    changed = []
    updates: List[Tuple[Path, str]] = []
    for directory, skills in expected.items():
        path = source / directory / "cosh-extension.json"
        original, manifest = _read_manifest(path)
        if manifest.get("skills") != skills:
            changed.append(path)
            if write:
                updated = _render_skills(original, skills)
                updated_manifest = _parse_manifest(updated, path)
                if _without_skills(updated_manifest) != _without_skills(manifest):
                    raise ValueError(
                        f"numeric metadata changed in COSH manifest {path}"
                    )
                updates.append((path, updated))
    if write:
        for path, updated in updates:
            path.write_text(updated, encoding="utf-8")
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
