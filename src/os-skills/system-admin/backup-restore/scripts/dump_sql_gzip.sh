#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Publish a private SQL archive only when both sides of the pipeline succeed.
set -euo pipefail

if (( $# < 2 )); then
    echo 'Usage: dump_sql_gzip.sh OUTPUT.sql.gz DUMP_COMMAND [ARG ...]' >&2
    exit 2
fi
output=$1
shift
case "$1" in
    mysqldump|mariadb-dump|pg_dump|pg_dumpall) ;;
    *) echo "Unsupported SQL dump command: $1" >&2; exit 2 ;;
esac

umask 077
tmp=$(mktemp -- "${output}.XXXXXX")
trap 'rm -f -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM

"$@" | gzip > "$tmp"
# Link within the same directory. A concurrent backup or a same-second
# retry must not overwrite an existing archive or write into a directory.
ln -T -- "$tmp" "$output"
