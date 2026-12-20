#!/usr/bin/env python3
"""Select the Skill directories and adapter entries used by default delivery."""

import argparse
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import List, Optional, Tuple


CATALOG = Path("packaging/released-skills.txt")
SKILL_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
TABLE = re.compile(r"(?m)^[ \t]*\[")
ADAPTER_SKILL = re.compile(r"\[\[adapters\.(openclaw|hermes)\.skills\]\][ \t]*(?:#.*)?")
NAME = re.compile(
    r"""(?m)^[ \t]*name[ \t]*=[ \t]*["']([A-Za-z0-9][A-Za-z0-9_.-]*)["'][ \t]*(?:#.*)?$"""
)
SOURCE = re.compile(
    r"""(?m)^[ \t]*source[ \t]*=[ \t]*["']\{datadir\}/skills/([A-Za-z0-9][A-Za-z0-9_.-]*)/["'][ \t]*(?:#.*)?$"""
)
SKILLS_KEY = re.compile(
    r"""(?m)^[ \t]*(?:(?:[\w-]+|["'][^"'\n]+["'])[ \t]*\.[ \t]*)*["']?skills["']?[ \t]*="""
)
ADAPTER_TABLE = re.compile(r"\[\[adapters\]\][ \t]*(?:#.*)?")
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


def release_manifest(text: str, released: List[Path]) -> str:
    """Filter the manifest's two adapter arrays while preserving unrelated TOML."""
    names = {path.name for path in released}
    starts = [match.start() for match in TABLE.finditer(text)]
    output = [text[: starts[0]]] if starts else [text]
    if SKILLS_KEY.search(output[0]):
        raise ValueError("unsupported top-level OS Skills adapter declaration")
    seen = set()
    framework = None
    for start, end in zip(starts, starts[1:] + [len(text)]):
        section = text[start:end]
        header, _, contents = section.lstrip().partition("\n")
        lines = [
            line.strip()
            for line in contents.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        skill_table = ADAPTER_SKILL.fullmatch(header)
        if ADAPTER_TABLE.fullmatch(header):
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
        elif skill_table:
            entry_names = NAME.findall(contents)
            sources = SOURCE.findall(contents)
            if (
                skill_table[1] != framework
                or len(lines) != 2
                or len(entry_names) != 1
                or sources != entry_names
            ):
                raise ValueError(f"invalid OS Skills adapter entry in {header}")
            key = (skill_table[1], entry_names[0])
            if key in seen:
                raise ValueError(
                    f"duplicate OS Skills adapter entry in {header}: {entry_names[0]}"
                )
            seen.add(key)
            if entry_names[0] not in names:
                continue
        elif "adapters" in header or SKILLS_KEY.search(contents):
            raise ValueError(f"unsupported OS Skills adapter declaration in {header}")
        output.append(section)
    return "".join(output)


def _match_base_prefix(base: Path, dest_abs: Path) -> Optional[Tuple[Path, Tuple[str, ...]]]:
    base_parts = base.parts
    dest_parts = dest_abs.parts
    if len(dest_parts) >= len(base_parts) and dest_parts[: len(base_parts)] == base_parts:
        return base, dest_parts[len(base_parts) :]
    try:
        base_resolved = base.resolve()
    except (OSError, RuntimeError):
        return None
    current = Path(dest_abs.anchor)
    for index, part in enumerate(dest_parts[1:], start=1):
        current = current / part
        try:
            if current.resolve() == base_resolved:
                return current, dest_parts[index + 1 :]
        except (OSError, RuntimeError):
            return None
    return None


def _is_macos_system_alias(path: Path) -> bool:
    # Collapse lexical ".." segments so relative paths such as ../../../../tmp
    # match the same macOS system prefix aliases as absolute /tmp and /var,
    # while symlinks pointing to /tmp (with a different name or parent) still fail.
    normalized = os.path.normpath(str(path))
    if normalized not in ("/tmp", "/var"):
        return False
    if path.name not in ("tmp", "var", ".."):
        return False
    try:
        return path.resolve() == Path("/private") / normalized.lstrip("/")
    except (OSError, RuntimeError):
        return False


def _reject_symlink_components(source: Path, destination: Path) -> None:
    cwd = Path.cwd()
    dest_abs = destination if destination.is_absolute() else cwd / destination
    source_abs = source if source.is_absolute() else cwd / source
    temp_root = Path(tempfile.gettempdir())

    match = None
    for base in (source_abs, cwd, temp_root):
        match = _match_base_prefix(base, dest_abs)
        if match is not None:
            break

    if match is None:
        common_parts = ()  # type: Tuple[str, ...]
        for base in (source_abs, cwd, temp_root):
            try:
                common = Path(os.path.commonpath([str(base), str(dest_abs)]))
            except ValueError:
                continue
            if len(common.parts) > 1 and len(common.parts) > len(common_parts):
                common_parts = common.parts
        if common_parts:
            current = Path(*common_parts)
            remaining = dest_abs.parts[len(common_parts) :]
        else:
            # No trusted base matched: walk every component from the root so
            # symlinked ancestors in an unrelated directory cannot bypass checks,
            # while still skipping macOS /tmp and /var system prefix aliases.
            current = Path(dest_abs.anchor)
            remaining = dest_abs.parts[1:]
    else:
        current, remaining = match

    for part in remaining:
        if part in ("", "."):
            continue
        current = current / part
        if current.is_symlink() and not _is_macos_system_alias(current):
            raise ValueError(
                f"OS Skills staging destination must not be or traverse a symlink: {current}"
            )


def stage(source: Path, destination: Path, released: List[Path], layout: str) -> None:
    _reject_symlink_components(source, destination)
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
