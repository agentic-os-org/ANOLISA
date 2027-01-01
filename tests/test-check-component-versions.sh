#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

CATALOG="distribution/anolisa/manifests/components/tokenless/component.toml"
VERSION=$(grep '^version' src/tokenless/Cargo.toml | head -1 | sed 's/.*"\([^"]*\)".*/\1/')

WORK_DIR=$(mktemp -d)
SNAPSHOT="$WORK_DIR/catalog.snapshot"
BACKUP="$WORK_DIR/catalog.backup"
MISMATCH_LOG="$WORK_DIR/mismatch.log"

# On any exit, restore the catalog byte-for-byte from the snapshot taken
# before the first mutation, and only then remove the temporary files.
# `git checkout` is deliberately not used: it would silently discard an
# unrelated uncommitted catalog edit, and it fails in a source tree without
# Git (which would leave the drifted catalog in place).
trap 'if [ -f "${SNAPSHOT:-}" ]; then cp "$SNAPSHOT" "$CATALOG"; fi; rm -rf "$WORK_DIR"' EXIT
cp "$CATALOG" "$SNAPSHOT"

# Baseline: all metadata is currently synchronized.
python3 scripts/check-component-versions.py

# Bump only the catalog version field to a bogus value. The version travels
# through an environment variable and is re.escape()d, so SemVer build
# metadata (e.g. 0.7.4+build.1) cannot be misread as shell or regex syntax.
drift_version() {
    CATALOG_PATH="$1" CARGO_VERSION="$2" python3 - << 'PYEOF'
import os
import pathlib
import re

path = pathlib.Path(os.environ["CATALOG_PATH"])
version = os.environ["CARGO_VERSION"]
text = path.read_text()
pattern = re.compile(r'^(version = ")' + re.escape(version) + r'(")', re.M)
new_text, count = pattern.subn(r"\g<1>99.99.99\g<2>", text, count=1)
if count != 1:
    raise SystemExit(f"ERROR: catalog version line for {version!r} not found in {path}")
path.write_text(new_text)
PYEOF
}

expect_version_mismatch() {
    if python3 scripts/check-component-versions.py > "$MISMATCH_LOG" 2>&1; then
        echo "ERROR: check-component-versions.py did not fail on mismatched tokenless catalog version" >&2
        exit 1
    fi
    if ! grep -qF "$CATALOG" "$MISMATCH_LOG"; then
        echo "ERROR: mismatch output did not mention $CATALOG" >&2
        cat "$MISMATCH_LOG" >&2
        exit 1
    fi
}

restore_from_backup() {
    cp "$BACKUP" "$CATALOG"
    if ! cmp -s "$CATALOG" "$BACKUP"; then
        echo "ERROR: catalog was not restored byte-for-byte from its backup" >&2
        exit 1
    fi
}

# Case 1: a drifted catalog version is rejected and the fixture comes back
# byte-for-byte from its backup.
cp "$CATALOG" "$BACKUP"
drift_version "$CATALOG" "$VERSION"
expect_version_mismatch
restore_from_backup

# Case 2: a pre-existing uncommitted catalog edit that leaves the version
# synchronized survives the test byte-for-byte.
printf '\n# local wip: note unrelated to the version field\n' >> "$CATALOG"
cp "$CATALOG" "$BACKUP"
drift_version "$CATALOG" "$VERSION"
expect_version_mismatch
restore_from_backup
if ! grep -qF 'local wip' "$CATALOG"; then
    echo "ERROR: unrelated uncommitted catalog edit was lost during the test" >&2
    exit 1
fi
cp "$SNAPSHOT" "$CATALOG"

# Case 3: a version containing SemVer build metadata (+ is a regex quantifier
# when unescaped) is still substituted exactly once.
BUILD_METADATA_FIXTURE="$WORK_DIR/catalog-build-metadata.toml"
printf '[component]\nname = "tokenless"\nversion = "0.7.4+build.1"\n' > "$BUILD_METADATA_FIXTURE"
drift_version "$BUILD_METADATA_FIXTURE" "0.7.4+build.1"
if ! grep -q '^version = "99.99.99"$' "$BUILD_METADATA_FIXTURE"; then
    echo "ERROR: build-metadata version was not substituted (regex escaping broken?)" >&2
    cat "$BUILD_METADATA_FIXTURE" >&2
    exit 1
fi

# Case 4: byte-for-byte backup restoration also works outside any Git tree.
NOGIT_DIR="$WORK_DIR/no-git"
mkdir -p "$NOGIT_DIR"
cp "$CATALOG" "$NOGIT_DIR/component.toml"
NOGIT_BACKUP="$NOGIT_DIR/component.toml.backup"
cp "$NOGIT_DIR/component.toml" "$NOGIT_BACKUP"
drift_version "$NOGIT_DIR/component.toml" "$VERSION"
cp "$NOGIT_BACKUP" "$NOGIT_DIR/component.toml"
if ! cmp -s "$NOGIT_DIR/component.toml" "$NOGIT_BACKUP"; then
    echo "ERROR: catalog was not restored byte-for-byte outside a Git tree" >&2
    exit 1
fi

# The os-skills extension metadata must follow the component's version.
TEST_ROOT="$WORK_DIR" python3 - <<'PYEOF'
import importlib.util
import json
import os
from pathlib import Path

spec = importlib.util.spec_from_file_location("component_versions", "scripts/check-component-versions.py")
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)
source = "src/os-skills/component.toml"
target = "src/os-skills/cosh-extension.json"
assert (source, target) in checker.TOML_CONTRACTS
checker.ROOT = Path(os.environ["TEST_ROOT"])
(checker.ROOT / source).parent.mkdir(parents=True)
(checker.ROOT / source).write_text('[component]\nversion = "1.2.3"\n')
(checker.ROOT / target).write_text(json.dumps({"version": "1.2.3"}))
errors = []
checker.check_equal(errors, source, target)
assert not errors, errors
(checker.ROOT / target).write_text(json.dumps({"version": "1.2.2"}))
checker.check_equal(errors, source, target)
assert len(errors) == 1 and target in errors[0], errors

# Malformed metadata must fail cleanly, never crash or pass by regex luck:
# a dependency table's version is not the component version, invalid TOML
# is an error even when a version line survives, and a JSON array is a
# clean ValueError rather than an AttributeError traceback.
(checker.ROOT / source).write_text(
    '[dependencies.foo]\nversion = "9.9.9"\n[package]\nversion = "1.2.3"\n'
)
assert checker.read_toml_version(source) == "1.2.3"
(checker.ROOT / source).write_text('[component\nversion = "1.2.3"\n')
try:
    checker.read_toml_version(source)
    raise AssertionError("invalid TOML was accepted")
except ValueError as error:
    assert "invalid TOML" in str(error), error
(checker.ROOT / target).write_text('["1.2.3"]')
try:
    checker.read_json_version(target)
    raise AssertionError("JSON array was accepted")
except ValueError as error:
    assert "no JSON version field" in str(error), error

# The no-tomllib fallback (Python < 3.11, which plain CI python3 may be)
# must reach the same verdicts: dependency versions are skipped and a
# malformed table header is invalid TOML, not a regex pass.
real_tomllib = checker.tomllib
checker.tomllib = None
try:
    (checker.ROOT / source).write_text(
        '[dependencies.foo]\nversion = "9.9.9"\n[package]\nversion = "1.2.3"\n'
    )
    assert checker.read_toml_version(source) == "1.2.3"
    (checker.ROOT / source).write_text('[component\nversion = "1.2.3"\n')
    try:
        checker.read_toml_version(source)
        raise AssertionError("invalid TOML was accepted by the fallback")
    except ValueError as error:
        assert "invalid TOML" in str(error), error
    # Valid TOML must not be rejected by the fallback: array tables,
    # a comment after a table header, and header-looking lines inside
    # a multiline string (whose fake version must also be ignored).
    (checker.ROOT / source).write_text(
        '[[bin]]\nname = "tool"\n[package] # metadata\nversion = "1.2.3"\n'
    )
    assert checker.read_toml_version(source) == "1.2.3"
    (checker.ROOT / source).write_text(
        '[package]\ndescription = """\n[example\nversion = "9.9.9"\n"""\nversion = "1.2.3"\n'
    )
    assert checker.read_toml_version(source) == "1.2.3"
    # A multiline delimiter inside a comment or a quoted string is
    # text, not a string opener; quoted table keys may hold characters
    # a bare key cannot (["meta#data"], ["元数据"]).
    # Content quotes before a multiline closing delimiter belong to
    # the string: the whole quote run is consumed, so the array's
    # closing bracket stays structural (basic and literal, nested).
    # Quoted keys decode with TOML escapes, both unicode forms.
    for fixture in (
        'note = ["""abc"""", "x"]\n[package]\nversion = "0.2.17"\n',
        "note = ['''abc'''', 'x']\n[package]\nversion = \"0.2.17\"\n",
        'note = [["""abc' + '"' * 5 + ']]\n[package]\nversion = "0.2.17"\n',
        '["\\U00000070ackage"]\nversion = "0.2.17"\n',
        '["\\u0070ackage"]\nversion = "0.2.17"\n',
    ):
        (checker.ROOT / source).write_text(fixture)
        assert checker.read_toml_version(source) == "0.2.17", fixture
    for fixture in (
        '# note = """\n[package]\nversion = "0.2.17"\n',
        "[package]\nnote = 'example = \"\"\"'\nversion = \"0.2.17\"\n",
        '["meta#data"]\nkey = 1\n[package]\nversion = "0.2.17"\n',
        '["元数据"]\nkey = 1\n[package]\nversion = "0.2.17"\n',
    ):
        (checker.ROOT / source).write_text(fixture)
        assert checker.read_toml_version(source) == "0.2.17", fixture
finally:
    checker.tomllib = real_tomllib

# A lock whose packages container (or its root entry) is present but the
# wrong type is structural corruption: it must produce a named gate
# error at each level, never skip the root-package check and pass.
lock_path = "src/agent-memory/adapters/agent-memory/openclaw/package-lock.json"
lock_file = checker.ROOT / lock_path
lock_file.parent.mkdir(parents=True, exist_ok=True)
for broken in (
    {"version": "1.2.3", "packages": []},
    {"version": "1.2.3", "packages": "1.2.3"},
    {"version": "1.2.3", "packages": None},
    {"version": "1.2.3", "packages": {"": "1.2.3"}},
):
    lock_file.write_text(json.dumps(broken))
    errors = []
    checker.check_agent_memory_lock(errors, "1.2.3")
    assert len(errors) == 1 and "packages" in errors[0], (broken, errors)
lock_file.write_text(json.dumps({"version": "1.2.3", "packages": {"": {"version": "1.2.3"}}}))
errors = []
checker.check_agent_memory_lock(errors, "1.2.3")
assert not errors, errors
PYEOF

# The tree must be back in its pre-test state and synchronized.
if ! cmp -s "$CATALOG" "$SNAPSHOT"; then
    echo "ERROR: catalog differs from its pre-test state" >&2
    exit 1
fi
python3 scripts/check-component-versions.py

echo "Tokenless catalog version regression tests passed"
