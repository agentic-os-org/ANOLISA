#!/usr/bin/env bash
# Bare CLI names use PATH, including defaults shadowed by shell functions.
# Explicit paths survive spaces. Missing and CWD-only names stay missing.
# Use local stubs and dry runs only, without host CLIs, Python or network.
# Only Hermes previews removal here. QwenPaw first verifies an installed
# bundle with Python, which belongs in the adapter installation suite.
set -euo pipefail
root="$(CDPATH='' cd "$(dirname "${BASH_SOURCE[0]}")/../adapters/tokenless" && pwd -P)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
export HOME="$tmp" ANOLISA_ADAPTER_DIR="$tmp" ANOLISA_DRY_RUN=1
export HERMES_HOME="$tmp/.hermes" QWENPAW_WORKING_DIR="$tmp/.qwenpaw"
unset QWENPAW_PYTHON QWENPAW_HOME
mkdir hermes qwenpaw "bin dir"
touch hermes/{plugin.yaml,__init__.py} qwenpaw/{plugin.json,plugin.py,requirements.txt}
export PATH="$tmp/bin dir:$PATH"
cli="$tmp/bin dir/test-agent-cli"
printf '#!/usr/bin/env bash\nexit 1\n' > "$cli"
chmod +x "$cli"
cp "$cli" test-shadow
printf 'plain text\n' > "bin dir/test-disabled"
chmod -x "bin dir/test-disabled"

for agent in hermes qwenpaw; do
    scripts="$root/$agent/scripts"
    var=HERMES_BIN
    if [[ $agent == qwenpaw ]]; then var=QWENPAW_BIN; fi
    cp "$cli" "bin dir/$agent"
    (
        hermes() { return 1; }
        qwenpaw() { return 1; }
        export -f hermes qwenpaw
        unset "$var"
        output="$(bash "$scripts/detect.sh" || true)"
        grep -Fq "present ($tmp/bin dir/$agent)" <<< "$output"
    )
    for name in test-agent-cli "$cli" test-shadow test-absent test-disabled; do
        expected=missing
        if [[ $name == test-agent-cli || $name == "$cli" ]]; then
            expected="present ($cli)"
        fi
        output="$(env "$var=$name" bash "$scripts/detect.sh" || true)"
        grep -F "$agent CLI" <<< "$output" | grep -Fq "$expected" || {
            echo "Expected $agent $name: $expected" >&2
            echo "$output" >&2
            exit 1
        }
        preview="$(env "$var=$name" bash "$scripts/install.sh")"
        if [[ $expected != missing ]]; then
            if [[ $agent == qwenpaw ]]; then
                grep -Fq "DRY-RUN: prepare $tmp/qwenpaw in an isolated QwenPaw profile" <<< "$preview"
                grep -Fq "no Python shebang in $cli" <<< "$output"
            else
                grep -Fq "$cli plugins enable tokenless" <<< "$preview"
            fi
        elif [[ $agent == qwenpaw ]]; then
            grep -Fq "qwenpaw CLI not found" <<< "$preview"
        else
            grep -Fq "hermes CLI not found; plugin would need manual enable" <<< "$preview"
        fi
        if [[ $agent == hermes ]]; then
            preview="$(env "$var=$name" bash "$scripts/uninstall.sh")"
            if [[ $expected == missing ]]; then
                grep -Fq "hermes CLI not found; skip CLI disable" <<< "$preview"
            else
                grep -Fq "$cli plugins disable tokenless" <<< "$preview"
            fi
        fi
    done
done
echo "Python CLI override tests passed"
