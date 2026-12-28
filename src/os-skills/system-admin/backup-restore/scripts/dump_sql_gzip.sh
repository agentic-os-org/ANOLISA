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

publish_dump() {
    local archive=$1 destination=$2 bytes

    # A successful export can still produce a valid gzip of an empty stream.
    # Drain it so pipefail also catches a damaged trailer after valid data.
    if ! bytes=$(gzip -dc -- "$archive" | wc -c); then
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
tmp=$(mktemp -- "${output}.XXXXXX")
trap 'rm -f -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM

"$@" | gzip > "$tmp"
# Link within the same directory. A concurrent backup or a same-second
# retry must not overwrite an existing archive or write into a directory.
publish_dump "$tmp" "$output"
