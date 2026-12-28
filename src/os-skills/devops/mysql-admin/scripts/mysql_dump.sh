#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run one reviewed MySQL dump in the directory checked during preflight.
set -euo pipefail

tmp=""
dump_pid=""

usage() {
    echo 'Usage: mysql_dump.sh [--defaults-extra-file=PATH] gtid|filepos DATABASE' >&2
    exit 2
}

stop_active_dump() {
    if [ -n "$dump_pid" ]; then
        # Send TERM (not INT, which POSIX ignores for backgrounded commands)
        # and reap mysqldump before removing the staged file.
        kill -TERM "$dump_pid" 2>/dev/null || true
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

defaults=()
if [[ ${1:-} == --defaults-extra-file=?* ]]; then
    defaults=("$1")
    shift
fi
(( $# == 2 )) || usage
case "$1" in
    gtid)    anchor=(--set-gtid-purged=ON) ;;
    filepos) anchor=(--source-data=2 --set-gtid-purged=OFF) ;;
    *) usage ;;
esac
db=$2
[[ -n $db && $db != */* && $db != *[[:cntrl:]]* ]] || usage

umask 077
trap cleanup EXIT
trap 'handle_signal 129' HUP
trap 'handle_signal 130' INT
trap 'handle_signal 143' TERM

day=$(date +%F)
tmp=$(mktemp -- './.mysqldump.XXXXXXXX')
output="./dump_${day}_${db}_${1}_${tmp##*.}.sql"

# Run mysqldump asynchronously under wait so HUP/INT/TERM traps fire
# immediately instead of waiting for a long dump to finish.
mysqldump "${defaults[@]}" --single-transaction "${anchor[@]}" \
    --routines --triggers --events --comments --dump-date -- "$db" > "$tmp" &
dump_pid=$!
dump_rc=0
wait "$dump_pid" || dump_rc=$?
dump_pid=""
if [ "$dump_rc" -ne 0 ]; then
    exit "$dump_rc"
fi
if ! tail -n 1 -- "$tmp" | grep -q '^-- Dump completed on '; then
    echo 'mysql_dump: missing completion footer' >&2
    exit 1
fi

# Publish on the same filesystem without replacing an existing backup.
ln -T -- "$tmp" "$output"
printf '%s\n' "$output"
