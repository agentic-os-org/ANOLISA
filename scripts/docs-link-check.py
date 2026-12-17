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
from pathlib import Path
from urllib.parse import unquote

# Inline links and images: [text](target) / ![alt](target) — both follow the
# same relative path resolution rules, so a single pattern covers them.
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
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


FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")


def _strip_inline_code(line: str) -> str:
    """Remove inline backtick code spans from a single prose line."""
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n:
            out.append(line[i : i + 2])
            i += 2
            continue
        if ch == "`":
            run_end = i
            while run_end < n and line[run_end] == "`":
                run_end += 1
            tick_len = run_end - i
            search = run_end
            closed_at = -1
            while search < n:
                idx = line.find("`", search)
                if idx == -1:
                    break
                close_end = idx
                while close_end < n and line[close_end] == "`":
                    close_end += 1
                if close_end - idx == tick_len:
                    closed_at = close_end
                    break
                search = close_end
            if closed_at != -1:
                i = closed_at
                continue
            out.append(line[i:run_end])
            i = run_end
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_code(text: str) -> str:
    """Strip fenced code blocks (backtick or tilde) and inline code spans."""
    prose_lines: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        match = FENCE_RE.match(line)
        if match:
            marker, rest = match.group(1), match.group(2)
            if not fence_char:
                # CommonMark: backtick fence info strings cannot contain backticks.
                if marker[0] == "`" and "`" in rest:
                    prose_lines.append(_strip_inline_code(line))
                    continue
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if (
                marker[0] == fence_char
                and len(marker) >= fence_len
                and not rest.strip()
            ):
                fence_char = ""
                fence_len = 0
                continue
        if fence_char:
            continue
        prose_lines.append(_strip_inline_code(line))
    return "\n".join(prose_lines)


def check_file(md: Path, root: Path) -> list[str]:
    errors = []
    root_resolved = root.resolve()
    text = md.read_text(encoding="utf-8", errors="replace")
    # Strip fenced code blocks and inline code spans so examples are not parsed as links.
    text = _strip_code(text)
    for match in LINK_RE.finditer(text):
        target = match.group(1)
        if target.startswith(SKIP_PREFIXES):
            continue
        path_part = unquote(target.split("#", 1)[0])
        if not path_part:
            continue
        resolved = (md.parent / path_part).resolve()
        if not resolved.is_relative_to(root_resolved) or not resolved.exists():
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
