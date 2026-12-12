#!/usr/bin/env python3
"""Reject production SQLite opens that bypass approved AgentSight entry points."""

import re
import sys
import tempfile
from pathlib import Path

OPEN_RE = re.compile(r"\b(?:rusqlite::)?Connection::open(?:_with_flags)?\s*\(")
STORE_OPEN_RE = re.compile(
    r"\b(?:GenAISqliteStore::new(?:_with_path(?:_and_batch)?)?"
    r"|InterruptionStore::new_with_path"
    r"|TrajectoryStore::new_with_path"
    r"|OptimizationStore::new_with_path"
    r"|EvaluationStore::new_with_path"
    r"|ReuseStore::open_private"
    r"|CausalCaseStore::open_private"
    r"|EnforcementStore::open_private"
    r"|security::open_private_store)\s*\("
)
VACUUM_CALL_RE = re.compile(r"\.vacuum\s*\(")
CFG_TEST_RE = re.compile(r"#\[cfg\(test\)\]")
MOD_RE = re.compile(r"\bmod\s+\w+")

ALLOWED_OPENERS = {
    "crates/agentsight-sqlite-lifecycle/src/connection.rs",
    "src/private_sqlite.rs",
    "src/storage/sqlite/tokenless.rs",
}

ALLOWED_STORE_ENTRYPOINTS = {
    "src/bin/cli/trace.rs",
    "src/local/server.rs",
    "src/local/trace.rs",
    "src/server/mod.rs",
    "src/unified.rs",
}


RAW_STRING_RE = re.compile(r'(?<![A-Za-z0-9_])(?:b|c)?r(#*)"')
CHAR_RE = re.compile(
    r"(?<![A-Za-z0-9_])b?'(?:\\(?:u\{[0-9A-Fa-f_]+\}|x[0-9A-Fa-f]{2}|.)|[^'\\\n])'"
)
# Jump straight to the next possible comment/literal start instead of
# walking every byte of every production file.
NON_CODE_START_RE = re.compile(
    r"""//|/\*|"|(?<![A-Za-z0-9_])(?:[bc]"|(?:b|c)?r#*"|b?')"""
)


def mask_non_code(text: str) -> str:
    """Blank comments and literals, preserving length and line breaks.

    Brace depth and the call patterns below must only see Rust code: a
    ``"{"`` inside a ``#[cfg(test)]`` module otherwise keeps the depth
    positive forever and hides every production line after the module,
    while a call named in a comment or string is not a call at all.

    An unterminated string or block comment (invalid Rust) is masked
    only to the end of its first line, so scanning resyncs on the next
    line instead of blanking the rest of the file and passing silently.
    """
    masked = list(text)
    index = 0
    end = len(text)

    def blank(start: int, stop: int) -> None:
        stop = min(stop, end)
        segment = text[start:stop]
        if "\n" not in segment:
            masked[start:stop] = " " * len(segment)
        else:
            masked[start:stop] = "".join(
                "\n" if character == "\n" else " " for character in segment
            )

    def first_line_end(start: int) -> int:
        stop = text.find("\n", start)
        return end if stop == -1 else stop

    while index < end:
        start = NON_CODE_START_RE.search(text, index)
        if start is None:
            break
        index = start.start()
        pair = text[index : index + 2]
        if pair == "//":
            stop = first_line_end(index)
            blank(index, stop)
            index = stop
        elif pair == "/*":
            depth = 1
            stop = index + 2
            while stop < end and depth:
                if text[stop : stop + 2] == "/*":
                    depth += 1
                    stop += 2
                elif text[stop : stop + 2] == "*/":
                    depth -= 1
                    stop += 2
                else:
                    stop += 1
            if depth:  # unterminated: resync on the next line
                stop = first_line_end(index)
            blank(index, stop)
            index = stop
        elif match := RAW_STRING_RE.match(text, index):
            closing = '"' + match.group(1)
            stop = text.find(closing, match.end())
            stop = first_line_end(index) if stop == -1 else stop + len(closing)
            blank(index, stop)
            index = stop
        elif text[index] == '"' or (
            text[index] in "bc"
            and text[index + 1 : index + 2] == '"'
            and not (index and (text[index - 1].isalnum() or text[index - 1] == "_"))
        ):
            stop = index + (1 if text[index] == '"' else 2)
            terminated = False
            while stop < end:
                if text[stop] == "\\":
                    stop += 2
                elif text[stop] == '"':
                    stop += 1
                    terminated = True
                    break
                else:
                    stop += 1
            if not terminated:  # resync on the next line
                stop = first_line_end(index)
            blank(index, stop)
            index = stop
        elif match := CHAR_RE.match(text, index):
            blank(index, match.end())
            index = match.end()
        else:
            index += 1
    return "".join(masked)


def is_test_file(relative: Path) -> bool:
    value = relative.as_posix()
    return (
        "/tests/" in value
        or value.startswith("tests/")
        or relative.name == "tests.rs"
        or relative.name.endswith("_tests.rs")
    )


def production_lines(text: str):
    """Yield ``(line_number, masked_line)`` outside ``#[cfg(test)]`` mods.

    The line is masked text (see ``mask_non_code``), not source text:
    comments and literals are spaces. Match call patterns against it,
    but never print it as a code snippet. Comment-only lines mask to
    blank, so a comment between ``#[cfg(test)]`` and its ``mod`` does
    not cancel the pending test module.
    """
    in_test_block = False
    test_depth = 0
    depth = 0
    pending_test = False

    for line_number, line in enumerate(mask_non_code(text).splitlines(), start=1):
        stripped = line.lstrip()
        if CFG_TEST_RE.search(line):
            pending_test = True
        elif pending_test and stripped and not MOD_RE.search(line):
            pending_test = False

        if pending_test and not in_test_block and MOD_RE.search(line) and "{" in line:
            in_test_block = True
            test_depth = depth
            pending_test = False

        next_depth = depth + line.count("{") - line.count("}")
        if not in_test_block:
            yield line_number, line
        depth = next_depth

        if in_test_block and depth <= test_depth:
            in_test_block = False
            test_depth = 0


def scan(root: Path):
    violations = []
    for path in sorted(root.glob("src/**/*.rs")) + sorted(root.glob("crates/*/src/**/*.rs")):
        relative = path.relative_to(root)
        if is_test_file(relative):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for line_number, masked_line in production_lines(text):
            if (
                OPEN_RE.search(masked_line)
                and relative.as_posix() not in ALLOWED_OPENERS
            ):
                violations.append((relative, line_number, "direct SQLite open"))
            if (
                STORE_OPEN_RE.search(masked_line)
                and relative.as_posix() not in ALLOWED_STORE_ENTRYPOINTS
            ):
                violations.append(
                    (relative, line_number, "typed Store opened outside DatabaseManager")
                )
            if VACUUM_CALL_RE.search(masked_line):
                violations.append((relative, line_number, "automatic VACUUM call"))
    return violations


def self_test() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "src").mkdir()
        (root / "crates" / "sample" / "src").mkdir(parents=True)
        (root / "src" / "allowed.rs").write_text(
            "#[cfg(test)]\nmod tests {\n"
            "    fn opens() { let _ = Connection::open(\"fixture.db\"); }\n}\n",
            encoding="utf-8",
        )
        violation = root / "crates" / "sample" / "src" / "lib.rs"
        violation.write_text(
            "fn open() { let _ = rusqlite::Connection::open(\"unsafe.db\"); }\n"
            "fn store() { let _ = GenAISqliteStore::new_with_path(path, policy); }\n",
            encoding="utf-8",
        )
        assert scan(root) == [
            (violation.relative_to(root), 1, "direct SQLite open"),
            (
                violation.relative_to(root),
                2,
                "typed Store opened outside DatabaseManager",
            ),
        ]


def main() -> int:
    if "--self-test" in sys.argv:
        self_test()
        print("SQLite entry-point checker self-test passed")
        return 0

    root = Path(__file__).resolve().parent.parent
    violations = scan(root)
    if violations:
        print("SQLite entry-point violations:")
        for path, line_number, reason in violations:
            print(f"  {path}:{line_number}: {reason}")
        print("Use DatabaseManager or an explicitly allowed lifecycle/private/external entry point.")
        return 1
    print("SQLite entry-point check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
