#!/usr/bin/env python3
"""Select the Skill directories and adapter entries used by default delivery."""

import argparse
from pathlib import Path
import re
import shutil
from typing import List


CATALOG = Path("packaging/released-skills.txt")
SKILL_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
NAME = re.compile(
    r"""(?m)^[ \t]*name[ \t]*=[ \t]*(?P<quote>["'])(?P<name>[A-Za-z0-9][A-Za-z0-9_.-]*)(?P=quote)[ \t]*(?:#.*)?\r?$"""
)
SOURCE = re.compile(
    r"""(?m)^[ \t]*source[ \t]*=[ \t]*(?P<quote>["'])\{datadir\}/skills/(?P<name>[A-Za-z0-9][A-Za-z0-9_.-]*)/(?P=quote)[ \t]*(?:#.*)?\r?$"""
)
ADAPTER_VALUE = re.compile(
    r'(?P<key>framework|name|display_name|adapter_type|trust|dest)[ \t]*=[ \t]*"(?P<value>[^"\\\r\n]+)"'
    r"[ \t]*(?:#.*)?"
)
ADAPTER_DETECT = re.compile(
    r'detect[ \t]*=[ \t]*\{[ \t]*binary[ \t]*=[ \t]*"[\w.-]+"[ \t]*\}[ \t]*(?:#.*)?'
)


def read_catalog(source: Path) -> List[Path]:
    """Read the release list and verify every entry names a real Skill."""
    result = []
    names = set()
    for line in (source / CATALOG).read_text(encoding="utf-8").splitlines():
        item = line.split("#", 1)[0].strip()
        if not item:
            continue
        if not SKILL_PATH.fullmatch(item):
            raise ValueError(f"invalid released Skill directory: {item}")
        path = Path(item)
        folder = source / path
        manifest = folder / "SKILL.md"
        if (
            (source / path.parent).is_symlink()
            or folder.is_symlink()
            or not manifest.is_file()
            or manifest.is_symlink()
        ):
            raise ValueError(f"released Skill has no regular SKILL.md: {path}")
        if path.name in names:
            raise ValueError(f"duplicate released Skill name: {path.name}")
        result.append(path)
        names.add(path.name)
    if not result:
        raise ValueError("the OS Skills release list is empty")
    return result


def _strip_comment(line: str) -> str:
    """Drop a trailing TOML comment that is outside quoted strings."""
    quote = None
    escaped = False
    for index, char in enumerate(line):
        if quote == '"':
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quote = None
        elif quote == "'":
            if char == "'":
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "#":
            return line[:index]
    return line


def _split_key_path(text: str) -> List[str]:
    """Split a TOML dotted key such as ``a."b.c".d`` into its segments."""
    parts = []
    index = 0
    length = len(text)
    while True:
        while index < length and text[index] in " \t":
            index += 1
        if index >= length:
            break
        if text[index] in "\"'":
            quote = text[index]
            index += 1
            value = []
            while index < length and text[index] != quote:
                if quote == '"' and text[index] == "\\" and index + 1 < length:
                    escape = text[index + 1]
                    if escape in "uU":
                        size = 6 if escape == "u" else 10
                        digits = text[index + 2 : index + size]
                        if len(digits) == size - 2 and re.fullmatch(
                            r"[0-9A-Fa-f]+", digits
                        ):
                            value.append(chr(int(digits, 16)))
                            index += size
                            continue
                    index += 1
                value.append(text[index])
                index += 1
            if index >= length:
                raise ValueError(f"invalid OS Skills manifest key: {text.strip()}")
            index += 1
            parts.append("".join(value))
        else:
            start = index
            while index < length and text[index] not in " \t.":
                index += 1
            part = text[start:index]
            if not re.fullmatch(r"[A-Za-z0-9_-]+", part):
                raise ValueError(f"invalid OS Skills manifest key: {text.strip()}")
            parts.append(part)
        while index < length and text[index] in " \t":
            index += 1
        if index >= length:
            break
        if text[index] != ".":
            raise ValueError(f"invalid OS Skills manifest key: {text.strip()}")
        index += 1
        while index < length and text[index] in " \t":
            index += 1
        if index >= length:
            raise ValueError(f"invalid OS Skills manifest key: {text.strip()}")
    if not parts:
        raise ValueError(f"invalid OS Skills manifest key: {text.strip()}")
    return parts


def _parse_key_path(header: str) -> tuple:
    """Return ``(is_array, key_path)`` for a TOML table header line."""
    line = _strip_comment(header).strip()
    if line.startswith("[["):
        if not line.endswith("]]"):
            raise ValueError(f"invalid OS Skills manifest table header: {header}")
        return True, _split_key_path(line[2:-2])
    if line.startswith("["):
        if not line.endswith("]"):
            raise ValueError(f"invalid OS Skills manifest table header: {header}")
        return False, _split_key_path(line[1:-1])
    raise ValueError(f"invalid OS Skills manifest table header: {header}")


def _scan_manifest(text: str) -> tuple:
    """Locate table headers and top-level keys, skipping strings and comments."""
    headers = []
    keys = []
    multiline = None
    depth = 0
    offset = 0
    for line in text.split("\n"):
        start = offset
        offset += len(line) + 1
        stripped = line.lstrip(" \t")
        if multiline is None and depth == 0 and stripped.startswith("["):
            header = stripped.rstrip("\r")
            is_array, path = _parse_key_path(header)
            headers.append((start + len(line) - len(stripped), header, is_array, path))
            continue
        index = 0
        length = len(line)
        key_end = None
        while index < length:
            char = line[index]
            if multiline is not None:
                if multiline == '"""' and char == "\\":
                    index += 2
                    continue
                if line.startswith(multiline, index):
                    index += 3
                    while index < length and line[index] == multiline[0]:
                        index += 1
                    multiline = None
                    continue
                index += 1
                continue
            if char == "#":
                break
            if line.startswith('"""', index) or line.startswith("'''", index):
                multiline = line[index : index + 3]
                index += 3
                continue
            if char == '"':
                index += 1
                while index < length:
                    if line[index] == "\\":
                        index += 2
                        continue
                    if line[index] == '"':
                        index += 1
                        break
                    index += 1
                continue
            if char == "'":
                closing = line.find("'", index + 1)
                index = length if closing < 0 else closing + 1
                continue
            if char == "=" and depth == 0 and not headers and key_end is None:
                key_end = index
            if char in "[{":
                depth += 1
            elif char in "]}":
                depth = max(0, depth - 1)
            index += 1
        if key_end is not None:
            keys.append(_split_key_path(line[:key_end]))
    return headers, keys


def release_manifest(text: str, released: List[Path]) -> str:
    """Filter the manifest's two adapter arrays while preserving unrelated TOML."""
    names = {path.name for path in released}
    headers, keys = _scan_manifest(text)
    starts = [header[0] for header in headers]
    output = [text[: starts[0]]] if starts else [text]
    for key in keys:
        if key[0] in ("adapters", "skills"):
            raise ValueError("unsupported top-level OS Skills adapter declaration")
    seen = set()
    framework = None
    for (start, header, is_array, path), end in zip(
        headers, starts[1:] + [len(text)]
    ):
        section = text[start:end]
        _, _, contents = section.partition("\n")
        lines = [
            line.strip()
            for line in contents.split("\n")
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if is_array and path == ["adapters"]:
            values = {}
            for line in lines:
                field = ADAPTER_VALUE.fullmatch(line)
                if field:
                    if field["key"] in values:
                        raise ValueError(
                            f"duplicate OS Skills adapter field: {field['key']}"
                        )
                    values[field["key"]] = field["value"]
                elif not ADAPTER_DETECT.fullmatch(line):
                    raise ValueError("unsupported field in OS Skills adapter table")
            framework = values.get("framework")
            if framework not in {"openclaw", "hermes"}:
                raise ValueError(
                    f"unsupported OS Skills adapter framework: {framework}"
                )
        elif (
            is_array
            and len(path) == 3
            and path[0] == "adapters"
            and path[1] in ("openclaw", "hermes")
            and path[2] == "skills"
        ):
            entry_names = [match["name"] for match in NAME.finditer(contents)]
            sources = [match["name"] for match in SOURCE.finditer(contents)]
            if (
                path[1] != framework
                or len(lines) != 2
                or len(entry_names) != 1
                or sources != entry_names
            ):
                raise ValueError(f"invalid OS Skills adapter entry in {header}")
            key = (path[1], entry_names[0])
            if key in seen:
                raise ValueError(
                    f"duplicate OS Skills adapter entry in {header}: {entry_names[0]}"
                )
            seen.add(key)
            if entry_names[0] not in names:
                continue
        elif path[0] == "adapters":
            raise ValueError(f"unsupported OS Skills adapter declaration in {header}")
        output.append(section)
    return "".join(output)


def stage(source: Path, destination: Path, released: List[Path], layout: str) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink() or any(destination.iterdir()):
        raise ValueError(f"OS Skills staging destination must be empty: {destination}")
    for path in released:
        target = destination / (path if layout == "source" else path.name)
        shutil.copytree(source / path, target)


def check_payload(source: Path, released: List[Path]) -> None:
    """Do not let a released directory pull in unlisted Skill roots or links."""
    for path in released:
        folder = source / path
        for child in folder.rglob("*"):
            if child.is_symlink():
                raise ValueError(
                    f"released Skill payload contains a symlink: {child.relative_to(source)}"
                )
            if child.name == "SKILL.md" and child.parent != folder:
                raise ValueError(
                    f"released Skill payload contains another Skill: {child.relative_to(source)}"
                )
            if not (child.is_file() or child.is_dir()):
                raise ValueError(
                    f"released Skill payload is not a regular file or directory: {child.relative_to(source)}"
                )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action")
    commands.required = True  # Python 3.6 does not accept required as a keyword.
    commands.add_parser("paths").add_argument("source", type=Path)
    manifest = commands.add_parser("manifest")
    manifest.add_argument("source", type=Path)
    manifest.add_argument("output", type=Path)
    staging = commands.add_parser("stage")
    staging.add_argument("source", type=Path)
    staging.add_argument("destination", type=Path)
    staging.add_argument("--layout", required=True, choices=("source", "flat"))
    args = parser.parse_args()
    try:
        released = read_catalog(args.source)
        if args.action == "paths":
            check_payload(args.source, released)
            for path in released:
                print(f"./{path.as_posix()}/SKILL.md")
        elif args.action == "manifest":
            text = (args.source / "component.toml").read_text(encoding="utf-8")
            args.output.write_text(release_manifest(text, released), encoding="utf-8")
        else:
            check_payload(args.source, released)
            stage(args.source, args.destination, released, args.layout)
    except (OSError, ValueError) as error:
        parser.exit(1, f"os-skills release catalog: {error}\n")


if __name__ == "__main__":
    main()
