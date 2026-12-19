#!/usr/bin/env bash
# Behavioral tests for scripts/openclaw/install-openclaw.sh.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
INSTALL_SCRIPT="$PROJECT_ROOT/scripts/openclaw/install-openclaw.sh"
TMPDIR_TEST="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_TEST"' EXIT

FAKE_OPENCLAW="$TMPDIR_TEST/openclaw"
ARGV_LOG="$TMPDIR_TEST/argv.log"
STDERR_LOG="$TMPDIR_TEST/stderr.log"
STDOUT_LOG="$TMPDIR_TEST/stdout.log"
ACCESS_KEY="plugins.entries.ws-ckpt.hooks.allowConversationAccess"
ACCESS_CALLS=(
    "config get $ACCESS_KEY --json"
    "config set --help"
    "config set $ACCESS_KEY true --expect-current-absent"
    "gateway status --json --no-probe"
    "gateway restart"
)
WRITTEN_ALLOW="$TMPDIR_TEST/written-allow.json"
WRITTEN_ACCESS="$TMPDIR_TEST/written-access.json"
ENABLED_PLUGIN="$TMPDIR_TEST/enabled-plugin"
RESTARTED_GATEWAY="$TMPDIR_TEST/restarted-gateway"
RESTART_ATTEMPT="$TMPDIR_TEST/restart-attempt"
STATE_DIR="$TMPDIR_TEST/state"
DEFAULT_CONFIG="$STATE_DIR/openclaw.json"

FIXTURE_PROJECT_ROOT="$TMPDIR_TEST/project-root"
PLUGIN_SRC="$FIXTURE_PROJECT_ROOT/src/ws-ckpt/src/plugins/openclaw"
FAKE_TARGET_DIR="$TMPDIR_TEST/staged-target"
mkdir -p "$PLUGIN_SRC/dist/src"
touch "$PLUGIN_SRC/package.json" \
    "$PLUGIN_SRC/openclaw.plugin.json" \
    "$PLUGIN_SRC/dist/src/index.js"
mkdir -p "$FAKE_TARGET_DIR/share/anolisa/plugins/ws-ckpt/openclaw"

export ANOLISA_DRY_RUN=1
export ANOLISA_TARGET_DIR="$FAKE_TARGET_DIR"

ALL_TOOLS_JSON='["ws-ckpt-checkpoint","ws-ckpt-rollback","ws-ckpt-list","ws-ckpt-delete","ws-ckpt-diff","ws-ckpt-config","ws-ckpt-status"]'
PARTIAL_JSON='["custom-tool","ws-ckpt-list"]'
MERGED_CUSTOM_JSON='["custom-tool","ws-ckpt-checkpoint","ws-ckpt-rollback","ws-ckpt-list","ws-ckpt-delete","ws-ckpt-diff","ws-ckpt-config","ws-ckpt-status"]'
MERGED_PARTIAL_JSON='["custom-tool","ws-ckpt-list","ws-ckpt-checkpoint","ws-ckpt-rollback","ws-ckpt-delete","ws-ckpt-diff","ws-ckpt-config","ws-ckpt-status"]'

cat >"$FAKE_OPENCLAW" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

printf '%s\n' "$*" >>"$ARGV_LOG"

if [ "${EMIT_STDERR_WARNING:-0}" = "1" ] && [ "${1:-}" = "config" ] && [ "${2:-}" = "get" ]; then
    echo 'openclaw: SECURITY WARNING: Node.js 24.22.3 is below the recommended security patch level' >&2
fi

if [ "$*" = "--version" ]; then
    if [ "${VERSION_EXIT:-0}" != "0" ]; then
        exit "$VERSION_EXIT"
    fi
    printf '%s\n' "$VERSION_OUTPUT"
    exit 0
fi

if [ -n "${EXPECT_EXPLICIT_CONFIG_PATH:-}" ] && [ "$1" = "config" ] \
    && [ "${OPENCLAW_CONFIG_PATH:-}" != "$EXPECT_EXPLICIT_CONFIG_PATH" ]; then
    echo "OPENCLAW_CONFIG_PATH was not preserved" >&2
    exit 9
fi

if [ "$1" = "gateway" ]; then
    if [ "${OPENCLAW_STATE_DIR:-}" != "$EXPECT_STATE_DIR" ] ||
        [ "${OPENCLAW_CONFIG_PATH:-}" != "$EXPECT_CONFIG_PATH" ] ||
        [ "${OPENCLAW_HOME+x}" = "x" ]; then
        echo "gateway did not receive the resolved state dir and config" >&2
        exit 9
    fi
fi

if [ "$*" = "plugins install --help" ]; then
    case "${INSTALL_HELP_MODE:-modern}" in
        modern) printf '%s\n' 'Usage: openclaw plugins install [--force] [--accept-capabilities]' ;;
        legacy) printf '%s\n' 'Usage: openclaw plugins install [--force]' ;;
        near-miss) printf '%s\n' 'Usage: openclaw plugins install [--accept-capabilities-only]' ;;
        failure) exit 2 ;;
    esac
    exit 0
fi

if [ "$*" = "config get tools.allow --json" ]; then
    case "${TOOLS_ALLOW_MODE:-unset-current}" in
        value) printf '%s\n' "$TOOLS_ALLOW_JSON" ;;
        unset-current)
            printf '%s\n' '{"ok":false,"error":"Config path is valid but unset: tools.allow"}'
            exit 1
            ;;
        unset-legacy)
            echo 'Config path not found: tools.allow' >&2
            exit 1
            ;;
        error)
            echo 'Config invalid: parse failure' >&2
            exit 1
            ;;
    esac
    exit 0
fi

if [ "$*" = "config get tools.alsoAllow --json" ]; then
    case "${ALLOW_MODE:-value}" in
        value) printf '%s\n' "$ALLOW_JSON" ;;
        unset-current)
            printf '%s\n' '{"ok":false,"error":"Config path is valid but unset: tools.alsoAllow"}'
            exit 1
            ;;
        unset-legacy)
            echo 'Config path not found: tools.alsoAllow' >&2
            exit 1
            ;;
        error)
            echo 'Config invalid: parse failure' >&2
            exit 1
            ;;
    esac
    exit 0
fi

if [ "$*" = "plugins enable ws-ckpt" ]; then
    [ "${ENABLE_EXIT:-0}" = "0" ] || exit "$ENABLE_EXIT"
    touch "$ENABLED_PLUGIN"
    exit 0
fi

if [ "$*" = "config get plugins.entries.ws-ckpt.hooks.allowConversationAccess --json" ]; then
    case "${ACCESS_MODE:-persisted}" in
        persisted)
            if [ -f "$WRITTEN_ACCESS" ]; then
                cat "$WRITTEN_ACCESS"
            else
                echo 'Config path is valid but unset'; exit 1
            fi
            ;;
        absent) echo 'Config path is valid but unset'; exit 1 ;;
        true|false) echo "$ACCESS_MODE" ;;
        error) echo 'simulated permission read failure' >&2; exit 8 ;;
    esac
    exit 0
fi

if [ "$1 $2" = "config set" ] && [ "${3:-}" = "plugins.entries.ws-ckpt.hooks.allowConversationAccess" ]; then
    if [ "${ACCESS_WRITE_EXIT:-0}" != "0" ]; then
        echo 'simulated permission write failure' >&2
        exit "$ACCESS_WRITE_EXIT"
    fi
    printf '%s\n' "$4" >"$WRITTEN_ACCESS"
    if [ ! -e "$EXPECT_CONFIG_PATH" ]; then
        printf '%s\n' '{}' >"$EXPECT_CONFIG_PATH"
    fi
    exit 0
fi

if [ "$*" = "gateway status --json --no-probe" ]; then
    if [ -e "$RESTART_ATTEMPT" ] && [ -n "$AFTER_RESTART_STATUS_MODE" ]; then
        export GATEWAY_STATUS_MODE="$AFTER_RESTART_STATUS_MODE"
    fi
    case "$GATEWAY_STATUS_MODE" in
        failure) exit 8 ;;
        malformed) echo 'not json'; exit 0 ;;
    esac
    node -e '
const mode = process.env.GATEWAY_STATUS_MODE;
const config = process.env.EXPECT_CONFIG_PATH;
const env = {HOME: process.env.HOME, OPENCLAW_STATE_DIR: process.env.EXPECT_STATE_DIR};
if (config !== env.OPENCLAW_STATE_DIR + "/openclaw.json") env.OPENCLAW_CONFIG_PATH = config;
if (mode === "inherited-config") { delete env.OPENCLAW_STATE_DIR; delete env.OPENCLAW_CONFIG_PATH; }
if (mode === "unknown-home") { delete env.HOME; delete env.OPENCLAW_STATE_DIR; delete env.OPENCLAW_CONFIG_PATH; }
if (mode === "mismatch" || mode === "saved-config-mismatch") env.OPENCLAW_CONFIG_PATH = process.env.DEFAULT_CONFIG;
const daemonPath = mode === "mismatch" ? process.env.DEFAULT_CONFIG : config;
const service = {loaded: true, runtime: {status: "running"}, command: {environment: env}};
const port = {status: "busy", listeners: [{pid: 1234}]};
const summary = {cli: {path: config, valid: true}, daemon: {path: daemonPath, valid: true}};
if (mode === "empty-env") service.command.environment = {};
if (mode === "port-only-env") service.command.environment = {OPENCLAW_GATEWAY_PORT: "18789"};
if (mode === "missing-command") delete service.command;
if (mode === "diagnostic-only") service.targetRole = "diagnostic-only";
if (mode === "missing-cli") delete summary.cli.path;
if (mode === "missing-daemon") delete summary.daemon.path;
if (mode === "relative-daemon") summary.daemon.path = "openclaw.json";
if (mode === "invalid-config") summary.cli.valid = false;
if (["uninstalled", "stopped"].includes(mode)) {
    service.loaded = mode === "stopped";
    service.runtime.status = mode === "stopped" ? "stopped" : "unknown";
    delete service.command;
    port.status = "free";
    port.listeners = [];
}
if (["uninstalled-listener", "unknown-activity"].includes(mode)) {
    service.loaded = false;
    service.runtime.status = "unknown";
    if (mode === "unknown-activity") { port.status = "unknown"; port.listeners = []; }
}
console.log(JSON.stringify({service, config: summary, port}));
'
    exit 0
fi

if [ "$*" = "gateway restart" ]; then
    touch "$RESTART_ATTEMPT"
    if [ "${RESTART_EXIT:-0}" != "0" ]; then
        case "$RESTART_FAILURE_KIND" in
            service-not-installed) echo 'Gateway service not loaded.' >&2 ;;
            invalid-config) echo 'Gateway config invalid.' >&2 ;;
            health-timeout) echo 'Gateway health check timed out.' >&2 ;;
        esac
        exit "$RESTART_EXIT"
    fi
    cp "$WRITTEN_ACCESS" "$RESTARTED_GATEWAY"
    exit 0
fi

if [ "$*" = "config set --help" ]; then
    case "${SUPPORTS_EXPECT:-1}" in
        1) printf '%s\n' 'Usage: openclaw config set [--expect-current-absent] [--expect-current-json <json>]' ;;
        0) printf '%s\n' 'Usage: openclaw config set [--json]' ;;
        failure) exit 2 ;;
    esac
    exit 0
fi

if [ "$1 $2" = "config set" ] \
    && { [ "$3" = "tools.allow" ] || [ "$3" = "tools.alsoAllow" ]; }; then
    if [ "${CONFIG_MODE:-simple}" = "root-include" ]; then
        echo 'Config write would flatten $include-owned config at <root>' >&2
        exit 8
    fi
    if [ "${CONFIG_MODE:-simple}" = "write-failure" ]; then
        echo 'simulated config write failure' >&2
        exit 8
    fi
    if [ "$3" = "tools.allow" ]; then
        current_mode="${TOOLS_ALLOW_MODE:-unset-current}"
        current_json="${TOOLS_ALLOW_JSON:-[]}"
    else
        current_mode="${ALLOW_MODE:-value}"
        current_json="$ALLOW_JSON"
    fi
    if [ "$#" -eq 6 ] && [ "$5" = "--expect-current-json" ]; then
        if [ "${SUPPORTS_EXPECT:-1}" != "1" ] \
            || [ "$current_mode" != "value" ] \
            || [ "$6" != "$current_json" ]; then
            echo "conditional config set expectation did not match" >&2
            exit 8
        fi
    elif [ "$#" -eq 5 ] && [ "$5" = "--expect-current-absent" ]; then
        if [ "${SUPPORTS_EXPECT:-1}" != "1" ] \
            || [[ "$current_mode" != unset-* ]]; then
            echo "conditional config set expectation did not match" >&2
            exit 8
        fi
    elif [ "$#" -eq 5 ] && [ "$5" = "--json" ]; then
        if [ "${SUPPORTS_EXPECT:-1}" != "0" ]; then
            echo "legacy config set used with modern help" >&2
            exit 8
        fi
    else
        echo "config set received unsupported arguments" >&2
        exit 8
    fi
    printf '%s\n' "$4" >"$WRITTEN_ALLOW"
fi
exit 0
EOF
chmod +x "$FAKE_OPENCLAW"

setup_config() {
    local mode="$1"
    local config_path="${2:-$DEFAULT_CONFIG}"
    CONFIG_MODE="$mode"
    rm -f "$WRITTEN_ACCESS" "$ENABLED_PLUGIN" "$RESTARTED_GATEWAY" "$RESTART_ATTEMPT"
    rm -rf "$STATE_DIR"
    mkdir -p "$(dirname "$config_path")"
    case "$mode" in
        absent) rm -f "$config_path" ;;
        simple|write-failure) printf '%s\n' '{"tools":{"alsoAllow":[]}}' >"$config_path" ;;
        malformed) printf '%s\n' '{not json' >"$config_path" ;;
        include) printf '%s\n' '{"tools":{"$include":"tools.json"}}' >"$config_path" ;;
        root-include) printf '%s\n' '{"$include":"tools.json"}' >"$config_path" ;;
        *) echo "FAIL: unknown setup mode: $mode" >&2; exit 1 ;;
    esac
}

run_case() {
    local install_help_mode="$1"
    local allow_mode="$2"
    local allow_json="$3"
    local config_path="${CASE_CONFIG_PATH:-}"
    local case_home="${CASE_HOME:-$HOME}"
    local case_openclaw_bin="${CASE_OPENCLAW_BIN:-$FAKE_OPENCLAW}"
    local case_path="${CASE_PATH:-$PATH}"
    local supports_expect="${CASE_SUPPORTS_EXPECT:-1}"
    local tools_allow_mode="${CASE_TOOLS_ALLOW_MODE:-unset-current}"
    local tools_allow_json="${CASE_TOOLS_ALLOW_JSON:-[]}"
    local version_output="${CASE_VERSION_OUTPUT:-}"
    local version_exit="${CASE_VERSION_EXIT:-0}"
    local expected_rc="${CASE_EXPECTED_RC:-0}"
    local actual_rc
    if [ -z "$version_output" ]; then
        if [ "$supports_expect" = "0" ]; then
            version_output="2026.9.0"
        else
            version_output="OpenClaw 2026.9.4 (abcdefg)"
        fi
    fi
    : >"$ARGV_LOG"
    : >"$STDERR_LOG"
    rm -f "$WRITTEN_ALLOW"

    env_args=(
        -u ANOLISA_DRY_RUN
        -u ANOLISA_TARGET_DIR
        -u OPENCLAW_CONFIG_PATH
        ARGV_LOG="$ARGV_LOG"
        WRITTEN_ALLOW="$WRITTEN_ALLOW"
        WRITTEN_ACCESS="$WRITTEN_ACCESS"
        ENABLED_PLUGIN="$ENABLED_PLUGIN"
        RESTARTED_GATEWAY="$RESTARTED_GATEWAY"
        RESTART_ATTEMPT="$RESTART_ATTEMPT"
        AFTER_RESTART_STATUS_MODE="${CASE_AFTER_RESTART_STATUS_MODE:-}"
        RESTART_FAILURE_KIND="${CASE_RESTART_FAILURE_KIND:-health-timeout}"
        EXPECT_STATE_DIR="$STATE_DIR"
        EXPECT_CONFIG_PATH="${config_path:-$DEFAULT_CONFIG}"
        EXPECT_EXPLICIT_CONFIG_PATH="$config_path"
        DEFAULT_CONFIG="$DEFAULT_CONFIG"
        GATEWAY_STATUS_MODE="${CASE_GATEWAY_STATUS_MODE:-match}"
        INSTALL_HELP_MODE="$install_help_mode"
        ALLOW_MODE="$allow_mode"
        ALLOW_JSON="$allow_json"
        TOOLS_ALLOW_MODE="$tools_allow_mode"
        TOOLS_ALLOW_JSON="$tools_allow_json"
        SUPPORTS_EXPECT="$supports_expect"
        VERSION_OUTPUT="$version_output"
        VERSION_EXIT="$version_exit"
        CONFIG_MODE="$CONFIG_MODE"
        ACCESS_MODE="${CASE_ACCESS_MODE:-persisted}"
        ACCESS_WRITE_EXIT="${CASE_ACCESS_WRITE_EXIT:-0}"
        ENABLE_EXIT="${CASE_ENABLE_EXIT:-0}"
        RESTART_EXIT="${CASE_RESTART_EXIT:-0}"
        HOME="$case_home"
        PATH="$case_path"
        OPENCLAW_BIN="$case_openclaw_bin"
        OPENCLAW_STATE_DIR="$STATE_DIR"
        EMIT_STDERR_WARNING="${CASE_EMIT_STDERR_WARNING:-0}"
        ANOLISA_PROJECT_ROOT="$FIXTURE_PROJECT_ROOT"
    )
    if [ -n "$config_path" ]; then
        env_args+=(OPENCLAW_CONFIG_PATH="$config_path" EXPECT_CONFIG_PATH="$config_path")
    fi
    if env "${env_args[@]}" "$INSTALL_SCRIPT" >"$STDOUT_LOG" 2>"$STDERR_LOG"; then
        actual_rc=0
    else
        actual_rc=$?
    fi
    if [ "$actual_rc" != "$expected_rc" ]; then
        echo "FAIL: expected install exit $expected_rc, got $actual_rc" >&2
        cat "$STDERR_LOG" >&2
        exit 1
    fi
}

assert_calls() {
    local desc="$1"; shift
    local expected=("$@")
    mapfile -t calls <"$ARGV_LOG"

    if [ "${#calls[@]}" -ne "${#expected[@]}" ]; then
        echo "FAIL ($desc): expected ${#expected[@]} openclaw invocations, got ${#calls[@]}:" >&2
        printf '  %s\n' "${calls[@]}" >&2
        exit 1
    fi
    local i
    for i in "${!expected[@]}"; do
        if [ "${calls[$i]}" != "${expected[$i]}" ]; then
            echo "FAIL ($desc): call #$((i + 1)) mismatch" >&2
            echo "  expected: ${expected[$i]}" >&2
            echo "  actual:   ${calls[$i]}" >&2
            exit 1
        fi
    done
}

assert_written() {
    local desc="$1"
    local expected="$2"
    local actual
    actual="$(<"$WRITTEN_ALLOW")"
    if [ "$actual" != "$expected" ]; then
        echo "FAIL ($desc): persisted allowlist mismatch" >&2
        echo "  expected: $expected" >&2
        echo "  actual:   $actual" >&2
        exit 1
    fi
}

setup_config simple
CASE_VERSION_OUTPUT=2026.2.12 CASE_EXPECTED_RC=1 \
    run_case modern value "$PARTIAL_JSON"
assert_calls "unsupported version stops before mutation" "--version"
grep -Fq "older than the minimum supported version" "$STDERR_LOG"

setup_config simple
CASE_VERSION_OUTPUT=not-a-version CASE_EXPECTED_RC=1 \
    run_case modern value "$PARTIAL_JSON"
assert_calls "unparseable version stops before mutation" "--version"
grep -Fq "could not parse an unambiguous version" "$STDERR_LOG"

setup_config simple
CASE_VERSION_OUTPUT=2026.9.4 CASE_VERSION_EXIT=7 CASE_EXPECTED_RC=1 \
    run_case modern value "$PARTIAL_JSON"
assert_calls "failed version probe stops before mutation" "--version"
grep -Fq "version probe exited with status 7" "$STDERR_LOG"

for mode in modern legacy near-miss failure; do
    setup_config absent
    run_case "$mode" unset-current '[]'
    install_expected="plugins install $PLUGIN_SRC --force"
    if [ "$mode" = "modern" ]; then
        install_expected="$install_expected --accept-capabilities"
    fi
    assert_calls "absent/$mode" \
        "--version" \
        "plugins install --help" \
        "config get tools.allow --json" \
        "config get tools.alsoAllow --json" \
        "config set --help" \
        "config set tools.alsoAllow $ALL_TOOLS_JSON --expect-current-absent" \
        "$install_expected" \
        "plugins enable ws-ckpt" \
        "${ACCESS_CALLS[@]}"
    assert_written "absent/$mode" "$ALL_TOOLS_JSON"
done

setup_config absent
CASE_TOOLS_ALLOW_MODE=unset-legacy run_case modern unset-legacy '[]'
assert_calls "legacy unset response" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "config set --help" \
    "config set tools.alsoAllow $ALL_TOOLS_JSON --expect-current-absent" \
    "plugins install $PLUGIN_SRC --force --accept-capabilities" \
    "plugins enable ws-ckpt" \
    "${ACCESS_CALLS[@]}"
assert_written "legacy unset response" "$ALL_TOOLS_JSON"

setup_config simple
run_case modern value "$PARTIAL_JSON"
assert_calls "merge tools.alsoAllow" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "config set --help" \
    "config set tools.alsoAllow $MERGED_PARTIAL_JSON --expect-current-json $PARTIAL_JSON" \
    "plugins install $PLUGIN_SRC --force --accept-capabilities" \
    "plugins enable ws-ckpt" \
    "${ACCESS_CALLS[@]}"
assert_written "merge tools.alsoAllow" "$MERGED_PARTIAL_JSON"

setup_config simple
CASE_TOOLS_ALLOW_MODE=value CASE_TOOLS_ALLOW_JSON="$PARTIAL_JSON" \
    run_case modern unset-current '[]'
assert_calls "merge existing tools.allow" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "config set --help" \
    "config set tools.allow $MERGED_PARTIAL_JSON --expect-current-json $PARTIAL_JSON" \
    "plugins install $PLUGIN_SRC --force --accept-capabilities" \
    "plugins enable ws-ckpt" \
    "${ACCESS_CALLS[@]}"
assert_written "merge existing tools.allow" "$MERGED_PARTIAL_JSON"

setup_config simple
CASE_TOOLS_ALLOW_MODE=value CASE_TOOLS_ALLOW_JSON='[]' \
    run_case modern value "$PARTIAL_JSON"
assert_calls "prefer non-empty tools.alsoAllow" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "config set --help" \
    "config set tools.alsoAllow $MERGED_PARTIAL_JSON --expect-current-json $PARTIAL_JSON" \
    "plugins install $PLUGIN_SRC --force --accept-capabilities" \
    "plugins enable ws-ckpt" \
    "${ACCESS_CALLS[@]}"
assert_written "prefer non-empty tools.alsoAllow" "$MERGED_PARTIAL_JSON"

setup_config simple
CASE_TOOLS_ALLOW_MODE=value CASE_TOOLS_ALLOW_JSON='[]' \
    run_case modern unset-current '[]'
assert_calls "preserve unrestricted empty tools.allow" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "config set --help" \
    "config set tools.alsoAllow $ALL_TOOLS_JSON --expect-current-absent" \
    "plugins install $PLUGIN_SRC --force --accept-capabilities" \
    "plugins enable ws-ckpt" \
    "${ACCESS_CALLS[@]}"
assert_written "preserve unrestricted empty tools.allow" "$ALL_TOOLS_JSON"

setup_config simple
CASE_SUPPORTS_EXPECT=0 run_case modern value "$PARTIAL_JSON"
assert_calls "legacy config set" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "config set --help" \
    "config set tools.alsoAllow $MERGED_PARTIAL_JSON --json" \
    "plugins install $PLUGIN_SRC --force --accept-capabilities" \
    "plugins enable ws-ckpt" \
    "config get $ACCESS_KEY --json" \
    "config set --help" \
    "config set $ACCESS_KEY true --json" \
    "gateway status --json --no-probe" \
    "gateway restart"
assert_written "legacy config set" "$MERGED_PARTIAL_JSON"

setup_config simple
CASE_SUPPORTS_EXPECT=0 CASE_VERSION_OUTPUT=2026.9.1 CASE_EXPECTED_RC=1 \
    run_case modern value "$PARTIAL_JSON"
assert_calls "conditional version rejects legacy-only help" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "config set --help"
grep -Fq "lacks the conditional config flags" "$STDERR_LOG"

setup_config include
CASE_SUPPORTS_EXPECT=0 CASE_EXPECTED_RC=1 \
    run_case modern value '["custom-tool"]'
assert_calls "legacy include protection" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json"
if [ -e "$WRITTEN_ALLOW" ]; then
    echo "FAIL (legacy include protection): config was mutated" >&2
    exit 1
fi
grep -Fq "cannot safely write plugin or config records" "$STDERR_LOG"

setup_config include
CASE_SUPPORTS_EXPECT=0 CASE_EXPECTED_RC=1 \
    run_case modern value "$ALL_TOOLS_JSON"
assert_calls "complete allowlist does not bypass legacy include protection" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json"
if [ -e "$WRITTEN_ALLOW" ]; then
    echo "FAIL (complete legacy include allowlist): config was mutated" >&2
    exit 1
fi
grep -Fq "cannot safely write plugin or config records" "$STDERR_LOG"

setup_config simple
CASE_SUPPORTS_EXPECT=failure CASE_EXPECTED_RC=1 \
    run_case modern value "$PARTIAL_JSON"
assert_calls "config help failure" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "config set --help"
if [ -e "$WRITTEN_ALLOW" ]; then
    echo "FAIL (config help failure): config was mutated" >&2
    exit 1
fi
grep -Fq "could not determine OpenClaw config write capabilities" "$STDERR_LOG"

setup_config simple
run_case modern value "$ALL_TOOLS_JSON"
assert_calls "already complete" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "plugins install $PLUGIN_SRC --force --accept-capabilities" \
    "plugins enable ws-ckpt" \
    "${ACCESS_CALLS[@]}"

setup_config malformed
CASE_TOOLS_ALLOW_MODE=error CASE_EXPECTED_RC=1 \
    run_case modern value '[]'
assert_calls "invalid tools.allow read" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json"
grep -Fq "could not read effective tools allowlists" "$STDERR_LOG"

setup_config malformed
CASE_EXPECTED_RC=1 run_case modern error '[]'
assert_calls "invalid tools.alsoAllow read" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json"
grep -Fq "could not read effective tools allowlists" "$STDERR_LOG"

setup_config include
run_case modern value '["custom-tool"]'
assert_calls "nested include-owned config" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "config set --help" \
    "config set tools.alsoAllow $MERGED_CUSTOM_JSON --expect-current-json [\"custom-tool\"]" \
    "plugins install $PLUGIN_SRC --force --accept-capabilities" \
    "plugins enable ws-ckpt" \
    "${ACCESS_CALLS[@]}"
assert_written "nested include-owned config" "$MERGED_CUSTOM_JSON"

setup_config root-include
CASE_EXPECTED_RC=1 run_case modern value '["custom-tool"]'
assert_calls "root include refusal" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "config set --help" \
    "config set tools.alsoAllow $MERGED_CUSTOM_JSON --expect-current-json [\"custom-tool\"]"
if [ -e "$WRITTEN_ALLOW" ]; then
    echo "FAIL (root include refusal): config was mutated" >&2
    exit 1
fi
grep -Fq "refusing a partial ws-ckpt installation" "$STDERR_LOG"

setup_config write-failure
CASE_EXPECTED_RC=1 run_case modern value '["custom-tool"]'
assert_calls "config write failure" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "config set --help" \
    "config set tools.alsoAllow $MERGED_CUSTOM_JSON --expect-current-json [\"custom-tool\"]"
if [ -e "$WRITTEN_ALLOW" ]; then
    echo "FAIL (config write failure): config was mutated" >&2
    exit 1
fi
grep -Fq "refusing a partial ws-ckpt installation" "$STDERR_LOG"

CUSTOM_CONFIG="$TMPDIR_TEST/custom/openclaw.json"
setup_config simple "$CUSTOM_CONFIG"
CASE_CONFIG_PATH="$CUSTOM_CONFIG" run_case modern value "$PARTIAL_JSON"
assert_calls "custom config path" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json" \
    "config set --help" \
    "config set tools.alsoAllow $MERGED_PARTIAL_JSON --expect-current-json $PARTIAL_JSON" \
    "plugins install $PLUGIN_SRC --force --accept-capabilities" \
    "plugins enable ws-ckpt" \
    "${ACCESS_CALLS[@]}"
assert_written "custom config path" "$MERGED_PARTIAL_JSON"

setup_config include "$CUSTOM_CONFIG"
CASE_CONFIG_PATH="$CUSTOM_CONFIG" CASE_SUPPORTS_EXPECT=0 CASE_EXPECTED_RC=1 \
    run_case modern value '["custom-tool"]'
assert_calls "legacy custom include protection" \
    "--version" \
    "plugins install --help" \
    "config get tools.allow --json" \
    "config get tools.alsoAllow --json"
if [ -e "$WRITTEN_ALLOW" ]; then
    echo "FAIL (legacy custom include protection): config was mutated" >&2
    exit 1
fi
grep -Fq "$CUSTOM_CONFIG uses \$include" "$STDERR_LOG"

# Keep the tool allowlist complete to isolate hook permission and restart behavior.
assert_hook_calls() {
    local desc="$1"; shift
    assert_calls "$desc" \
        "--version" \
        "plugins install --help" \
        "config get tools.allow --json" \
        "config get tools.alsoAllow --json" \
        "plugins install $PLUGIN_SRC --force --accept-capabilities" \
        "plugins enable ws-ckpt" "$@"
}

for version in 2026.2.13 2026.4.10 2026.4.23 2026.4.24-beta.1; do
    setup_config simple
    CASE_VERSION_OUTPUT="$version" CASE_EXPECTED_RC=1 run_case modern value "$ALL_TOOLS_JSON"
    assert_calls "old version rejects installation before mutation" "--version"
    grep -Fq "turn-end auto-checkpoints are unavailable on OpenClaw $version" "$STDERR_LOG"
    grep -Fq "Upgrade to 2026.4.24 or later, then reinstall" "$STDERR_LOG"
    if [ -e "$ENABLED_PLUGIN" ] || [ -e "$WRITTEN_ACCESS" ] || [ -e "$WRITTEN_ALLOW" ]; then
        echo "FAIL: old version mutated the integration" >&2
        exit 1
    fi
done

setup_config simple
CASE_VERSION_OUTPUT=2026.4.24 CASE_SUPPORTS_EXPECT=0 \
    run_case modern value "$ALL_TOOLS_JSON"
assert_hook_calls "schema release grants permission in JSON mode" \
    "config get $ACCESS_KEY --json" "config set --help" \
    "config set $ACCESS_KEY true --json" "gateway status --json --no-probe" "gateway restart"

for permission in true false; do
    setup_config simple
    CASE_VERSION_OUTPUT=2026.12.4 CASE_ACCESS_MODE="$permission" \
        run_case modern value "$ALL_TOOLS_JSON"
    assert_hook_calls "existing permission $permission is updated conditionally" \
        "config get $ACCESS_KEY --json" "config set --help" \
        "config set $ACCESS_KEY true --expect-current-json $permission" \
        "gateway status --json --no-probe" "gateway restart"
    grep -Fq "interrupts active Agent turns" "$STDOUT_LOG"
    grep -Fq "install or update while idle" "$STDOUT_LOG"
done

setup_config simple
CASE_ENABLE_EXIT=8 CASE_EXPECTED_RC=1 run_case modern value "$ALL_TOOLS_JSON"
assert_hook_calls "enable failure stops before granting permission"
grep -Fq "ERROR: could not enable ws-ckpt" "$STDERR_LOG"

setup_config simple
CASE_ACCESS_MODE=error CASE_EXPECTED_RC=1 run_case modern value "$ALL_TOOLS_JSON"
assert_hook_calls "permission read failure stops before write and restart" \
    "config get $ACCESS_KEY --json"
grep -Fq "ERROR: could not read $ACCESS_KEY" "$STDERR_LOG"

setup_config simple
CASE_SUPPORTS_EXPECT=failure CASE_EXPECTED_RC=1 run_case modern value "$ALL_TOOLS_JSON"
assert_hook_calls "permission write capability failure" \
    "config get $ACCESS_KEY --json" "config set --help"
grep -Fq "could not grant ws-ckpt conversation access" "$STDERR_LOG"

setup_config simple
CASE_ACCESS_WRITE_EXIT=8 CASE_EXPECTED_RC=1 run_case modern value "$ALL_TOOLS_JSON"
assert_hook_calls "permission write failure stops before restart" \
    "config get $ACCESS_KEY --json" "config set --help" \
    "config set $ACCESS_KEY true --expect-current-absent"
grep -Fq "ERROR: could not set $ACCESS_KEY=true" "$STDERR_LOG"
grep -Fq "simulated permission write failure" "$STDERR_LOG"
if grep -Fq "installed and enabled successfully" "$STDOUT_LOG"; then
    echo "FAIL: permission write failure reported installation success" >&2
    exit 1
fi

for status_mode in empty-env port-only-env missing-command unknown-home inherited-config diagnostic-only; do
    setup_config simple
    CASE_GATEWAY_STATUS_MODE="$status_mode" run_case modern value "$ALL_TOOLS_JSON"
    assert_hook_calls "matching status paths allow sparse unit environment ($status_mode)" "${ACCESS_CALLS[@]}"
    [ "$(cat "$RESTARTED_GATEWAY")" = "true" ]
done

for status_mode in uninstalled stopped; do
    setup_config simple
    CASE_GATEWAY_STATUS_MODE="$status_mode" run_case modern value "$ALL_TOOLS_JSON"
    assert_hook_calls "inactive gateway ($status_mode) does not require restart" \
        "config get $ACCESS_KEY --json" "config set --help" \
        "config set $ACCESS_KEY true --expect-current-absent" "gateway status --json --no-probe"
    [ -e "$ENABLED_PLUGIN" ] && [ "$(cat "$WRITTEN_ACCESS")" = "true" ]
    [ ! -e "$RESTART_ATTEMPT" ]
    grep -Fq "takes effect at the next start" "$STDOUT_LOG"
    grep -Fq "offline --local auto-checkpoints are ready" "$STDOUT_LOG"
    grep -Fq "installed and enabled successfully" "$STDOUT_LOG"
    CASE_GATEWAY_STATUS_MODE="$status_mode" run_case modern value "$ALL_TOOLS_JSON"
    assert_hook_calls "reinstall without a running gateway ($status_mode) converges" \
        "config get $ACCESS_KEY --json" "config set --help" \
        "config set $ACCESS_KEY true --expect-current-json true" "gateway status --json --no-probe"
done

for status_mode in mismatch saved-config-mismatch failure malformed missing-cli missing-daemon relative-daemon invalid-config uninstalled-listener unknown-activity; do
    setup_config simple
    setup_config simple "$CUSTOM_CONFIG"
    mkdir -p "$STATE_DIR"
    printf '%s\n' '{}' >"$DEFAULT_CONFIG"
    CASE_CONFIG_PATH="$CUSTOM_CONFIG" CASE_GATEWAY_STATUS_MODE="$status_mode" CASE_EXPECTED_RC=1 \
        run_case modern value "$ALL_TOOLS_JSON"
    assert_hook_calls "unverified service ($status_mode) does not restart" \
        "config get $ACCESS_KEY --json" "config set --help" \
        "config set $ACCESS_KEY true --expect-current-absent" "gateway status --json --no-probe"
    grep -Fq "Automatic restart was skipped" "$STDERR_LOG"
    grep -Fq "restart the gateway instance that uses this config" "$STDERR_LOG"
    if [ -e "$RESTARTED_GATEWAY" ] || grep -Fq "installed and enabled successfully" "$STDOUT_LOG"; then
        echo "FAIL: unverified gateway was restarted or reported ready" >&2
        exit 1
    fi
    case "$status_mode" in
        mismatch) grep -Fq "config.daemon.path resolves to $DEFAULT_CONFIG, expected $CUSTOM_CONFIG" "$STDERR_LOG" ;;
        saved-config-mismatch) grep -Fq "service.command.environment.OPENCLAW_CONFIG_PATH resolves to $DEFAULT_CONFIG" "$STDERR_LOG" ;;
        missing-cli) grep -Fq "config.cli.path is missing" "$STDERR_LOG" ;;
        missing-daemon) grep -Fq "config.daemon.path is missing" "$STDERR_LOG" ;;
        relative-daemon) grep -Fq "config.daemon.path=openclaw.json is not absolute" "$STDERR_LOG" ;;
        invalid-config) grep -Fq "config.cli.valid=false for $CUSTOM_CONFIG" "$STDERR_LOG" ;;
        uninstalled-listener) grep -Fq "port.status=busy" "$STDERR_LOG" ;;
        unknown-activity) grep -Fq "port.status=unknown" "$STDERR_LOG" ;;
    esac
done

setup_config simple
CASE_RESTART_EXIT=1 CASE_RESTART_FAILURE_KIND=service-not-installed CASE_AFTER_RESTART_STATUS_MODE=uninstalled \
    run_case modern value "$ALL_TOOLS_JSON"
assert_hook_calls "service removed during restart leaves offline installation ready" \
    "${ACCESS_CALLS[@]}" "gateway status --json --no-probe"
[ -e "$ENABLED_PLUGIN" ] && [ "$(cat "$WRITTEN_ACCESS")" = "true" ]
[ -e "$RESTART_ATTEMPT" ] && [ ! -e "$RESTARTED_GATEWAY" ]
grep -Fq "Gateway service not loaded" "$STDERR_LOG"
grep -Fq "offline --local auto-checkpoints are ready" "$STDOUT_LOG"

setup_config simple
CASE_RESTART_EXIT=1 CASE_RESTART_FAILURE_KIND=invalid-config CASE_AFTER_RESTART_STATUS_MODE=invalid-config \
    CASE_EXPECTED_RC=1 run_case modern value "$ALL_TOOLS_JSON"
assert_hook_calls "invalid config after failed restart remains fatal" \
    "${ACCESS_CALLS[@]}" "gateway status --json --no-probe"
grep -Fq "Gateway config invalid" "$STDERR_LOG"
grep -Fq "config.cli.valid=false" "$STDERR_LOG"

setup_config simple
CASE_RESTART_EXIT=8 CASE_EXPECTED_RC=1 run_case modern value "$ALL_TOOLS_JSON"
assert_hook_calls "restart health failure reports saved permission" \
    "${ACCESS_CALLS[@]}" "gateway status --json --no-probe"
grep -Fq "conversation access was saved, but gateway restart failed" "$STDERR_LOG"
if grep -Fq "installed and enabled successfully" "$STDOUT_LOG"; then
    echo "FAIL: gateway restart failure reported installation success" >&2
    exit 1
fi
[ -e "$ENABLED_PLUGIN" ] && [ "$(cat "$WRITTEN_ACCESS")" = "true" ]
[ ! -e "$RESTARTED_GATEWAY" ]
grep -Fq "rerun plugin installation when idle with the same state dir and config" "$STDERR_LOG"

# Retry against the saved permission and enable state, without resetting fixtures.
run_case modern value "$ALL_TOOLS_JSON"
assert_hook_calls "retry after failed restart reuses saved permission and restarts" \
    "config get $ACCESS_KEY --json" "config set --help" \
    "config set $ACCESS_KEY true --expect-current-json true" \
    "gateway status --json --no-probe" "gateway restart"
[ -e "$ENABLED_PLUGIN" ] && [ "$(cat "$WRITTEN_ACCESS")" = "true" ]
[ "$(cat "$RESTARTED_GATEWAY")" = "true" ]
grep -Fq "installed and enabled successfully" "$STDOUT_LOG"

DISCOVERY_TARGET="$TMPDIR_TEST/discovery-target"
DISCOVERY_PROJECT="$TMPDIR_TEST/discovery-project"
PARTIAL_OPENCLAW="$DISCOVERY_TARGET/share/anolisa/plugins/ws-ckpt/openclaw"
COMPLETE_OPENCLAW="$DISCOVERY_PROJECT/src/ws-ckpt/src/plugins/openclaw"
mkdir -p "$PARTIAL_OPENCLAW" "$COMPLETE_OPENCLAW/dist/src"
touch "$PARTIAL_OPENCLAW/package.json" "$PARTIAL_OPENCLAW/openclaw.plugin.json"
touch "$COMPLETE_OPENCLAW/package.json" \
    "$COMPLETE_OPENCLAW/openclaw.plugin.json" \
    "$COMPLETE_OPENCLAW/dist/src/index.js"
resolved_plugin="$(
    ANOLISA_TARGET_DIR="$DISCOVERY_TARGET" \
        ANOLISA_PROJECT_ROOT="$DISCOVERY_PROJECT" \
        bash -c 'source "$1"; find_plugin_src openclaw' \
        _ "$PROJECT_ROOT/scripts/openclaw/lib-discover.sh"
)"
if [ "$resolved_plugin" != "$COMPLETE_OPENCLAW" ]; then
    echo "FAIL (OpenClaw plugin discovery): expected $COMPLETE_OPENCLAW, got $resolved_plugin" >&2
    exit 1
fi

PARTIAL_HERMES="$DISCOVERY_TARGET/share/anolisa/plugins/ws-ckpt/hermes"
COMPLETE_HERMES="$DISCOVERY_PROJECT/src/ws-ckpt/src/plugins/hermes"
mkdir -p "$PARTIAL_HERMES" "$COMPLETE_HERMES"
touch "$PARTIAL_HERMES/plugin.yaml"
touch "$COMPLETE_HERMES/plugin.yaml" "$COMPLETE_HERMES/__init__.py"
resolved_plugin="$(
    ANOLISA_TARGET_DIR="$DISCOVERY_TARGET" \
        ANOLISA_PROJECT_ROOT="$DISCOVERY_PROJECT" \
        bash -c 'source "$1"; find_plugin_src hermes' \
        _ "$PROJECT_ROOT/scripts/hermes/lib-discover.sh"
)"
if [ "$resolved_plugin" != "$COMPLETE_HERMES" ]; then
    echo "FAIL (Hermes plugin discovery): expected $COMPLETE_HERMES, got $resolved_plugin" >&2
    exit 1
fi

PARTIAL_SKILL="$DISCOVERY_TARGET/share/anolisa/skills/ws-ckpt"
COMPLETE_SKILL="$DISCOVERY_PROJECT/src/ws-ckpt/src/skills/ws-ckpt"
mkdir -p "$PARTIAL_SKILL" "$COMPLETE_SKILL"
touch "$COMPLETE_SKILL/SKILL.md"
resolved_skill="$(
    ANOLISA_TARGET_DIR="$DISCOVERY_TARGET" \
        ANOLISA_PROJECT_ROOT="$DISCOVERY_PROJECT" \
        bash -c 'source "$1"; find_skill_src' \
        _ "$PROJECT_ROOT/scripts/openclaw/lib-discover.sh"
)"
if [ "$resolved_skill" != "$COMPLETE_SKILL" ]; then
    echo "FAIL (skill discovery): expected $COMPLETE_SKILL, got $resolved_skill" >&2
    exit 1
fi

# Regression for #14621: CLI warnings written to stderr must not corrupt
# JSON payloads on config get (including re-install over an existing allowlist
# and allowConversationAccess), while genuinely invalid payloads still fail loudly
# with diagnostic output.
setup_config simple
CASE_EMIT_STDERR_WARNING=1 CASE_ACCESS_MODE=true \
    run_case modern value "$ALL_TOOLS_JSON"
assert_hook_calls "re-install tolerates stderr security warning on config get" \
    "config get $ACCESS_KEY --json" "config set --help" \
    "config set $ACCESS_KEY true --expect-current-json true" \
    "gateway status --json --no-probe" "gateway restart"
grep -Fq "installed and enabled successfully" "$STDOUT_LOG"

# Malformed non-JSON prefix on stdout must still be rejected loudly.
setup_config simple
CASE_EXPECTED_RC=1 run_case modern value $'garbage\n'"$ALL_TOOLS_JSON"
grep -Fq "invalid tools allowlist value" "$STDERR_LOG"
grep -Fq "garbage" "$STDERR_LOG"

# Truly malformed allowlist JSON must still fail and print offending payload.
setup_config simple
CASE_EXPECTED_RC=1 run_case modern value '{not-json'
grep -Fq "invalid tools allowlist value" "$STDERR_LOG"
grep -Fq "{not-json" "$STDERR_LOG"
PATH_HOME="$TMPDIR_TEST/path-home"
PATH_PRIORITY_DIR="$TMPDIR_TEST/path-priority-bin"
CHILD_PATH_LOG="$TMPDIR_TEST/install-child-path.log"
NODE_SHIM_DIR="$TMPDIR_TEST/node-bin"
mkdir -p "$NODE_SHIM_DIR"
ln -sf "$(command -v node)" "$NODE_SHIM_DIR/node"
MIN_PATH="$NODE_SHIM_DIR:/usr/bin:/bin"
for path_label in local-bin state-bin; do
    setup_config simple
    rm -rf "$PATH_HOME" "$STATE_DIR/bin"
    mkdir -p "$PATH_HOME/.local/bin" "$STATE_DIR/bin"
    if [ "$path_label" = "local-bin" ]; then
        cp "$FAKE_OPENCLAW" "$PATH_HOME/.local/bin/openclaw"
        chmod +x "$PATH_HOME/.local/bin/openclaw"
    else
        cp "$FAKE_OPENCLAW" "$STATE_DIR/bin/openclaw"
        chmod +x "$STATE_DIR/bin/openclaw"
    fi
    CASE_HOME="$PATH_HOME" CASE_PATH="$MIN_PATH" CASE_OPENCLAW_BIN="openclaw" \
        run_case modern value "$PARTIAL_JSON"
    assert_calls "find openclaw in $path_label fallback PATH" \
        "--version" \
        "plugins install --help" \
        "config get tools.allow --json" \
        "config get tools.alsoAllow --json" \
        "config set --help" \
        "config set tools.alsoAllow $MERGED_PARTIAL_JSON --expect-current-json $PARTIAL_JSON" \
        "plugins install $PLUGIN_SRC --force --accept-capabilities" \
        "plugins enable ws-ckpt" \
        "${ACCESS_CALLS[@]}"
done

# Inherited PATH takes precedence over ~/.local/bin and child PATH is not mutated.
setup_config simple
rm -rf "$PATH_HOME" "$PATH_PRIORITY_DIR" "$CHILD_PATH_LOG"
mkdir -p "$PATH_HOME/.local/bin" "$PATH_PRIORITY_DIR"
printf '#!/usr/bin/env bash\necho "unexpected fallback CLI" >&2\nexit 99\n' >"$PATH_HOME/.local/bin/openclaw"
chmod +x "$PATH_HOME/.local/bin/openclaw"
cat >"$PATH_PRIORITY_DIR/openclaw" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$PATH" >"$CHILD_PATH_LOG"
exec "$FAKE_OPENCLAW" "\$@"
EOF
chmod +x "$PATH_PRIORITY_DIR/openclaw"
CASE_HOME="$PATH_HOME" CASE_PATH="$PATH_PRIORITY_DIR:$MIN_PATH" CASE_OPENCLAW_BIN="openclaw" \
    run_case modern value "$PARTIAL_JSON"
[ "$(<"$CHILD_PATH_LOG")" = "$PATH_PRIORITY_DIR:$MIN_PATH" ]

# Explicit slash-qualified OPENCLAW_BIN must not fall back to ~/.local/bin, and DRY_RUN=1 skips lookup.
setup_config simple
cp "$FAKE_OPENCLAW" "$PATH_HOME/.local/bin/openclaw"
chmod +x "$PATH_HOME/.local/bin/openclaw"
CASE_HOME="$PATH_HOME" CASE_PATH="$MIN_PATH" CASE_OPENCLAW_BIN="$TMPDIR_TEST/no-such-openclaw" \
    CASE_EXPECTED_RC=1 run_case modern value "$PARTIAL_JSON"
[ ! -s "$ARGV_LOG" ]
grep -Fq "ERROR: openclaw is not installed" "$STDOUT_LOG"

: >"$ARGV_LOG"
env ANOLISA_DRY_RUN=1 HOME="$PATH_HOME" PATH="$MIN_PATH" OPENCLAW_BIN="openclaw" \
    OPENCLAW_STATE_DIR="$STATE_DIR" ANOLISA_PROJECT_ROOT="$FIXTURE_PROJECT_ROOT" \
    ARGV_LOG="$ARGV_LOG" "$INSTALL_SCRIPT" >"$STDOUT_LOG" 2>"$STDERR_LOG"
[ ! -s "$ARGV_LOG" ]
grep -Fq "DRY-RUN:" "$STDOUT_LOG"

rm -rf "$PATH_HOME" "$PATH_PRIORITY_DIR" "$CHILD_PATH_LOG" "$NODE_SHIM_DIR" "$STATE_DIR/bin"

echo "OpenClaw install script tests passed"
