# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Patch extraction policy for SWE-bench submissions."""

from __future__ import annotations

import re

# ``.git/info/exclude`` rules installed into prepared repositories before an
# agent runs. This prevents common tooling artefacts from being staged by the
# final ``git add -A`` while keeping the upstream repository untouched.
REPO_EXCLUDE_RULES = (
    "# swe-runner: keep tooling side-effects out of the patch",
    ".openclaw/",
    ".runner/",
    "AGENTS.md",
    ".local/",
    "**/__pycache__/",
    "*.pyc",
    "*.pyo",
    "*.egg-info/",
    "build/",
    "**/build/lib/",
    "*.mo",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
)

# Git pathspec excludes applied when generating the final ``git diff``.
# These paths are known to break SWE-bench's ``patch`` apply step:
#   * ``*.mo`` / ``*.db`` / ``*.sqlite*`` produce binary diffs.
#   * ``build/**`` / ``**/build/lib/**`` contain duplicated generated trees.
#   * Tests and docs are useful during exploration but should not be submitted.
#   * Project/build configuration exclusions match the current benchmark scope.
#   * Tooling side effects such as ``.openclaw`` and ``AGENTS.md`` are never fixes.
PATCH_DIFF_EXCLUDE_PATHSPECS: tuple[str, ...] = (
    # Every root-anchored rule is paired with a ``**/`` form so the same
    # policy applies to nested paths (e.g. ``pkg/build/`` and ``pkg/tests/``).
    # Test suites and test helper files.
    ":(exclude,glob)tests/**",
    ":(exclude,glob)**/tests/**",
    ":(exclude,glob)test/**",
    ":(exclude,glob)**/test/**",
    ":(exclude,glob)testing/**",
    ":(exclude,glob)**/testing/**",
    ":(exclude,glob)**/test_*.py",
    ":(exclude,glob)**/conftest.py",
    # Documentation and generated reports.
    ":(exclude,glob)docs/**",
    ":(exclude,glob)**/docs/**",
    ":(exclude,glob)doc/**",
    ":(exclude,glob)**/doc/**",
    ":(exclude,glob)**/*.md",
    ":(exclude,glob)**/*.rst",
    ":(exclude,glob)htmlcov/**",
    ":(exclude,glob)**/htmlcov/**",
    ":(exclude,glob)coverage.xml",
    ":(exclude,glob)**/coverage.xml",
    ":(exclude,glob).coverage",
    ":(exclude,glob)**/.coverage",
    ":(exclude,glob).coverage.*",
    ":(exclude,glob)**/.coverage.*",
    # Patch artifacts commonly left by agents.
    ":(exclude,glob)*.patch",
    ":(exclude,glob)**/*.patch",
    ":(exclude,glob)*.diff",
    ":(exclude,glob)**/*.diff",
    ":(exclude,glob)*.rej",
    ":(exclude,glob)**/*.rej",
    ":(exclude,glob)*.orig",
    ":(exclude,glob)**/*.orig",
    ":(exclude,glob)*.tmp",
    ":(exclude,glob)**/*.tmp",
    ":(exclude,glob)*.log",
    ":(exclude,glob)**/*.log",
    # Project and build configuration files. See benchmark-scope note above.
    ":(exclude,glob)pyproject.toml",
    ":(exclude,glob)**/pyproject.toml",
    ":(exclude,glob)setup.py",
    ":(exclude,glob)**/setup.py",
    ":(exclude,glob)setup.cfg",
    ":(exclude,glob)**/setup.cfg",
    ":(exclude,glob)tox.ini",
    ":(exclude,glob)**/tox.ini",
    ":(exclude,glob)requirements*.txt",
    ":(exclude,glob)**/requirements*.txt",
    ":(exclude,glob)requirements/**",
    ":(exclude,glob)**/requirements/**",
    ":(exclude,glob)Pipfile",
    ":(exclude,glob)**/Pipfile",
    ":(exclude,glob)Pipfile.lock",
    ":(exclude,glob)**/Pipfile.lock",
    ":(exclude,glob)poetry.lock",
    ":(exclude,glob)**/poetry.lock",
    ":(exclude,glob)environment.yml",
    ":(exclude,glob)**/environment.yml",
    ":(exclude,glob)environment.yaml",
    ":(exclude,glob)**/environment.yaml",
    ":(exclude,glob)package.json",
    ":(exclude,glob)**/package.json",
    ":(exclude,glob)package-lock.json",
    ":(exclude,glob)**/package-lock.json",
    ":(exclude,glob)yarn.lock",
    ":(exclude,glob)**/yarn.lock",
    ":(exclude,glob)pnpm-lock.yaml",
    ":(exclude,glob)**/pnpm-lock.yaml",
    ":(exclude,glob)Makefile",
    ":(exclude,glob)**/Makefile",
    ":(exclude,glob)Dockerfile",
    ":(exclude,glob)**/Dockerfile",
    ":(exclude,glob)docker-compose*.yml",
    ":(exclude,glob)**/docker-compose*.yml",
    ":(exclude,glob)docker-compose*.yaml",
    ":(exclude,glob)**/docker-compose*.yaml",
    ":(exclude,glob)CMakeLists.txt",
    ":(exclude,glob)**/CMakeLists.txt",
    ":(exclude,glob)cmake/**",
    ":(exclude,glob)**/cmake/**",
    ":(exclude,glob)build.gradle",
    ":(exclude,glob)**/build.gradle",
    ":(exclude,glob)gradle.properties",
    ":(exclude,glob)**/gradle.properties",
    ":(exclude,glob)webpack*.js",
    ":(exclude,glob)**/webpack*.js",
    ":(exclude,glob)gulpfile*.js",
    ":(exclude,glob)**/gulpfile*.js",
    # Build artefacts, dependency directories, and tool caches.
    ":(exclude,glob)**/*.mo",
    ":(exclude,glob)**/*.pyc",
    ":(exclude,glob)**/*.pyo",
    ":(exclude,glob)**/__pycache__/**",
    ":(exclude,glob)**/*.db",
    ":(exclude,glob)**/*.sqlite",
    ":(exclude,glob)**/*.sqlite3",
    ":(exclude,glob)build/**",
    ":(exclude,glob)**/build/**",
    ":(exclude,glob)**/build/lib/**",
    ":(exclude,glob)dist/**",
    ":(exclude,glob)**/dist/**",
    ":(exclude,glob)**/*.egg-info/**",
    ":(exclude,glob).eggs/**",
    ":(exclude,glob)**/.eggs/**",
    ":(exclude,glob)**/node_modules/**",
    ":(exclude,glob).pytest_cache/**",
    ":(exclude,glob)**/.pytest_cache/**",
    ":(exclude,glob).hypothesis/**",
    ":(exclude,glob)**/.hypothesis/**",
    ":(exclude,glob).mypy_cache/**",
    ":(exclude,glob)**/.mypy_cache/**",
    ":(exclude,glob).ruff_cache/**",
    ":(exclude,glob)**/.ruff_cache/**",
    ":(exclude,glob).openclaw/**",
    ":(exclude,glob)**/.openclaw/**",
    ":(exclude,glob).runner/**",
    ":(exclude,glob)**/.runner/**",
    ":(exclude,glob).local/**",
    ":(exclude,glob)**/.local/**",
    ":(exclude,glob)AGENTS.md",
    ":(exclude,glob)**/AGENTS.md",
)

_SECTION_START_RE = re.compile(r"(?m)^(?=diff --git )")
_BINARY_MARKER_RE = re.compile(r"^Binary files .+ differ\s*$")
_GIT_BINARY_PATCH_RE = re.compile(r"^GIT binary patch\s*$")
# A cached diff uses c/ and i/ instead of a/ and b/ with diff.mnemonicPrefix.
_DIFF_HEADER_RE = re.compile(r'^diff --git (?:[aciow]/.*?|"[aciow]/(?:[^"\\]|\\.)*") ([biow]/.*|"[biow]/.*")\s*$')
_QUOTED_DIFF_HEADER_RE = re.compile(r'^diff --git "a/(.*?)" "b/(.*?)"\s*$')
_NO_PREFIX_HEADER_RE = re.compile(r"^diff --git (.+) \1$")
_GIT_PATH_ESCAPE_RE = re.compile(rb'\\([0-3][0-7]{2}|[abtnvfr"\\])')
_GIT_PATH_ESCAPES = bytes.maketrans(b"abtnvfr", b"\a\b\t\n\v\f\r")
_HUNK_RE = re.compile(r"^@@ ")
_NEW_FILE_RE = re.compile(r"^new file mode ")
_DEV_NULL_OLD_RE = re.compile(r"^--- /dev/null(?:\t|\s*$)")
_PLUS_PATH_RE = re.compile(r'^\+\+\+ ("(?:[^"\\]|\\.)*"|[^\t]+)(?:\t|$)')
_COPY_TO_RE = re.compile(r"^copy to (.+)$")
_RENAME_TO_RE = re.compile(r"^rename to (.+)$")
_GITLINK_MODE_RE = re.compile(r"^(?:new file mode|deleted file mode|old mode|new mode) 160000\s*$")
_GITLINK_INDEX_RE = re.compile(r"^index [0-9a-fA-F]+\.\.[0-9a-fA-F]+ 160000\s*$")
_NON_GITLINK_MODE_RE = re.compile(
    r"^(?:(?:new file mode|deleted file mode|old mode|new mode) (?!160000\b)\d+|"
    r"index [0-9a-fA-F]+\.\.[0-9a-fA-F]+ (?!160000\b)\d+)\s*$"
)
_GITLINK_SINGLE_LINE_HUNK_RE = re.compile(r"^@@ -(?:0,0|1(?:,1)?) \+(?:0,0|1(?:,1)?) @@\s*$")
_SUBPROJECT_COMMIT_LINE_RE = re.compile(r"^[+-]Subproject commit [0-9a-fA-F]{7,64}(?:-dirty)?\s*$")
_ROOT_HELPER_NAMES: frozenset[str] = frozenset(
    {
        "debug.py",
        "repro.py",
        "reproduce.py",
        "run_test.py",
        "run_tests.py",
        "test_fix.py",
        "verify_fix.py",
    }
)


def clean_model_patch_diff(diff_text: str) -> str | None:
    """Apply final SWE-bench patch policy to raw ``git diff`` text."""
    cleaned = _strip_binary_only_sections(diff_text) if diff_text.strip() else ""
    cleaned = _strip_gitlink_sections(cleaned) if cleaned.strip() else ""
    cleaned = _strip_new_root_helper_sections(cleaned) if cleaned.strip() else ""
    if not cleaned.strip():
        return None
    # A diffstat or other preamble alone is not a patch.
    if _SECTION_START_RE.search(diff_text) and not _SECTION_START_RE.search(cleaned):
        return None
    return cleaned if cleaned.endswith("\n") else cleaned + "\n"


def _split_diff_sections(diff_text: str) -> list[str]:
    """Split raw ``git diff`` output into non-empty ``diff --git`` sections."""
    preamble, *sections = _SECTION_START_RE.split(diff_text)
    parts = [preamble] if preamble.strip() else []
    parts.extend(part for part in sections if part.partition("\n")[2].strip())
    return parts


def _split_section_header_and_body(section: str) -> tuple[list[str], list[str]]:
    """Split a diff section into header lines (before ``@@ ``) and hunk body lines."""
    # Git separates lines with LF. Unicode line separators can be part of a path.
    lines = [line.removesuffix("\r") for line in section.split("\n")]
    for idx, line in enumerate(lines):
        if _HUNK_RE.match(line):
            return lines[:idx], lines[idx:]
    return lines, []


def _unquote_git_path(path: str) -> str:
    """Decode Git's quoted paths, whose octal escapes represent individual bytes."""
    if len(path) < 2 or path[0] != '"' or path[-1] != '"':
        return path

    def unescape(match: re.Match[bytes]) -> bytes:
        value = match[1]
        if len(value) == 3:
            return bytes([int(value, 8)])
        return value.translate(_GIT_PATH_ESCAPES)

    raw = path[1:-1].encode("utf-8", "surrogateescape")
    return _GIT_PATH_ESCAPE_RE.sub(unescape, raw).decode("utf-8", "surrogateescape")


def _is_binary_section(header_lines: list[str], body_lines: list[str]) -> bool:
    """Return true when a diff section is a binary marker or ``GIT binary patch``."""
    if not header_lines or not header_lines[0].startswith("diff --git "):
        return False
    for line in header_lines[1:]:
        if _GIT_BINARY_PATCH_RE.match(line):
            return True
        if not body_lines and _BINARY_MARKER_RE.match(line):
            return True
    return False


def _strip_binary_only_sections(diff_text: str) -> str:
    """Drop ``diff --git`` sections that only contain binary markers or binary patches."""
    kept: list[str] = []
    for part in _split_diff_sections(diff_text):
        header_lines, body_lines = _split_section_header_and_body(part)
        if _is_binary_section(header_lines, body_lines):
            continue
        kept.append(part)
    return "".join(kept)


def _is_gitlink_section(header_lines: list[str], body_lines: list[str]) -> bool:
    """Return true when a diff section represents a nested gitlink (mode 160000)."""
    if not header_lines or not header_lines[0].startswith("diff --git "):
        return False

    has_non_gitlink_mode = False
    for line in header_lines[1:]:
        if line.startswith(("--- ", "+++ ")):
            break
        if _GITLINK_MODE_RE.match(line) or _GITLINK_INDEX_RE.match(line):
            return True
        if _NON_GITLINK_MODE_RE.match(line):
            has_non_gitlink_mode = True

    if has_non_gitlink_mode or not body_lines:
        return False
    if not _GITLINK_SINGLE_LINE_HUNK_RE.match(body_lines[0]):
        return False

    subproject_lines = 0
    for line in body_lines[1:]:
        if not line:
            continue
        if _SUBPROJECT_COMMIT_LINE_RE.match(line):
            subproject_lines += 1
            continue
        return False
    return 1 <= subproject_lines <= 2


def _strip_gitlink_sections(diff_text: str) -> str:
    """Drop ``diff --git`` sections for nested gitlinks (mode 160000)."""
    kept: list[str] = []
    for part in _split_diff_sections(diff_text):
        header_lines, body_lines = _split_section_header_and_body(part)
        if _is_gitlink_section(header_lines, body_lines):
            continue
        kept.append(part)
    return "".join(kept)


def _is_root_helper_path(path: str) -> bool:
    """Return true for common ad-hoc root-level verification script names."""
    while path.startswith("./"):
        path = path[2:]
    if "/" in path:
        return False
    return (
        path in _ROOT_HELPER_NAMES
        or (path.startswith("verify_") and path.endswith(".py"))
        or (path.startswith("test_") and path.endswith(".py"))
    )


def _extract_new_or_relocated_dest_path(header_lines: list[str]) -> str | None:
    """Return the destination path when a section creates, copies, or renames to it."""
    if not header_lines or not header_lines[0].startswith("diff --git "):
        return None

    is_created = False
    relocated_dest: str | None = None
    plus_dest: str | None = None
    # With --no-prefix a new file repeats the same path, even for a real b/ directory.
    unprefixed = _NO_PREFIX_HEADER_RE.match(header_lines[0])

    for line in header_lines[1:]:
        copy_match = _COPY_TO_RE.match(line)
        if copy_match:
            relocated_dest = _unquote_git_path(copy_match.group(1))
            is_created = True
            continue
        rename_match = _RENAME_TO_RE.match(line)
        if rename_match:
            relocated_dest = _unquote_git_path(rename_match.group(1))
            is_created = True
            continue
        if _NEW_FILE_RE.match(line) or _DEV_NULL_OLD_RE.match(line):
            is_created = True
            continue
        plus_match = _PLUS_PATH_RE.match(line)
        if plus_match:
            plus_dest = _unquote_git_path(plus_match[1])
            continue

    if not is_created:
        return None
    if relocated_dest is not None:
        return relocated_dest
    if unprefixed:
        return plus_dest if plus_dest is not None else _unquote_git_path(unprefixed[1])
    if plus_dest is not None:
        return plus_dest[2:] if plus_dest.startswith(("b/", "i/", "w/", "o/")) else plus_dest
    diff_header = _DIFF_HEADER_RE.match(header_lines[0])
    if diff_header:
        return _unquote_git_path(diff_header[1])[2:]
    return None


def _strip_new_root_helper_sections(diff_text: str) -> str:
    """Drop newly-added, copied, or renamed root helper scripts while preserving tracked files."""
    kept: list[str] = []
    for part in _split_diff_sections(diff_text):
        header_lines, _ = _split_section_header_and_body(part)
        dest_path = _extract_new_or_relocated_dest_path(header_lines)
        if dest_path is not None and _is_root_helper_path(dest_path):
            continue
        kept.append(part)
    return "".join(kept)
