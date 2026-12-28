#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Publish a private SQL archive only when both sides of the pipeline succeed.
set -euo pipefail

tmp=""
pipe_dir=""
dump_pid=""
gzip_pid=""

stop_active_pipeline() {
    # Signal both stages before waiting so neither stays blocked on the FIFO
    # while the other shuts down. Send TERM (not INT, which POSIX ignores for
    # backgrounded commands).
    [ -n "$dump_pid" ] && kill -TERM "$dump_pid" 2>/dev/null || true
    [ -n "$gzip_pid" ] && kill -TERM "$gzip_pid" 2>/dev/null || true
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
shift
case "$1" in
    mysqldump|mariadb-dump|pg_dump|pg_dumpall) ;;
    *) echo "Unsupported SQL dump command: $1" >&2; exit 2 ;;
esac

validate_output_name() {
    local LC_ALL=C
    # Never echo a malformed path into a line-oriented backup log.
    case "$1" in
        ''|*/|.|..|*/.|*/..)
            echo 'dump_sql_gzip: output must include an archive filename' >&2
            return 2 ;;
        -*)
            echo 'dump_sql_gzip: output starts with a dash, use an explicit path such as ./-db.sql.gz' >&2
            return 2 ;;
        *[[:cntrl:]]*)
            echo 'dump_sql_gzip: output contains a control character' >&2
            return 2 ;;
    esac
}

validate_output_parent() {
    local parent=$1 name=$2 limit LC_ALL=C
    if [[ ! -d $parent ]]; then
        echo 'dump_sql_gzip: output parent must be an existing directory' >&2
        return 2
    fi
    if [[ ! -w $parent || ! -x $parent ]]; then
        echo 'dump_sql_gzip: output directory requires write and search access' >&2
        return 2
    fi
    # NAME_MAX counts bytes. Some filesystems report an indeterminate limit.
    if limit=$(getconf NAME_MAX "$parent" 2>/dev/null) &&
        [[ $limit =~ ^[0-9]+$ ]] && (( ${#name} > limit )); then
        echo 'dump_sql_gzip: output filename exceeds the directory name limit' >&2
        return 2
    fi
}

stage_archive() {
    local destination=$1 parent=./ template=.sql.XXXXXX
    validate_output_name "$destination"
    if [[ $destination == */* ]]; then
        parent=${destination%/*}/
    fi
    validate_output_parent "$parent" "${destination##*/}"
    if [[ -L $destination || ( -e $destination && ! -f $destination ) ]]; then
        echo 'dump_sql_gzip: output cannot be a symlink, directory or special file' >&2
        return 2
    fi

    # Keep the temporary name short and distinct from the requested name
    # even if the caller picked a name that matches our template.
    if [[ ${destination##*/} == .sql.* ]]; then
        template=.dump.XXXXXX
    fi
    tmp=$(mktemp -- "${parent}$template")
}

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
trap cleanup EXIT
trap 'handle_signal 129' HUP
trap 'handle_signal 130' INT
trap 'handle_signal 143' TERM

stage_archive "$output"
pipe_dir=$(mktemp -d)
pipe_path="$pipe_dir/sql.pipe"
mkfifo -- "$pipe_path"

# Connect dump and gzip via a private FIFO and wait explicitly so HUP/INT/TERM
# traps fire immediately instead of deferring until a foreground pipeline exits.
gzip < "$pipe_path" > "$tmp" &
gzip_pid=$!
"$@" > "$pipe_path" &
dump_pid=$!

dump_rc=0
wait "$dump_pid" || dump_rc=$?
dump_pid=""
gzip_rc=0
wait "$gzip_pid" || gzip_rc=$?
gzip_pid=""

if (( gzip_rc != 0 )); then exit "$gzip_rc"; fi
if (( dump_rc != 0 )); then exit "$dump_rc"; fi

# Link within the same directory. A concurrent backup or a same-second
# retry must not overwrite an existing archive or write into a directory.
publish_dump "$tmp" "$output"
