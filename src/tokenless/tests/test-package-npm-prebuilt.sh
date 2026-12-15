#!/usr/bin/env bash
# Verify npm packaging consumes, validates, and preserves prebuilt binaries.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d /tmp/tokenless-npm-package-test.XXXXXX)"
PREBUILT="$ROOT/target/npm-prebuilt"
BACKUP="$TMP/npm-prebuilt.backup"
TEST_TOOLS="$TMP/tools"
LEGACY_AGENTSCOPE="$ROOT/adapters/tokenless/agentscope"
LEGACY_AGENTSCOPE_BACKUP="$TMP/legacy-agentscope.backup"
CACHE_FIXTURE=""
QWENWORK_PLUGIN="$ROOT/adapters/tokenless/qwenwork/.qoder-plugin/plugin.json"
STALE_PLUGIN_SEEDED=0
OPENCLAW_INDEX="$ROOT/adapters/tokenless/openclaw/dist/index.js"
OPENCLAW_INDEX_MOVED=0

cleanup() {
    if [[ -n "$CACHE_FIXTURE" ]]; then
        rm -rf "$CACHE_FIXTURE"
    fi
    if [[ "$STALE_PLUGIN_SEEDED" = 1 ]]; then
        if [[ -f "$TMP/qwenwork-plugin.json" ]]; then
            mv "$TMP/qwenwork-plugin.json" "$QWENWORK_PLUGIN"
        else
            rm -f "$QWENWORK_PLUGIN"
        fi
    fi
    if [[ "$OPENCLAW_INDEX_MOVED" = 1 && -f "$TMP/openclaw-index.js.backup" ]]; then
        if [[ -d "$OPENCLAW_INDEX" && ! -L "$OPENCLAW_INDEX" ]]; then
            rmdir "$OPENCLAW_INDEX"
        fi
        mkdir -p "$(dirname "$OPENCLAW_INDEX")"
        mv "$TMP/openclaw-index.js.backup" "$OPENCLAW_INDEX"
    fi
    rm -rf "$PREBUILT"
    rm -rf "$LEGACY_AGENTSCOPE"
    if [[ -e "$BACKUP" ]]; then
        mv "$BACKUP" "$PREBUILT"
    fi
    if [[ -e "$LEGACY_AGENTSCOPE_BACKUP" ]]; then
        mv "$LEGACY_AGENTSCOPE_BACKUP" "$LEGACY_AGENTSCOPE"
    fi
    rm -rf "$TMP"
}
trap cleanup EXIT

if [[ -e "$PREBUILT" ]]; then
    mv "$PREBUILT" "$BACKUP"
fi
if [[ -e "$LEGACY_AGENTSCOPE" ]]; then
    mv "$LEGACY_AGENTSCOPE" "$LEGACY_AGENTSCOPE_BACKUP"
fi

mkdir -p \
    "$LEGACY_AGENTSCOPE/build/lib/tokenless_agentscope" \
    "$LEGACY_AGENTSCOPE/src/anolisa_tokenless_agentscope.egg-info"
printf '[build-system]\nrequires = ["setuptools"]\n' \
    > "$LEGACY_AGENTSCOPE/pyproject.toml"
printf 'legacy build output\n' \
    > "$LEGACY_AGENTSCOPE/build/lib/tokenless_agentscope/middleware.py"
printf 'Name: anolisa-tokenless-agentscope\n' \
    > "$LEGACY_AGENTSCOPE/src/anolisa_tokenless_agentscope.egg-info/PKG-INFO"

# Exercise cache exclusion through both common/ and the dereferenced shared/.
# Keep unrelated developer bytecode intact when restoring the source tree.
CACHE_FIXTURE="$(mktemp -d "$ROOT/adapters/tokenless/common/hooks/.package-cache-test.XXXXXX")"
mkdir -p "$CACHE_FIXTURE/__pycache__"
printf 'stale bytecode\n' > "$CACHE_FIXTURE/__pycache__/hook.cpython-312.pyc"
printf 'stale bytecode\n' > "$CACHE_FIXTURE/legacy.pyc"
printf 'stale bytecode\n' > "$CACHE_FIXTURE/legacy.pyo"

mkdir -p "$TEST_TOOLS"
cat >"$TEST_TOOLS/readelf" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
input="${@: -1}"
grep -aoE 'GLIBC_[0-9]+\.[0-9]+(\.[0-9]+)?' "$input" || true
SH
chmod 0755 "$TEST_TOOLS/readelf"
export PATH="$TEST_TOOLS:$PATH"

make_binaries() {
    local target="$1"
    local destination="$PREBUILT/$target"

    mkdir -p "$destination"
    python3 - "$target" "$destination" <<'PY'
import pathlib
import struct
import sys

target, destination = sys.argv[1:]
root = pathlib.Path(destination)
if target.startswith("linux-"):
    machine = {"linux-x64": 62, "linux-arm64": 183}[target]
    header = bytearray(64)
    header[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<H", header, 16, 2)
    struct.pack_into("<H", header, 18, machine)
    struct.pack_into("<I", header, 20, 1)
    content = bytes(header) + b"\nGLIBC_2.17\n"
elif target.startswith("darwin-"):
    cpu = {"darwin-x64": 0x01000007, "darwin-arm64": 0x0100000C}[target]
    content = struct.pack("<IiiIIIII", 0xFEEDFACF, cpu, 0, 2, 0, 0, 0, 0)
else:
    assert target == "win32-x64"
    header = bytearray(90)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 60, 64)
    struct.pack_into("<I", header, 64, 0x4550)
    struct.pack_into("<H", header, 68, 0x8664)
    struct.pack_into("<H", header, 88, 0x20B)
    content = bytes(header)
name = "tokenless.exe" if target == "win32-x64" else "tokenless"
(root / name).write_bytes(content + f"\n{name}-{target}\n".encode())
PY
    local suffix=""
    if [[ "$target" == "win32-x64" ]]; then suffix=".exe"; fi
    chmod 0755 "$destination/tokenless$suffix"
}

for target in win32-x64 linux-x64 linux-arm64 darwin-x64 darwin-arm64; do
    make_binaries "$target"
done

SKIP_ADAPTER_BUILD="${TOKENLESS_SKIP_ADAPTER_BUILD:-0}"
INITIAL_BUILD_FLAG=()
if [[ "$SKIP_ADAPTER_BUILD" = 1 ]]; then
    INITIAL_BUILD_FLAG=(--skip-adapter-build)
fi

cp "$PREBUILT/linux-x64/"* "$PREBUILT/linux-arm64/"
if node "$ROOT/packaging/npm/package-npm.js" --target linux-arm64 ${INITIAL_BUILD_FLAG[@]+"${INITIAL_BUILD_FLAG[@]}"} \
    >"$TMP/mismatch.out" 2>&1; then
    echo "ERROR: npm packer accepted mislabeled x86_64 binaries as arm64" >&2
    exit 1
fi
grep -Fq 'does not match linux-arm64' "$TMP/mismatch.out"
make_binaries linux-arm64

python3 - "$PREBUILT/linux-x64/tokenless" <<'PY'
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
path.write_bytes(path.read_bytes().replace(b"GLIBC_2.17", b"GLIBC_2.18"))
PY
if ! node "$ROOT/packaging/npm/package-npm.js" --target linux-x64 ${INITIAL_BUILD_FLAG[@]+"${INITIAL_BUILD_FLAG[@]}"} \
    >"$TMP/glibc.out" 2>&1; then
    echo "ERROR: npm packer rejected a binary above the GLIBC 2.17 baseline" >&2
    exit 1
fi
grep -Fq 'requires GLIBC_2.18' "$TMP/glibc.out"
make_binaries linux-x64

check_selector() {
    local selector="$1"
    local expected="$2"
    node "$ROOT/packaging/npm/package-npm.js" --target "$selector" --skip-adapter-build >"$TMP/selector.out"
    grep -Fq "Targets: $expected" "$TMP/selector.out"
}

check_selector x86_64 'win32-x64, linux-x64, darwin-x64'
check_selector arm64 'linux-arm64, darwin-arm64'
check_selector linux 'linux-x64, linux-arm64'
check_selector aarch64-apple-darwin 'darwin-arm64'

# A newer generated file must not bypass template stamping in the npm copy.
if [[ -f "$QWENWORK_PLUGIN" ]]; then
    cp -p "$QWENWORK_PLUGIN" "$TMP/qwenwork-plugin.json"
fi
STALE_PLUGIN_SEEDED=1
printf '{"name":"tokenless","version":"0.0.0-stale"}\n' > "$QWENWORK_PLUGIN"
node "$ROOT/packaging/npm/package-npm.js" --all --skip-adapter-build
test ! -e "$ROOT/npm/dist/tokenless/adapters/tokenless/agentscope"

# Inspect the published tarball: staging can contain working symlinks that
# npm pack silently omits, leaving an installed Agent plugin without hooks.
mkdir -p "$TMP/npm-root"
tar -xzpf "$ROOT/npm/dist/tokenless/"*.tgz -C "$TMP/npm-root"
for agent in claude-code qwencode; do
    dispatcher="$TMP/npm-root/package/adapters/tokenless/$agent/hooks/run-hook.sh"
    test -f "$dispatcher"
    test ! -L "$dispatcher"
    cmp "$ROOT/adapters/tokenless/common/hooks/run-hook.sh" "$dispatcher"
    test "$(stat -c '%a' "$dispatcher")" = 755
    bash -n "$dispatcher"
done

python3 - "$ROOT" "$ROOT/npm/dist/tokenless" "$TMP/npm-root/package" <<'PY'
import json
from pathlib import Path
import re
import sys

root, *packages = map(Path, sys.argv[1:])
version = re.search(
    r'(?ms)^\[workspace\.package\]\s*$.*?^version\s*=\s*"([^"]+)"',
    (root / "Cargo.toml").read_text(),
).group(1)
repo = "https://github.com/agentic-os-org/ANOLISA"
npm = root / "npm"
checked = json.loads((npm / "package.json").read_text())
assert checked["repository"]["url"] == repo
for target in ("win32-x64", "linux-x64", "linux-arm64", "darwin-x64", "darwin-arm64"):
    platform = json.loads((npm / "platforms" / target / "package.json").read_text())
    built = json.loads((npm / "dist" / f"tokenless-{target}" / "package.json").read_text())
    assert platform["repository"]["url"] == repo, target
    assert built["repository"]["url"] == f"git+{repo}.git", target
source = root / "adapters/tokenless"
manifest = json.loads((source / "manifest.json.in").read_text().replace("@VERSION@", version))
assert "qwenwork" in manifest["targets"]
contract = (root / "packaging/anolisa/component.toml.in").read_text()
assert set(manifest["targets"]) == set(re.findall(r'^framework\s*=\s*"([^"]+)"', contract, re.M))
plugin = json.loads(
    (source / "qwenwork/.qoder-plugin/plugin.json.in").read_text().replace("@VERSION@", version)
)
required = (
    ".qoder-plugin/plugin.json", "hooks/hooks.json", "hooks/run-hook.sh",
    "scripts/detect.sh", "scripts/install.sh", "scripts/uninstall.sh", "scripts/lifecycle.py",
    "hooks/shared/hook_utils.py", "hooks/shared/rewrite_hook.py",
    "hooks/shared/compress_response_hook.py", "hooks/shared/tool_categories.json",
)
for package in packages:
    built = json.loads((package / "package.json").read_text())
    assert built["repository"]["url"] == f"git+{repo}.git", package
    assert built["homepage"] == checked["homepage"] == f"{repo}/tree/main/src/tokenless"
    readme = (package / "README.md").read_text()
    assert f"git clone {repo}.git anolisa\ncd anolisa/src/tokenless\n" in readme, package
    adapters = package / "adapters/tokenless"
    assert json.loads((adapters / "manifest.json").read_text()) == manifest
    assert json.loads((adapters / "qwenwork/.qoder-plugin/plugin.json").read_text()) == plugin
    assert (adapters / "qwenwork/hooks/shared").is_dir()
    for path in adapters.rglob("*"):
        assert not path.is_symlink(), path
        assert "__pycache__" not in path.parts, path
        assert path.suffix not in (".pyc", ".pyo", ".in"), path
    for relative in required:
        path = adapters / "qwenwork" / relative
        assert path.is_file(), path
        if path.suffix in (".sh", ".py"):
            assert path.stat().st_mode & 0o777 == 0o755, path
    for common in (source / "common/hooks").iterdir():
        if common.is_file() and common.suffix in (".py", ".sh", ".json"):
            shared = adapters / "qwenwork/hooks/shared" / common.name
            assert shared.read_bytes() == common.read_bytes(), shared
PY

for target in win32-x64 linux-x64 linux-arm64 darwin-x64 darwin-arm64; do
    package="$ROOT/npm/dist/tokenless-$target"
    test -f "$package/package.json"
    test -f "$package"/*.tgz
    binary=tokenless
    if [[ "$target" = win32-x64 ]]; then binary="$binary.exe"; fi
    cmp "$PREBUILT/$target/$binary" "$package/bin/$binary"
    test "$(stat -c '%a' "$package/bin/$binary")" = 755
    # RTK is linked into tokenless; no standalone helper may ship.
    test ! -e "$package/bin/rtk"
    test ! -e "$package/bin/rtk.exe"
done

# Platform packages must not declare bin entries: they would collide with
# the root package's tokenless bin, and npm resolves such
# collisions by removing every conflicting .bin link, leaving installs
# without a tokenless executable. The root package's postinstall links its
# bins to these platform binaries instead (esbuild's platform packages use
# the same model).
for target in win32-x64 linux-x64 linux-arm64 darwin-x64 darwin-arm64; do
    node - "$ROOT/npm/dist/tokenless-$target/package.json" <<'JS'
const fs = require('node:fs');
const manifest = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
if (manifest.bin !== undefined) {
  throw new Error(
    `${manifest.name} must not declare bin entries; ` +
    'the root package owns the tokenless bin name',
  );
}
JS
done

node - "$ROOT/npm/dist/tokenless/package.json" <<'JS'
const fs = require('node:fs');
const manifest = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const expected = [
  '@anolisa/tokenless-win32-x64',
  '@anolisa/tokenless-linux-x64',
  '@anolisa/tokenless-linux-arm64',
  '@anolisa/tokenless-darwin-x64',
  '@anolisa/tokenless-darwin-arm64',
];
for (const name of expected) {
  if (manifest.optionalDependencies?.[name] !== manifest.version) {
    throw new Error(`missing optional dependency ${name}`);
  }
}
JS

test -f "$ROOT/npm/dist/tokenless/adapters/tokenless/dsh/package.json"
test -f "$ROOT/npm/dist/tokenless/adapters/tokenless/dsh/cordis.patch.yml"
test -f "$ROOT/npm/dist/tokenless/adapters/tokenless/dsh/dist/index.js"
node - "$ROOT/npm/dist/tokenless/adapters/tokenless/dsh/package.json" <<'JS'
const fs = require('node:fs');
const manifest = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
if (manifest.name !== '@anolisa/dsh-tokenless') throw new Error('wrong dsh package name');
if (manifest.dsh?.bundle?.patch !== './cordis.patch.yml') {
  throw new Error('dsh bundle patch contract missing');
}
JS

# Verify --skip-adapter-build rejects missing or directory adapter outputs before replacing npm/dist.
touch "$ROOT/npm/dist/.preserve-sentinel"
mv "$OPENCLAW_INDEX" "$TMP/openclaw-index.js.backup"
OPENCLAW_INDEX_MOVED=1
if node "$ROOT/packaging/npm/package-npm.js" --target linux-x64 --skip-adapter-build \
    >"$TMP/missing-adapter.out" 2>&1; then
    echo "ERROR: npm packer accepted missing OpenClaw bundle under --skip-adapter-build" >&2
    exit 1
fi
grep -Fq 'OpenClaw plugin build did not produce' "$TMP/missing-adapter.out"
test -f "$ROOT/npm/dist/.preserve-sentinel"
mkdir -p "$OPENCLAW_INDEX"
if node "$ROOT/packaging/npm/package-npm.js" --target linux-x64 --skip-adapter-build \
    >"$TMP/dir-adapter.out" 2>&1; then
    echo "ERROR: npm packer accepted a directory for OpenClaw bundle under --skip-adapter-build" >&2
    exit 1
fi
grep -Fq 'OpenClaw plugin build did not produce' "$TMP/dir-adapter.out"
test -f "$ROOT/npm/dist/.preserve-sentinel"
rmdir "$OPENCLAW_INDEX"
mv "$TMP/openclaw-index.js.backup" "$OPENCLAW_INDEX"
OPENCLAW_INDEX_MOVED=0
rm -f "$ROOT/npm/dist/.preserve-sentinel"

if grep -Eq \
    'cargo-zigbuild|cargo zigbuild|cross build|rustup target|SDKROOT|detectBuilder' \
    "$ROOT/packaging/npm/package-npm.js"; then
    echo "ERROR: npm packer still contains cross-compilation logic" >&2
    exit 1
fi
echo "tokenless prebuilt npm package tests passed"
