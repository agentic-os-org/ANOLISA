#!/bin/bash

OPENCLAW_MIN_VERSION="2026.2.13"
OPENCLAW_CONDITIONAL_CONFIG_VERSION="2026.9.1"
# OpenClaw's plugin hook policy schema was added in openclaw/openclaw#71221.
OPENCLAW_CONVERSATION_ACCESS_VERSION="2026.4.24"

verify_openclaw_gateway_config() {
    local openclaw_bin="$1"
    local state_dir="$2"
    local config_path="$3"
    local status decision

    OPENCLAW_GATEWAY_CONFIG_ERROR=""
    OPENCLAW_GATEWAY_RESTART_NEEDED=1
    if ! status="$(env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$state_dir" \
        OPENCLAW_CONFIG_PATH="$config_path" \
        "$openclaw_bin" gateway status --json --no-probe 2>/dev/null)"; then
        OPENCLAW_GATEWAY_CONFIG_ERROR="gateway status --json --no-probe failed for config $config_path"
        return 1
    fi

    # Status config paths identify the instance even when the unit omits HOME
    # and config selectors. A saved explicit config selector can expose drift.
    if decision="$(node -e '
const fs = require("fs");
const path = require("path");
try {
    const status = JSON.parse(fs.readFileSync(0, "utf8"));
    const service = status.service;
    function canonical(value, field, home) {
        if (typeof value !== "string" || !value) throw new Error(`${field} is missing`);
        if (value === "~" || value.startsWith("~/")) {
            if (!home) throw new Error(`${field}=${value} requires a known HOME`);
            value = path.join(home, value.slice(2));
        }
        if (!path.isAbsolute(value)) throw new Error(`${field}=${value} is not absolute`);
        try {
            return fs.realpathSync(value);
        } catch (error) {
            throw new Error(`${field}=${value} cannot be resolved (${error.code})`);
        }
    }
    const expected = canonical(process.argv[1], "installation config", process.env.HOME);
    function matches(value, field, home) {
        const actual = canonical(value, field, home);
        if (actual !== expected) throw new Error(`${field} resolves to ${actual}, expected ${expected}`);
    }
    matches(status.config?.cli?.path, "config.cli.path", process.env.HOME);
    if (status.config.cli.valid === false) throw new Error(`config.cli.valid=false for ${expected}`);
    if (!service) throw new Error("gateway status is missing service");

    const runtime = service.runtime?.status;
    const ports = [status.port, status.portCli].filter(Boolean);
    const portsFree = status.port?.status === "free" &&
        ports.every(port => port.status === "free" && !(port.listeners?.length > 0));
    const stopped = runtime === "stopped" ||
        (service.loaded === false && runtime !== "running");
    if (stopped && portsFree) {
        console.log("defer");
        process.exit(0);
    }
    if (service.loaded !== true) {
        throw new Error(`service.loaded=${service.loaded}, service.runtime.status=${runtime ?? "missing"}, port.status=${status.port?.status ?? "missing"}; no managed restart target and gateway inactivity is unconfirmed`);
    }
    matches(status.config?.daemon?.path, "config.daemon.path", process.env.HOME);
    if (status.config.daemon.valid === false) throw new Error(`config.daemon.valid=false for ${expected}`);
    const env = service.command?.environment || {};
    if (env.OPENCLAW_CONFIG_PATH) {
        matches(env.OPENCLAW_CONFIG_PATH, "service.command.environment.OPENCLAW_CONFIG_PATH", env.HOME);
    }
    console.log("restart");
} catch (error) {
    console.log(error instanceof SyntaxError ? "gateway status is not valid JSON" : error.message);
    process.exit(1);
}
' "$config_path" <<<"$status")"; then
        if [ "$decision" = "defer" ]; then
            OPENCLAW_GATEWAY_RESTART_NEEDED=0
        fi
    else
        OPENCLAW_GATEWAY_CONFIG_ERROR="$decision"
        return 1
    fi
}

help_lists_flag() {
    local help_text="$1"
    local flag="$2"

    grep -Eq "(^|[^[:alnum:]_.-])${flag}([^[:alnum:]_.-]|$)" <<<"$help_text"
}

is_unset_config_path() {
    local output="$1"

    [[ "$output" == *"valid but unset"* ]] || [[ "$output" == *"Config path not found"* ]]
}

# Capture stdout and stderr separately so CLI warnings on stderr (for example
# Node.js security warnings) never corrupt JSON payloads when `config get`
# succeeds, while legacy "Config path not found" messages written to stderr are
# still recognized on non-zero exits.
read_openclaw_config_json() {
    local openclaw_bin="$1"
    local state_dir="$2"
    local config_path="$3"
    local err_file stdout stderr="" rc read_ok=1 rm_ok=1

    err_file="$(mktemp)" || return 1
    stdout="$(env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$state_dir" \
        "$openclaw_bin" config get "$config_path" --json 2>"$err_file")" && rc=0 || rc=$?
    if ! stderr="$(cat "$err_file")"; then
        echo "ERROR: failed to read stderr log for 'openclaw config get $config_path --json'" >&2
        read_ok=0
    fi
    if ! rm -f "$err_file"; then
        echo "ERROR: failed to remove temporary stderr log '$err_file'" >&2
        rm_ok=0
    fi
    if [ "$read_ok" != "1" ] || [ "$rm_ok" != "1" ]; then
        OPENCLAW_CONFIG_STATE="error"
        OPENCLAW_CONFIG_VALUE=""
        return 1
    fi

    if [ "$rc" = "0" ]; then
        OPENCLAW_CONFIG_STATE="value"
        OPENCLAW_CONFIG_VALUE="$stdout"
    elif is_unset_config_path "$stdout" || is_unset_config_path "$stderr"; then
        OPENCLAW_CONFIG_STATE="absent"
        OPENCLAW_CONFIG_VALUE=""
    else
        OPENCLAW_CONFIG_STATE="error"
        OPENCLAW_CONFIG_VALUE="$stdout"
        if [ -n "$stderr" ]; then
            if [ -n "$OPENCLAW_CONFIG_VALUE" ]; then
                OPENCLAW_CONFIG_VALUE+=$'\n'
            fi
            OPENCLAW_CONFIG_VALUE+="$stderr"
        fi
    fi
}

root_config_uses_include() {
    local config_path="$1"

    [ -f "$config_path" ] && grep -Fq '$include' -- "$config_path"
}

openclaw_version_from_line() {
    local line="$1"
    local -a tokens
    local version_token=""
    local trailing_start=0
    local label

    read -r -a tokens <<<"$line"
    case "${#tokens[@]}" in
        0) return 1 ;;
        1) version_token="${tokens[0]}" ;;
        *)
            label="${tokens[0]%:}"
            if [[ ! "$label" =~ ^[Oo][Pp][Ee][Nn][Cc][Ll][Aa][Ww]$ ]]; then
                return 1
            fi
            if [ "${tokens[1],,}" = "cli" ] && [ "${tokens[2]:-}" != "" ] \
                && [ "${tokens[2],,}" = "version" ] && [ "${tokens[3]:-}" != "" ]; then
                version_token="${tokens[3]}"
                trailing_start=4
            elif [ "${tokens[1],,}" = "version" ] && [ "${tokens[2]:-}" != "" ]; then
                version_token="${tokens[2]}"
                trailing_start=3
            else
                version_token="${tokens[1]}"
                trailing_start=2
            fi
            if [ "${#tokens[@]}" -gt "$trailing_start" ]; then
                if [[ "${tokens[$trailing_start]}" != \(* ]] \
                    || [[ "${tokens[${#tokens[@]}-1]}" != *\) ]]; then
                    return 1
                fi
            fi
            ;;
    esac

    version_token="${version_token#[vV]}"
    if [[ ! "$version_token" =~ ^[0-9]{4}\.[0-9]+\.[0-9]+(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?(\+[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$ ]]; then
        return 1
    fi
    printf '%s\n' "$version_token"
}

parse_openclaw_version_output() {
    local output="$1"
    local line candidate
    local found=""
    local count=0

    while IFS= read -r line || [ -n "$line" ]; do
        if candidate="$(openclaw_version_from_line "$line")"; then
            found="$candidate"
            count=$((count + 1))
        fi
    done <<<"$output"

    [ "$count" -eq 1 ] || return 1
    printf '%s\n' "$found"
}

openclaw_version_ge_release() {
    local version="$1"
    local required="$2"
    local without_build="${version%%+*}"
    local core="${without_build%%-*}"
    local required_core="${required%%[-+]*}"
    local suffix=""
    local year month day required_year required_month required_day

    if [[ "$without_build" == *-* ]]; then
        suffix="${without_build#*-}"
    fi
    IFS=. read -r year month day <<<"$core"
    IFS=. read -r required_year required_month required_day <<<"$required_core"
    year=$((10#$year))
    month=$((10#$month))
    day=$((10#$day))
    required_year=$((10#$required_year))
    required_month=$((10#$required_month))
    required_day=$((10#$required_day))

    if (( year != required_year )); then
        (( year > required_year ))
        return
    fi
    if (( month != required_month )); then
        (( month > required_month ))
        return
    fi
    if (( day != required_day )); then
        (( day > required_day ))
        return
    fi
    [ -z "$suffix" ] || [[ "$suffix" =~ ^[0-9]+(\.[0-9]+)*$ ]]
}

classify_openclaw_version() {
    local version="$1"

    if ! openclaw_version_ge_release "$version" "$OPENCLAW_MIN_VERSION"; then
        printf '%s\n' "unsupported"
    elif openclaw_version_ge_release "$version" "$OPENCLAW_CONDITIONAL_CONFIG_VERSION"; then
        printf '%s\n' "conditional"
    else
        printf '%s\n' "plain-json"
    fi
}

prepare_openclaw_config_set() {
    local openclaw_bin="$1"
    local state_dir="$2"
    local config_path="$3"
    local config_field="$4"
    local config_value="$5"
    local current_state="$6"
    local current_value="$7"
    local config_set_help

    OPENCLAW_CONFIG_SET_ARGS=(config set "$config_field" "$config_value")
    OPENCLAW_CONFIG_WRITE_ERROR=""

    if ! config_set_help="$(env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$state_dir" \
        "$openclaw_bin" config set --help 2>/dev/null)"; then
        OPENCLAW_CONFIG_WRITE_ERROR="could not determine OpenClaw config write capabilities"
        return 1
    fi

    case "$OPENCLAW_COMPAT_MODE" in
        conditional)
            if ! help_lists_flag "$config_set_help" "--expect-current-absent" \
                || ! help_lists_flag "$config_set_help" "--expect-current-json"; then
                OPENCLAW_CONFIG_WRITE_ERROR="OpenClaw $OPENCLAW_VERSION lacks the conditional config flags required for a safe config update"
                return 1
            fi
            if [ "$current_state" = "absent" ]; then
                OPENCLAW_CONFIG_SET_ARGS+=(--expect-current-absent)
            else
                OPENCLAW_CONFIG_SET_ARGS+=(--expect-current-json "$current_value")
            fi
            ;;
        plain-json)
            if ! help_lists_flag "$config_set_help" "--json"; then
                OPENCLAW_CONFIG_WRITE_ERROR="OpenClaw $OPENCLAW_VERSION lacks the JSON config mode required for a safe config update"
                return 1
            fi
            if root_config_uses_include "$config_path"; then
                OPENCLAW_CONFIG_WRITE_ERROR="$config_path uses \$include, but OpenClaw $OPENCLAW_VERSION cannot update it safely"
                return 1
            fi
            OPENCLAW_CONFIG_SET_ARGS+=(--json)
            ;;
        *)
            OPENCLAW_CONFIG_WRITE_ERROR="OpenClaw $OPENCLAW_VERSION has no supported config write mode"
            return 1
            ;;
    esac
}

probe_openclaw_compat() {
    local openclaw_bin="$1"
    local state_dir="$2"
    local output rc

    OPENCLAW_VERSION=""
    OPENCLAW_COMPAT_MODE="unverifiable"
    OPENCLAW_COMPAT_ERROR=""

    output="$(env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$state_dir" \
        "$openclaw_bin" --version 2>&1)" && rc=0 || rc=$?
    if [ "$rc" -ne 0 ]; then
        OPENCLAW_COMPAT_ERROR="version probe exited with status $rc"
        return 1
    fi
    if ! OPENCLAW_VERSION="$(parse_openclaw_version_output "$output")"; then
        OPENCLAW_COMPAT_ERROR="could not parse an unambiguous version from: ${output//$'\n'/ }"
        return 1
    fi
    OPENCLAW_COMPAT_MODE="$(classify_openclaw_version "$OPENCLAW_VERSION")"
    if [ "$OPENCLAW_COMPAT_MODE" = "unsupported" ]; then
        OPENCLAW_COMPAT_ERROR="OpenClaw $OPENCLAW_VERSION is older than the minimum supported version $OPENCLAW_MIN_VERSION"
        return 2
    fi
}
