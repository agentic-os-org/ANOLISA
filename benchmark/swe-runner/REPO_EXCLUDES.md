# SWE Runner Repository Excludes

`install_repo_exclude_rules()` in
`src/swe_runner/run/workspace/repo_excludes.py` appends the shared
`REPO_EXCLUDE_RULES` to `.git/info/exclude` before the agent runs, so
`git add -A` does not stage tooling side effects.

Existing entries are compared with Git's own line and pattern semantics: a
leading UTF-8 BOM at the start of the file is ignored, lines split on `\n` and
end at NUL, one trailing `\r` is ignored, and unescaped trailing spaces are
trimmed while leading whitespace and trailing tabs stay part of the pattern.
A space preceded by an odd number of backslashes is kept as part of the
pattern. Existing bytes are preserved verbatim as a prefix and repeated calls
are idempotent.

Known limitation: the installer checks whether a rule line is present and does
not evaluate negation entries such as `!*.pyc` after `*.pyc`.
