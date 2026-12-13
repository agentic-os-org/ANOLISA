#!/usr/bin/env python3
from __future__ import annotations

"""Fail when component metadata drifts from its authoritative version."""

import json
import re
import subprocess
import sys
from pathlib import Path

try:
    import tomllib
except ImportError:
    tomllib = None  # type: ignore[assignment]


ROOT = Path(__file__).resolve().parent.parent
VERSION_RE = re.compile(
    r"""^\s*(?:"version"|'version'|version)\s*[:=]\s*(?:"([^"]+)"|'([^']+)')\s*,?\s*$""",
    re.MULTILINE,
)
TOML_CONTRACTS = (
    (
        "src/agent-memory/Cargo.toml",
        "distribution/anolisa/manifests/components/agent-memory/component.toml",
    ),
    (
        "src/agent-sec-core/openclaw-plugin/package.json",
        "src/agent-sec-core/packaging/anolisa/component.toml",
    ),
    (
        "src/agent-sec-core/v2/Cargo.toml",
        "distribution/anolisa/manifests/components/sec-core/component.toml",
    ),
    ("src/agentsight/Cargo.toml", "src/agentsight/packaging/anolisa/rpm/component.toml"),
    ("src/agentsight/Cargo.toml", "src/agentsight/packaging/anolisa/raw/component.toml"),
    ("src/agentsight/Cargo.toml", "src/agentsight/packaging/anolisa/raw/component.macos.toml"),
    (
        "src/agentsight/Cargo.toml",
        "distribution/anolisa/manifests/components/agentsight/component.toml",
    ),
    ("deprecated/copilot-shell/package.json", "deprecated/copilot-shell/component.toml"),
    (
        "deprecated/copilot-shell/package.json",
        "distribution/anolisa/manifests/components/cosh/component.toml",
    ),
    ("src/cosh-ng/Cargo.toml", "src/cosh-ng/packaging/anolisa/rpm/component.toml"),
    ("src/cosh-ng/Cargo.toml", "src/cosh-ng/packaging/anolisa/raw/component.toml"),
    ("src/cosh-ng/Cargo.toml", "src/cosh-ng/packaging/anolisa/raw/component.macos.toml"),
    ("src/cosh-ng/Cargo.toml", "distribution/anolisa/manifests/components/cosh-ng/component.toml"),
    ("src/skillfs/Cargo.toml", "src/skillfs/packaging/anolisa/rpm/component.toml"),
    ("src/skillfs/Cargo.toml", "src/skillfs/packaging/anolisa/raw/component.toml"),
    ("src/skillfs/Cargo.toml", "distribution/anolisa/manifests/components/skillfs/component.toml"),
    (
        "src/os-skills/component.toml",
        "distribution/anolisa/manifests/components/os-skills/component.toml",
    ),
    ("src/os-skills/component.toml", "src/os-skills/cosh-extension.json"),
    (
        "src/tokenless/Cargo.toml",
        "distribution/anolisa/manifests/components/tokenless/component.toml",
    ),
    ("src/ws-ckpt/src/Cargo.toml", "src/ws-ckpt/packaging/anolisa/rpm/component.toml"),
    ("src/ws-ckpt/src/Cargo.toml", "src/ws-ckpt/packaging/anolisa/raw/component.toml"),
    ("src/ws-ckpt/src/Cargo.toml", "src/ws-ckpt/src/plugins/openclaw/package.json"),
    ("src/ws-ckpt/src/Cargo.toml", "src/ws-ckpt/src/plugins/openclaw/package-lock.json"),
    (
        "src/ws-ckpt/src/Cargo.toml",
        "distribution/anolisa/manifests/components/ws-ckpt/component.toml",
    ),
)
VERSION_TEMPLATES = (
    ("src/agent-memory/Cargo.toml", "src/agent-memory/packaging/anolisa/rpm/component.toml.in"),
    ("src/agent-memory/Cargo.toml", "src/agent-memory/packaging/anolisa/raw/component.toml.in"),
    ("src/tokenless/Cargo.toml", "src/tokenless/packaging/anolisa/component.toml.in"),
    ("src/tokenless/Cargo.toml", "src/tokenless/adapters/tokenless/manifest.json.in"),
    ("src/tokenless/Cargo.toml", "src/tokenless/adapters/tokenless/openclaw/package.json.in"),
    (
        "src/tokenless/Cargo.toml",
        "src/tokenless/adapters/tokenless/openclaw/openclaw.plugin.json.in",
    ),
    ("src/tokenless/Cargo.toml", "src/tokenless/adapters/tokenless/hermes/plugin.yaml.in"),
    (
        "src/tokenless/Cargo.toml",
        "src/tokenless/adapters/tokenless/qoder/.qoder-plugin/plugin.json.in",
    ),
    (
        "src/tokenless/Cargo.toml",
        "src/tokenless/adapters/tokenless/claude-code/.claude-plugin/plugin.json.in",
    ),
    (
        "src/tokenless/Cargo.toml",
        "src/tokenless/adapters/tokenless/codex/.codex-plugin/plugin.json.in",
    ),
    (
        "src/tokenless/Cargo.toml",
        "src/tokenless/adapters/tokenless/qwencode/qwen-extension.json.in",
    ),
    ("src/tokenless/Cargo.toml", "src/tokenless/adapters/tokenless/qwenpaw/plugin.json.in"),
)
AGENT_MEMORY_JSON = (
    "src/agent-memory/adapters/agent-memory/manifest.json",
    "src/agent-memory/adapters/agent-memory/openclaw/package.json",
    "src/agent-memory/adapters/agent-memory/openclaw/openclaw.plugin.json",
    "src/agent-memory/config/mcp-server.json",
)
GENERATED_CONTRACTS = (
    "src/agent-memory/target/packaging/anolisa/rpm/component.toml",
    "src/tokenless/target/packaging/anolisa/component.toml",
)


def _find_multiline_close(line: str, delim: str, start: int) -> int:
    """End index (exclusive) of the closing delimiter, or -1.

    One or two content quotes may sit immediately before the closing
    delimiter, so a run of four or five quotes closes the string and
    must be consumed whole; advancing only three would leave a quote
    to be scanned as a new string masking what follows. In a basic
    multiline string an escaped quote cannot close it.
    """
    quote = delim[0]
    index = line.find(delim, start)
    while index != -1:
        if delim == '"""':
            backslashes = 0
            cursor = index - 1
            while cursor >= 0 and line[cursor] == "\\":
                backslashes += 1
                cursor -= 1
            if backslashes % 2 == 1:
                index = line.find(delim, index + 1)
                continue
        end = index + 3
        while end < len(line) and line[end] == quote and end - index < 5:
            end += 1
        return end
    return -1


def _scan_toml_line(line: str) -> tuple[str, str, str | None]:
    """Split one TOML line into (code, masked_code, open_multiline_delim).

    ``code`` is the line with any trailing comment removed; string
    contents stay intact. ``masked_code`` additionally blanks every
    string literal, so brackets inside strings are not structure. A
    multiline delimiter only opens a multiline string when it appears
    as a value: inside a comment (``# note = \"\"\"``) or inside a
    quoted string (``note = 'example = \"\"\"'``) it is just text.
    """
    masked = list(line)
    index = 0
    while index < len(line):
        char = line[index]
        if char == "#":
            return line[:index], "".join(masked[:index]), None
        if line.startswith(('"""', "'''"), index):
            delim = line[index : index + 3]
            close = _find_multiline_close(line, delim, index + 3)
            if close == -1:
                return line[:index], "".join(masked[:index]), delim
            for cursor in range(index, close):
                masked[cursor] = " "
            index = close
            continue
        if char in "\"'":
            cursor = index + 1
            while cursor < len(line):
                if char == '"' and line[cursor] == "\\":
                    cursor += 2
                    continue
                if line[cursor] == char:
                    break
                cursor += 1
            end = min(cursor + 1, len(line))
            for blank in range(index, end):
                masked[blank] = " "
            index = end
            continue
        index += 1
    return line, "".join(masked), None


# One dotted-key part: a bare key, a basic string, or a literal string.
# Quoted parts may hold any other character (["meta#data"], ["元数据"]).
_TOML_KEY_PART = r"""(?:[A-Za-z0-9_-]+|"(?:\\.|[^"\\])*"|'[^']*')"""
_TOML_HEADER_RE = re.compile(
    rf"^(\[\[|\[)\s*({_TOML_KEY_PART}(?:\s*\.\s*{_TOML_KEY_PART})*)\s*(\]\]|\])$"
)
_TOML_KEY_PART_RE = re.compile(_TOML_KEY_PART)


_TOML_ESCAPES = {
    "b": "\b",
    "t": "\t",
    "n": "\n",
    "f": "\f",
    "r": "\r",
    '"': '"',
    "\\": "\\",
}


def _decode_toml_basic_key(part: str) -> str:
    """Decode a quoted key with TOML escape semantics.

    JSON decoding is not enough: TOML also allows the eight-digit
    \\U escape, so ["\\U00000070ackage"] is the [package] table.
    An unknown or malformed escape is invalid TOML, not a key to
    compare raw.
    """
    body = part[1:-1]
    out = []
    index = 0
    while index < len(body):
        char = body[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        index += 1
        if index >= len(body):
            raise ValueError(f"invalid TOML: trailing escape in key {part!r}")
        esc = body[index]
        if esc in _TOML_ESCAPES:
            out.append(_TOML_ESCAPES[esc])
            index += 1
        elif esc in ("u", "U"):
            width = 4 if esc == "u" else 8
            digits = body[index + 1 : index + 1 + width]
            if len(digits) != width or any(
                c not in "0123456789abcdefABCDEF" for c in digits
            ):
                raise ValueError(f"invalid TOML: bad unicode escape in key {part!r}")
            out.append(chr(int(digits, 16)))
            index += 1 + width
        else:
            raise ValueError(f"invalid TOML: unknown escape \\{esc} in key {part!r}")
    return "".join(out)


def _toml_section_parts(header_body: str) -> tuple[str, ...]:
    parts = []
    for part in _TOML_KEY_PART_RE.findall(header_body):
        if part.startswith('"'):
            part = _decode_toml_basic_key(part)
        elif part.startswith("'"):
            part = part[1:-1]
        parts.append(part)
    return tuple(parts)


def read_text(path: str) -> str:
    try:
        return (ROOT / path).read_text()
    except FileNotFoundError:
        raise ValueError(f"{path}: contract file not found in repository") from None


def read_toml_version(path: str) -> str:
    text = read_text(path)
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            # A manifest that does not parse must fail the gate; falling
            # back to a regex would let a broken file pass as long as some
            # version-looking line survives in it.
            raise ValueError(f"{path}: invalid TOML: {error}") from None
        # Component versions live in [component], [package], or
        # [workspace.package]; never take the first version-looking line,
        # which may belong to a dependency table.
        tables = [data, data.get("component"), data.get("package")]
        workspace = data.get("workspace")
        if isinstance(workspace, dict):
            tables.append(workspace.get("package"))
        for table in tables:
            if isinstance(table, dict) and isinstance(table.get("version"), str):
                return table["version"]
        raise ValueError(f"no version field in {path} (component: {path.rsplit('/', 1)[0]})")
    # No tomllib (Python < 3.11; CI calls plain python3 without pinning a
    # version): a bare first-match regex would take a dependency table's
    # version, so scan section by section and only accept a version at
    # the top level or under [component], [package], or
    # [workspace.package]. A malformed table header is invalid TOML and
    # must fail the gate, not fall through to some surviving version line.
    section: tuple[str, ...] = ()
    multiline_delim = None
    bracket_depth = 0
    for line in text.splitlines():
        if multiline_delim is not None:
            # A multiline string body is data, not structure: a line
            # like "[example" inside it is not a table header.
            close = _find_multiline_close(line, multiline_delim, 0)
            if close != -1:
                multiline_delim = None
                # Brackets after the closing delimiter (an inline
                # table's "}", say) are structure again.
                _, masked, _ = _scan_toml_line(line[close:])
                bracket_depth = max(
                    0,
                    bracket_depth
                    + masked.count("[")
                    + masked.count("{")
                    - masked.count("]")
                    - masked.count("}"),
                )
            continue
        code, masked, multiline_delim = _scan_toml_line(line)
        stripped = code.strip()
        if bracket_depth == 0 and stripped.startswith("["):
            # Valid headers include array tables ([[bin]]), quoted keys
            # (["meta#data"]) and a trailing comment ([package] #
            # metadata, already stripped lexically); only a genuinely
            # malformed header is invalid TOML.
            header = _TOML_HEADER_RE.match(stripped)
            if (
                header is None
                or (header.group(1) == "[[" and header.group(3) != "]]")
                or (header.group(1) == "[" and header.group(3) != "]")
            ):
                raise ValueError(f"{path}: invalid TOML: malformed table header {stripped!r}")
            section = _toml_section_parts(header.group(2))
            continue
        if bracket_depth == 0 and section in (
            (),
            ("component",),
            ("package",),
            ("workspace", "package"),
        ):
            match = VERSION_RE.match(code)
            if match:
                return match.group(1) or match.group(2)
        # Track multi-line arrays/inline tables so continuation lines
        # starting with "[" are not mistaken for table headers.
        # Brackets inside strings or comments are not structure.
        bracket_depth = max(
            0,
            bracket_depth
            + masked.count("[")
            + masked.count("{")
            - masked.count("]")
            - masked.count("}"),
        )
    raise ValueError(f"no version field in {path} (component: {path.rsplit('/', 1)[0]})")


def read_json_version(path: str) -> str:
    data = json.loads(read_text(path))
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(version, str):
        raise ValueError(f"no JSON version field in {path} (component: {path.rsplit('/', 1)[0]})")
    return version


def read_version(path: str) -> str:
    return read_json_version(path) if path.endswith(".json") else read_toml_version(path)


def check_equal(errors: list[str], source: str, target: str) -> None:
    expected = read_version(source)
    actual = read_version(target)
    if actual != expected:
        errors.append(f"{target}: expected {expected}, found {actual} (source: {source})")


def check_template(errors: list[str], source: str, template: str) -> None:
    expected = read_version(source)
    content = read_text(template)
    if content.count("@VERSION@") != 1:
        errors.append(f"{template}: expected exactly one @VERSION@ placeholder")
        return
    rendered = content.replace("@VERSION@", expected)
    match = VERSION_RE.search(rendered)
    if not match or (match.group(1) or match.group(2)) != expected:
        errors.append(f"{template}: does not render component.version={expected}")


def check_agent_memory_lock(errors: list[str], expected: str) -> None:
    path = "src/agent-memory/adapters/agent-memory/openclaw/package-lock.json"
    lock = json.loads(read_text(path))
    if not isinstance(lock, dict):
        raise ValueError(f"{path}: expected a JSON object at the top level")
    root_version = lock.get("version")
    if root_version != expected:
        errors.append(f"{path}: expected root version {expected}, found {root_version}")
    # A present-but-wrong-typed lock container is structural corruption,
    # not a reason to skip the root-package check: name it as a gate
    # error instead of passing a broken lock as synchronized.
    if "packages" in lock and not isinstance(lock["packages"], dict):
        errors.append(
            f"{path}: expected packages to be a JSON object, "
            f"found {type(lock['packages']).__name__}"
        )
        return
    packages = lock.get("packages", {})
    if "" in packages and not isinstance(packages[""], dict):
        errors.append(
            f"{path}: expected packages root to be a JSON object, "
            f"found {type(packages['']).__name__}"
        )
        return
    packages_root = packages.get("")
    if isinstance(packages_root, dict):
        pkg_version = packages_root.get("version")
        if pkg_version != expected:
            errors.append(f"{path}: expected packages root version {expected}, found {pkg_version}")


def check_generated_contracts_untracked(errors: list[str]) -> None:
    if not (ROOT / ".git").exists():
        print("warning: skipping untracked-contracts check (no .git found)", file=sys.stderr)
        return
    for path in GENERATED_CONTRACTS:
        try:
            result = subprocess.run(
                ["git", "ls-files", "--error-unmatch", path],
                cwd=ROOT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except OSError:
            print(
                "warning: skipping untracked-contracts check (git not available)", file=sys.stderr
            )
            return
        if result.returncode == 0:
            errors.append(f"{path}: generated component contract must not be tracked")


def main() -> int:
    errors: list[str] = []

    # Run every check even when one file is malformed: aborting at the
    # first error hides all remaining version drift behind it.
    def run(check) -> None:
        try:
            check()
        except (OSError, ValueError) as error:
            errors.append(str(error))

    for source, target in TOML_CONTRACTS:
        run(lambda source=source, target=target: check_equal(errors, source, target))
    for source, template in VERSION_TEMPLATES:
        run(lambda source=source, template=template: check_template(errors, source, template))

    def check_agent_memory() -> None:
        agent_memory_version = read_toml_version("src/agent-memory/Cargo.toml")

        def check_json(path: str) -> None:
            actual = read_json_version(path)
            if actual != agent_memory_version:
                errors.append(f"{path}: expected {agent_memory_version}, found {actual}")

        for path in AGENT_MEMORY_JSON:
            run(lambda path=path: check_json(path))
        run(lambda: check_agent_memory_lock(errors, agent_memory_version))

    run(check_agent_memory)
    run(lambda: check_generated_contracts_untracked(errors))

    if errors:
        print("Component version check failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1

    print("Component version metadata is synchronized.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
