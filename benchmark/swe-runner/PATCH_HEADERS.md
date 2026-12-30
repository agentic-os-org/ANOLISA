# Patch diff headers

`swe_runner.run.workspace.patch_policy` parses the section headers of a model
patch to drop binary, gitlink, and root-helper noise before the patch is
applied.

## Header shapes

Git writes a patch section header in one of these forms:

- unquoted `a/` and `b/` prefixes: `diff --git a/pkg/app.py b/pkg/app.py`;
- quoted, used whenever a path needs C-style escaping:
  `diff --git "a/pkg/app.py" "b/pkg/app.py"`;
- mnemonic prefixes from `diff.mnemonicPrefix`, for example `c/` and `i/` for
  a cached diff or `i/` and `w/` for a worktree diff:
  `diff --git c/pkg/app.py i/pkg/app.py`;
- no prefix with `--no-prefix`, where both paths repeat:
  `diff --git pkg/app.py pkg/app.py`, matched by `_NO_PREFIX_HEADER_RE`.

`_DIFF_HEADER_RE` matches the prefixed forms (the source side uses one of
`a/`, `c/`, `i/`, `o/` or `w/`, the destination side one of `b/`, `i/`, `o/`
or `w/`), and both patterns end in `\s*$` because git may pad the header line
with whitespace. The destination path in the header is only a fallback: a
`+++` line or a `rename to` / `copy to` line, when present, wins. A no-prefix
header keeps the path as written, so a real `b/` directory is not mistaken
for a prefix.

## Quoted paths

`_unquote_git_path` decodes Git's C-style escapes: octal byte escapes such as
`\303\251` are decoded as bytes and read back as UTF-8, and `\t`, `\"`, `\\`
and the other single-character escapes are unescaped. `_QUOTED_DIFF_HEADER_RE`
remains the standalone pattern for a quoted `a/`/`b/` header and is pinned by
the regression test below.

## Section splitting

Sections are split on lines that start with `diff --git `, and lines are split
on LF only (a CR before the LF is dropped) because a Unicode line separator
can be part of a quoted path. A section with no body after its first line, a
binary section that also carries `---`/`+++` lines, and a diff that only
contains preamble text such as a diffstat are not changes: a header-only
section is dropped, and `clean_model_patch_diff` returns `None` when no
section survives.

## Why the pattern must be a raw string

`_QUOTED_DIFF_HEADER_RE` is compiled from a non-raw literal only if the `\s`
is left as a one-character escape. Python 3.12 reports
`SyntaxWarning: invalid escape sequence '\s'` at import time, and a future
Python version turns that into an error. The pattern is therefore declared as
a raw string (`r'^diff --git "a/(.*?)" "b/(.*?)"\s*$'`); the matching behavior
is unchanged.

## Regression coverage

`tests/unit/run/test_patch_policy_quoted_header_regex.py` compiles the module
source with `SyntaxWarning` promoted to an error, asserts the pattern is raw
and still anchored on trailing whitespace, and checks that quoted headers
(including a created file with spaces) resolve to the expected destination
path.

`tests/unit/run/test_patch_policy_cleaning.py` covers quoted and escaped
paths, mnemonic and no-prefix headers, preamble-only and header-only diffs,
binary and gitlink sections, and the exclusion pathspecs for the tooling
directories listed in `REPO_EXCLUDE_RULES`.
