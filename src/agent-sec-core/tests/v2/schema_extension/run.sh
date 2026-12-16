#!/usr/bin/env bash
# Rebuild the normal Cedar frontend with a future schema in an isolated source tree.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
component=$(cd "$here/../../.." && pwd)
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
tar -C "$component" --exclude=target -cf - v2 linux-sandbox | tar -C "$temp" -xf -
cd "$temp/v2"
cp "$here/selection.rs" apps/asc-daemon/tests/schema_extension.rs
# The altered embedded schema must never populate the shipping workspace's Cargo target.
export CARGO_TARGET_DIR="$temp/target"
cargo test --locked -p asc-daemon --test schema_extension original_schema_rejects_future_values -- --exact

python3 - <<'PY'
from pathlib import Path

schema = Path("crates/asc-policy-cedar/schema/seccore.cedarschema")
text = schema.read_text()
entity = 'entity WriteOperation enum ['
action = 'action "file.read" appliesTo {'
assert text.count(entity) == text.count(action) == 1
schema.write_text(text.replace(entity, entity + '"archive", ').replace(
    action,
    'action "file.audit" appliesTo { principal: Subject, resource: File, context: FileReadContext };\n    ' + action,
))

reference = Path("crates/asc-policy-cedar/src/schema.rs")
source = reference.read_text()
revision = "pub const SCHEMA_REVISION: u32 = "
old = source.split(revision)[1].split(";")[0]
reference.write_text(source.replace(f"{revision}{old};", f"{revision}{int(old) + 1};"))
print(f"Compiling policy schema revision {old} -> {int(old) + 1} with archive and file.audit")
PY
export PEP_TEST_PLANS="$temp/plans"
mkdir "$PEP_TEST_PLANS"
cargo test --locked -p asc-daemon --test schema_extension extended_
PYTHONPATH="$PWD/gateway/addon" python3 -B "$here/gateway_decisions.py" "$PEP_TEST_PLANS"
