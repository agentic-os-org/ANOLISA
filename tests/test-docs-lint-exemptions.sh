#!/usr/bin/env bash
# Regression tests for the en/zh parity exemptions in scripts/docs-lint.sh.
#
# .github/docs-lint-exemptions.txt documents its entries as paths relative to
# docs/user-guide/<lang>/ (for example `agent-sec-core/playbook.md`), but the
# parity check listed the same files as `./agent-sec-core/playbook.md` from
# `find`. Matching the two forms verbatim meant every documented exemption was
# ignored, so a file pending translation still failed the lint even though
# website/scripts/validate-locales.mjs — which reads the same file — exempted it.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LINT="$ROOT_DIR/scripts/docs-lint.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

pass=0
failed=0

ok() { printf '  ok: %s\n' "$1"; pass=$((pass + 1)); }
not_ok() { printf '  not ok: %s\n' "$1"; failed=$((failed + 1)); }

# Build a fixture repository whose user guide is missing one translation, and
# whose developer guide / contribute trees are mirrored.
fixture() {
    local root="$1"
    rm -rf "$root"
    mkdir -p "$root/scripts" "$root/.github"
    cp "$LINT" "$root/scripts/docs-lint.sh"
    for locale in en zh; do
        mkdir -p "$root/docs/user-guide/$locale/guide" "$root/docs/developer-guide/$locale" \
            "$root/contribute/$locale"
        printf '# Shared\n' > "$root/docs/user-guide/$locale/index.md"
        printf '# Guide\n' > "$root/docs/developer-guide/$locale/index.md"
        printf '# Contribute\n' > "$root/contribute/$locale/index.md"
    done
    printf '# English only\n' > "$root/docs/user-guide/en/guide/pending.md"
    git -C "$root" init -q
    git -C "$root" add -A
}

write_exemptions() {
    local root="$1"
    shift
    printf '%s\n' "$@" > "$root/.github/docs-lint-exemptions.txt"
}

run_lint() {
    (cd "$1" && bash scripts/docs-lint.sh) >"$WORK/out" 2>&1
}

check_exit() {
    local want="$1" label="$2"
    if [ "$want" -eq 0 ]; then
        if run_lint "$WORK/repo"; then ok "$label"; else
            cat "$WORK/out"
            not_ok "$label"
        fi
    else
        if run_lint "$WORK/repo"; then
            cat "$WORK/out"
            not_ok "$label"
        else ok "$label"; fi
    fi
}

fixture "$WORK/repo"

# Control: an unexempted missing translation must still fail the lint.
write_exemptions "$WORK/repo" '# Files exempt from the en/zh tree parity check.' \
    '' 'guide/other.md'
check_exit 1 'missing translation without an exemption fails'

# The documented form (relative to docs/user-guide/<lang>/) must be honored.
write_exemptions "$WORK/repo" '# Files exempt from the en/zh tree parity check.' \
    'guide/pending.md'
check_exit 0 'documented relative exemption path is honored'

# `find` prints `./guide/pending.md`; an entry in that form keeps working, and
# CRLF/whitespace from Windows editors must not defeat the match either.
printf './guide/pending.md\r\n' > "$WORK/repo/.github/docs-lint-exemptions.txt"
check_exit 0 'exemption with a leading ./ and CRLF is honored'

# A commented-out entry must not exempt anything.
write_exemptions "$WORK/repo" '# guide/pending.md'
check_exit 1 'commented-out exemption does not exempt'

printf '%d passed, %d failed\n' "$pass" "$failed"
[ "$failed" -eq 0 ]
