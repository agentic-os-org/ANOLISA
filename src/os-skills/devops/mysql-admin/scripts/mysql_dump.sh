#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run one reviewed MySQL dump in the directory checked during preflight.
set -euo pipefail

usage() {
    echo 'Usage: mysql_dump.sh [--defaults-extra-file=PATH] gtid|filepos DATABASE' >&2
    exit 2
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
day=$(date +%F)
tmp=$(mktemp -- './.mysqldump.XXXXXXXX')
trap 'rm -f -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
output="./dump_${day}_${db}_${1}_${tmp##*.}.sql"

mysqldump "${defaults[@]}" --single-transaction "${anchor[@]}" \
    --routines --triggers --events --comments --dump-date -- "$db" > "$tmp"
if ! tail -n 1 -- "$tmp" | grep -q '^-- Dump completed on '; then
    echo 'mysql_dump: missing completion footer' >&2
    exit 1
fi

# Publish on the same filesystem without replacing an existing backup.
ln -T -- "$tmp" "$output"
printf '%s\n' "$output"
