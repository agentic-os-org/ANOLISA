#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run one reviewed MySQL dump in the directory checked during preflight.
set -euo pipefail
set +m

tmp=""
dump_pid=""
defaults_flag=""
mode=""
db=""
output=""
TERM_GRACE_SECONDS="${TERM_GRACE_SECONDS-5}"

usage() {
    echo 'Usage: mysql_dump.sh [--defaults-extra-file=PATH] gtid|filepos DATABASE' >&2
    exit 2
}

validate_term_grace() {
    case "$TERM_GRACE_SECONDS" in
        ''|*[!0-9]*)
            echo 'mysql_dump: TERM_GRACE_SECONDS must be a positive integer' >&2
            return 2
            ;;
    esac
    # Strip leading zeros so a decimal round trip can detect overflow.
    local grace=${TERM_GRACE_SECONDS#"${TERM_GRACE_SECONDS%%[!0]*}"}
    if [ -z "$grace" ] || [ "$((10#$grace))" != "$grace" ]; then
        echo 'mysql_dump: TERM_GRACE_SECONDS must be a positive integer' >&2
        return 2
    fi
    TERM_GRACE_SECONDS=$grace
}

signal_dump() {
    local pid=$1 signal=$2
    [ -n "$pid" ] || return 0
    # Signal the process group; before setsid(2) runs the group does not exist
    # yet, so fall back to the leader PID.
    kill "-$signal" -- "-$pid" 2>/dev/null || kill "-$signal" "$pid" 2>/dev/null || true
}

pid_alive() {
    local pid=$1 stat
    [ -n "$pid" ] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    if [ -r "/proc/$pid/stat" ]; then
        read -r stat < "/proc/$pid/stat" 2>/dev/null || return 1
        case "${stat##*) }" in
            Z\ *) return 1 ;;
        esac
    fi
    return 0
}

dump_group_alive() {
    local pid=$1
    [ -n "$pid" ] || return 1
    kill -0 -- "-$pid" 2>/dev/null && return 0
    pid_alive "$pid"
}

stop_active_dump() {
    local dump_group=$dump_pid
    # Send TERM (not INT, which POSIX ignores for backgrounded commands) to
    # the dump process group and leader PID, then escalate to KILL if the dump
    # or any of its descendants ignores TERM.
    signal_dump "$dump_group" TERM
    # SECONDS has one-second granularity, so wait until it is strictly greater
    # than the grace period to guarantee at least TERM_GRACE_SECONDS elapse.
    SECONDS=0
    while dump_group_alive "$dump_group"; do
        if (( SECONDS > TERM_GRACE_SECONDS )); then
            signal_dump "$dump_group" KILL
            break
        fi
        sleep 0.05 2>/dev/null || sleep 1
    done
    if [ -n "$dump_pid" ]; then
        wait "$dump_pid" 2>/dev/null || true
        dump_pid=""
    fi
}

handle_signal() {
    local rc=$1
    trap '' HUP INT TERM
    exit "$rc"
}

cleanup() {
    local rc=$?
    trap - EXIT
    trap '' HUP INT TERM
    set +e
    stop_active_dump
    if [ -n "$tmp" ]; then
        rm -f -- "$tmp"
        tmp=""
    fi
    exit "$rc"
}

parse_args() {
    if [[ ${1:-} == --defaults-extra-file=?* ]]; then
        defaults_flag="$1"
        shift
    fi
    (( $# == 2 )) || usage
    case "$1" in
        gtid)    mode=gtid ;;
        filepos) mode=filepos ;;
        *) usage ;;
    esac
    db="$2"
    [[ -n $db && $db != */* && $db != *[[:cntrl:]]* ]] || usage
}

build_dump_args() {
    # Never expand an array that may be empty under set -u: bash 4.3 and
    # older abort when the defaults array has no element.
    if [ -n "$defaults_flag" ]; then
        dump_args=("$defaults_flag" --single-transaction)
    else
        dump_args=(--single-transaction)
    fi
    case "$mode" in
        gtid)    dump_args+=(--set-gtid-purged=ON) ;;
        filepos) dump_args+=(--source-data=2 --set-gtid-purged=OFF) ;;
    esac
    # Option files can suppress table definitions or rows and still produce a footer.
    dump_args+=(--no-create-info=0 --no-data=0)
    dump_args+=(--routines --triggers --events --comments --dump-date -- "$db")
}

verify_footer() {
    # Let grep drain the pipe so pipefail can report errors from tail.
    if ! tail -n 1 -- "$tmp" | grep '^-- Dump completed on ' >/dev/null; then
        echo 'mysql_dump: missing completion footer' >&2
        exit 1
    fi
}

publish_dump() {
    local destination=$1
    # Publish on the same filesystem without replacing an existing backup.
    ln -T -- "$tmp" "$destination"
    printf '%s\n' "$destination"
}

parse_args "$@"
validate_term_grace || exit $?

umask 077
trap cleanup EXIT
trap 'handle_signal 129' HUP
trap 'handle_signal 130' INT
trap 'handle_signal 143' TERM

day=$(date +%F)
tmp=$(mktemp -- './.mysqldump.XXXXXXXX')
output="./dump_${day}_${db}_${mode}_${tmp##*.}.sql"

build_dump_args

# Run mysqldump asynchronously under wait so HUP/INT/TERM traps fire
# immediately instead of waiting for a long dump to finish. Each dump runs in
# its own session/process group so cleanup can signal descendants even after
# the leader exits.
if command -v setsid >/dev/null 2>&1; then
    setsid -- mysqldump "${dump_args[@]}" < /dev/null > "$tmp" &
    dump_pid=$!
else
    set -m
    mysqldump "${dump_args[@]}" < /dev/null > "$tmp" &
    dump_pid=$!
    set +m
fi
dump_rc=0
wait "$dump_pid" || dump_rc=$?
dump_pid=""
if [ "$dump_rc" -ne 0 ]; then
    exit "$dump_rc"
fi

verify_footer
publish_dump "$output"
