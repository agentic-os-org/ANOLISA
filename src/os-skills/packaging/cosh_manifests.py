#!/usr/bin/env python3
"""Update or verify the checked-in COSH Skill lists against the release catalog."""

import argparse
import json
import re
from json.decoder import WHITESPACE
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from release_catalog import read_catalog


class _Number(NamedTuple):
    """Keep the JSON spelling without converting a number or equating it to a string."""

    spelling: str


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant is not allowed: {token}")


def _make_strict_decoder() -> json.JSONDecoder:
    return json.JSONDecoder(
        parse_float=_Number,
        parse_int=_Number,
        parse_constant=_reject_json_constant,
    )


def _parse_manifest_object(text: str, path: Path) -> Dict[str, Any]:
    decoder = _make_strict_decoder()
    try:
        manifest = decoder.decode(text)
    except ValueError as error:
        raise ValueError(f"{path}: invalid JSON manifest: {error}") from error
    if not isinstance(manifest, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return manifest


def _line_indent(text: str, offset: int) -> str:
    line_start = max(text.rfind("\n", 0, offset), text.rfind("\r", 0, offset)) + 1
    prefix = text[line_start:offset]
    return prefix if prefix.strip() == "" else ""


def _format_skills_value(skills: List[str], indent: str, newline: str) -> str:
    rendered = json.dumps(skills, ensure_ascii=False, indent=2)
    return rendered.replace("\n", newline + indent)


def _locate_top_level_skills(
    text: str, path: Path
) -> Tuple[Optional[Tuple[int, int, str]], int, Optional[int]]:
    """Locate the top-level ``skills`` value span using the strict JSON decoder.

    Returns ``(skills_span, close_brace_pos, last_value_end)`` where
    ``skills_span`` is ``(val_start, val_end, key_indent)`` for the effective
    (last) top-level ``"skills"`` entry, or ``None`` if the key is absent.
    """
    decoder = _make_strict_decoder()
    pos = WHITESPACE.match(text, 0).end()
    if pos >= len(text) or text[pos] != "{":
        raise ValueError(f"{path}: expected a JSON object")
    pos = WHITESPACE.match(text, pos + 1).end()
    if pos < len(text) and text[pos] == "}":
        return None, pos, None

    skills_span: Optional[Tuple[int, int, str]] = None
    last_value_end: Optional[int] = None
    while True:
        key_start = pos
        key, pos = decoder.raw_decode(text, pos)
        if not isinstance(key, str):
            raise ValueError(f"{path}: expected string key in JSON object")
        pos = WHITESPACE.match(text, pos).end()
        if pos >= len(text) or text[pos] != ":":
            raise ValueError(f"{path}: expected ':' after key {key!r}")
        pos = WHITESPACE.match(text, pos + 1).end()
        val_start = pos
        _, val_end = decoder.raw_decode(text, pos)
        last_value_end = val_end
        if key == "skills":
            skills_span = (val_start, val_end, _line_indent(text, key_start))
        pos = WHITESPACE.match(text, val_end).end()
        if pos < len(text) and text[pos] == ",":
            pos = WHITESPACE.match(text, pos + 1).end()
            continue
        if pos < len(text) and text[pos] == "}":
            return skills_span, pos, last_value_end
        raise ValueError(f"{path}: expected ',' or '}}' in JSON object")


def _replace_skills_preserving_metadata(
    text: str, skills: List[str], original: Dict[str, Any], path: Path
) -> str:
    """Replace or insert only the top-level ``skills`` value in *text*."""
    skills_span, close_brace, last_value_end = _locate_top_level_skills(text, path)
    line_break = re.search(r"\r\n?|\n", text)
    newline = line_break.group() if line_break else "\n"
    if skills_span is not None:
        val_start, val_end, key_indent = skills_span
        formatted = _format_skills_value(skills, key_indent, newline)
        updated = text[:val_start] + formatted + text[val_end:]
    elif last_value_end is None:
        formatted = _format_skills_value(skills, "  ", newline)
        prefix = text[:close_brace]
        if not prefix.endswith(("\r", "\n")):
            prefix += newline
        updated = prefix + f'  "skills": {formatted}{newline}' + text[close_brace:]
    else:
        multiline = line_break is not None and line_break.start() < close_brace
        entry_indent = "  " if multiline else ""
        formatted = _format_skills_value(skills, entry_indent, newline)
        separator = newline + entry_indent if multiline else " "
        insertion = f',{separator}"skills": {formatted}'
        updated = text[:last_value_end] + insertion + text[last_value_end:]

    reparsed = _parse_manifest_object(updated, path)
    expected_other = {k: v for k, v in original.items() if k != "skills"}
    actual_other = {k: v for k, v in reparsed.items() if k != "skills"}
    if reparsed.get("skills") != skills or actual_other != expected_other:
        raise ValueError(f"{path}: failed to update skills without altering metadata")
    return updated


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
    for directory, skills in expected.items():
        path = source / directory / "cosh-extension.json"
        raw_text = path.read_bytes().decode("utf-8")
        manifest = _parse_manifest_object(raw_text, path)
        if manifest.get("skills") != skills:
            changed.append(path)
            if write:
                updated_text = _replace_skills_preserving_metadata(
                    raw_text, skills, manifest, path
                )
                path.write_bytes(updated_text.encode("utf-8"))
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
