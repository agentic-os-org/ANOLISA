#!/usr/bin/env bash
# Print one server data directory for a disk check on the database host.

query_datadir() {
    local rc
    # MySQL requires the optional defaults file before other client options.
    mysql "$@" --batch --raw -N -e 'SELECT @@datadir;' || {
        rc=$?
        printf 'mysql_datadir: SELECT @@datadir failed (mysql exit %d)\n' "$rc" >&2
        return "$rc"
    }
}

validate_datadir() {
    local dir=$1
    case $dir in
        *$'\r\n') dir=${dir%$'\r\n'} ;;
        *$'\n')   dir=${dir%$'\n'} ;;
    esac

    if [[ $dir != /* || $dir == *$'\n'* || $dir == *$'\r'* ]]; then
        printf 'mysql_datadir: expected one absolute path from @@datadir\n' >&2
        return 1
    fi
    printf '%s\n' "$dir"
}

main() {
    local reply
    if (( $# > 1 )) || [[ $# == 1 && $1 != --defaults-extra-file=?* ]]; then
        printf 'usage: mysql_datadir.sh [--defaults-extra-file=PATH]\n' >&2
        return 2
    fi

    # Command substitution strips every trailing LF. Append a marker only on
    # success so extra blank rows survive and a failed query keeps its status.
    reply=$(query_datadir "$@" && printf '.') || return "$?"
    validate_datadir "${reply%.}"
}

main "$@"
