#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Publish a private SQL archive only when both sides of the pipeline succeed.
set -euo pipefail
set +m

tmp=""
pipe_dir=""
dump_pid=""
dump_pgid=""
gzip_pid=""
TERM_GRACE_SECONDS="${TERM_GRACE_SECONDS-5}"

validate_term_grace() {
    case "$TERM_GRACE_SECONDS" in
        ''|*[!0-9]*)
            echo 'dump_sql_gzip: TERM_GRACE_SECONDS must be a positive integer' >&2
            return 2
            ;;
    esac
    # Strip leading zeros so a decimal round trip can detect overflow.
    local grace=${TERM_GRACE_SECONDS#"${TERM_GRACE_SECONDS%%[!0]*}"}
    if [ -z "$grace" ] || [ "$((10#$grace))" != "$grace" ]; then
        echo 'dump_sql_gzip: TERM_GRACE_SECONDS must be a positive integer' >&2
        return 2
    fi
    TERM_GRACE_SECONDS=$grace
}

signal_stage() {
    local pid=$1 signal=$2 group=${3:-$1}
    [ -n "$group" ] || return 0
    # Signal the process group and the leader PID: before setsid(2) runs the
    # group does not exist yet, and a stage blocked opening the FIFO may not
    # have exec'd setsid at all.
    kill "-$signal" -- "-$group" 2>/dev/null || true
    [ -n "$pid" ] || return 0
    kill "-$signal" "$pid" 2>/dev/null || true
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

stage_alive() {
    local pid=$1 group=${2:-$1}
    [ -n "$group" ] || return 1
    kill -0 -- "-$group" 2>/dev/null && return 0
    pid_alive "$pid"
}

stop_active_pipeline() {
    # Signal both stages before waiting so neither stays blocked on the FIFO
    # while the other shuts down. Send TERM (not INT, which POSIX ignores for
    # backgrounded commands), then escalate to KILL if a stage or any of its
    # descendants ignores TERM.
    signal_stage "$dump_pid" TERM "$dump_pgid"
    signal_stage "$gzip_pid" TERM
    # SECONDS has one-second granularity, so wait until it is strictly greater
    # than the grace period to guarantee at least TERM_GRACE_SECONDS elapse.
    SECONDS=0
    while stage_alive "$dump_pid" "$dump_pgid" || stage_alive "$gzip_pid"; do
        if (( SECONDS > TERM_GRACE_SECONDS )); then
            signal_stage "$dump_pid" KILL "$dump_pgid"
            signal_stage "$gzip_pid" KILL
            break
        fi
        sleep 0.05 2>/dev/null || sleep 1
    done
    if [ -n "$dump_pid" ]; then
        wait "$dump_pid" 2>/dev/null || true
        dump_pid=""
    fi
    if [ -n "$gzip_pid" ]; then
        wait "$gzip_pid" 2>/dev/null || true
        gzip_pid=""
    fi
}

handle_signal() {
    trap '' HUP INT TERM
    exit "$1"
}

cleanup() {
    local rc=$?
    trap - EXIT
    trap '' HUP INT TERM
    set +e
    stop_active_pipeline
    [ -n "$tmp" ] && rm -f -- "$tmp" && tmp=""
    [ -n "$pipe_dir" ] && rm -rf -- "$pipe_dir" && pipe_dir=""
    exit "$rc"
}

if (( $# < 2 )); then
    echo 'Usage: dump_sql_gzip.sh OUTPUT.sql.gz DUMP_COMMAND [ARG ...]' >&2
    exit 2
fi
output=$1
if [[ -n "${HOME:-}" ]]; then
    case "$output" in
        "~") output="$HOME" ;;
        "~/"*) output="$HOME/${output:2}" ;;
    esac
fi
shift
case "$1" in
    mysqldump|mariadb-dump|pg_dump|pg_dumpall) ;;
    *) echo "Unsupported SQL dump command: $1" >&2; exit 2 ;;
esac
validate_term_grace || exit $?

publish_dump() {
    local archive=$1 destination=$2 bytes count="$pipe_dir/bytes" rc=0

    # A successful export can still produce a valid gzip of an empty stream.
    # A foreground command substitution would defer signal traps for the
    # entire readback. Give the verifier its own group, keeping both children
    # in it so the existing cleanup can stop them together.
    set -m
    (
        set +m
        # Drain the stream so pipefail also catches a damaged trailer.
        gzip -dc -- "$archive" | wc -c
    ) > "$count" &
    gzip_pid=$!
    set +m
    wait "$gzip_pid" || rc=$?
    gzip_pid=""
    if (( rc != 0 )) || ! read -r bytes < "$count"; then
        echo 'dump_sql_gzip: cannot verify compressed dump' >&2
        return 1
    fi
    if (( bytes == 0 )); then
        echo 'dump_sql_gzip: empty dump, refusing to publish' >&2
        return 1
    fi
    ln -T -- "$archive" "$destination"
}

umask 077
trap cleanup EXIT
trap 'handle_signal 129' HUP
trap 'handle_signal 130' INT
trap 'handle_signal 143' TERM

tmp=$(mktemp -- "${output}.XXXXXX")
pipe_dir=$(mktemp -d)
pipe_path="$pipe_dir/sql.pipe"
mkfifo -- "$pipe_path"

# Keep the caller's terminal available to the dump stage for interactive
# password prompts. setsid detaches the stage's controlling terminal, so
# clients that open /dev/tty fall back to stdin without SIGTTIN. Non-tty
# stdin stays on /dev/null as it did for background jobs without job control.
if [ -t 0 ]; then
    exec 3<&0
else
    exec 3</dev/null
fi

# Connect dump and gzip via a private FIFO and wait explicitly so HUP/INT/TERM
# traps fire immediately instead of deferring until a foreground pipeline exits.
# Each stage runs in its own session/process group so cleanup can signal
# descendants even after the stage leader exits.
if command -v setsid >/dev/null 2>&1; then
    setsid -- gzip < "$pipe_path" > "$tmp" &
    gzip_pid=$!
    setsid -- "$@" <&3 > "$pipe_path" &
    dump_pid=$!
else
    set -m
    gzip < "$pipe_path" > "$tmp" &
    gzip_pid=$!
    "$@" <&3 > "$pipe_path" &
    dump_pid=$!
    set +m
fi

dump_rc=0
wait "$dump_pid" || dump_rc=$?
# A wrapper can exit while its worker still holds the FIFO open. Keep
# only the live group during the gzip wait, never signal the reaped PID.
if kill -0 -- "-$dump_pid" 2>/dev/null; then
    dump_pgid=$dump_pid
fi
dump_pid=""
gzip_rc=0
wait "$gzip_pid" || gzip_rc=$?
gzip_pid=""
dump_pgid=""

if (( gzip_rc != 0 )); then exit "$gzip_rc"; fi
if (( dump_rc != 0 )); then exit "$dump_rc"; fi

# Link within the same directory. A concurrent backup or a same-second
# retry must not overwrite an existing archive or write into a directory.
publish_dump "$tmp" "$output"
