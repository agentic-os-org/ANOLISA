#!/usr/bin/env python3
"""Relative markdown link checker for the documentation tree.

Scans docs/**/*.md, contribution guides, archived Copilot Shell docs, and README entry points,
extracts relative links, and verifies each target exists in the repository.
External URLs, mailto and pure in-page anchors are skipped.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import unquote

LINK_START_RE = re.compile(r"\[[^\[\]]*\]\(")
LINK_END_RE = re.compile(r'(?:\s+"[^"]*")?\)')
ANGLE_TARGET_RE = re.compile(r"<(?:[^<>\\\r\n]|\\[^\r\n])*>")
ESCAPE_RE = re.compile(r"\\([\\()])")
SKIP_PREFIXES = ("http://", "https://", "mailto:", "#", "<")


def repo_root() -> Path:
    out = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True
    )
    return Path(out.stdout.strip())


def files_to_check(root: Path) -> list[Path]:
    # Keep archived reader-facing docs checked after they leave the website.
    # Deep design notes and SKILL.md assets remain outside this gate.
    out = subprocess.run(
        [
            "git",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            "docs/**/*.md",
            "contribute/**/*.md",
            ":(glob)docs/*.md",
            ":(glob)*.md",
            ":(glob)src/*/README*.md",
            ":(glob)src/*/CONTRIBUTING*.md",
            ":(glob)src/*/python/*/README*.md",
            ":(glob)deprecated/copilot-shell/README*.md",
            ":(glob)deprecated/copilot-shell/docs/**/*.md",
        ],
        capture_output=True,
        check=True,
        cwd=root,
    )
    return [root / os.fsdecode(name) for name in out.stdout.split(b"\0") if name]


def link_targets(text: str) -> Iterator[str]:
    """Yield inline link and image targets, keeping balanced parentheses."""
    # Index each possible target's end once. Whitespace can start a title
    # only for the innermost open parenthesis.
    ends: dict[int, int] = {}
    starts: list[int] = []
    chars = enumerate(text)
    for pos, char in chars:
        if char == "\\" and ESCAPE_RE.match(text, pos):
            next(chars)  # Consume the literal parenthesis or backslash.
        elif char == "(":
            starts.append(pos + 1)
        elif char == ")" and starts:
            ends[starts.pop()] = pos
        elif char.isspace() and starts:
            ends[starts[-1]] = pos
            starts.clear()

    # Skip a complete target and title together. For an incomplete link
    # resume after the opener so a later valid link can still be checked.
    pos = 0
    while match := LINK_START_RE.search(text, pos):
        pos = match.end()
        # Parentheses inside an angle-bracket destination are literal.
        if text.startswith("<", pos):
            angle = ANGLE_TARGET_RE.match(text, pos)
            end = angle.end() if angle else None
        else:
            end = ends.get(pos)
        if end is not None and end > pos and (suffix := LINK_END_RE.match(text, end)):
            yield text[pos:end]
            pos = suffix.end()


def check_file(md: Path, root: Path) -> list[str]:
    errors = []
    text = md.read_text(encoding="utf-8", errors="replace")
    # Strip fenced code blocks so shell snippets are not parsed as links.
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    for target in link_targets(text):
        if target.startswith(SKIP_PREFIXES):
            continue
        path_part = unquote(ESCAPE_RE.sub(r"\1", target.split("#", 1)[0]))
        if not path_part:
            continue
        resolved = (md.parent / path_part).resolve()
        if not resolved.exists():
            errors.append(f"{md.relative_to(root)}: broken link -> {target}")
    return errors


def main() -> int:
    root = repo_root()
    errors: list[str] = []
    for md in files_to_check(root):
        if not md.exists():  # deleted but still in index during rebase etc.
            continue
        errors.extend(check_file(md, root))
    if errors:
        print(f"✗ {len(errors)} broken relative link(s):")
        for err in errors:
            print(f"    {err}")
        return 1
    print("✓ All relative links resolve")
    return 0


if __name__ == "__main__":
    sys.exit(main())
