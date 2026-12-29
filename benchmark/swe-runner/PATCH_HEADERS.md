# Patch diff headers

`swe_runner.run.workspace.patch_policy` parses the section headers of a model
patch to drop binary, gitlink, and root-helper noise before the patch is
applied.

## Header shapes

Git writes a patch section header in one of two forms:

- unquoted: `diff --git a/pkg/app.py b/pkg/app.py`, matched by
  `_DIFF_HEADER_RE`;
- quoted, used whenever a path needs C-style escaping:
  `diff --git "a/pkg/app.py" "b/pkg/app.py"`, matched by
  `_QUOTED_DIFF_HEADER_RE`.

Both patterns end in `\s*$` because git may pad the header line with
whitespace, and both capture the `a/` and `b/` paths so the section can be
classified as a created or relocated file.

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
