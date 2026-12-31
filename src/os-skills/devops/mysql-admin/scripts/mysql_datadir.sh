#!/usr/bin/env bash
# Print one server data directory for a disk check on the database host.

query_datadir() {
    local output extra
    local -a statuses
    local -a client=(mysql)
    # A standalone timeout cannot invoke a shell function. Some hosts have
    # no timeout command, or an unrelated command with the same name.
    if [[ $(type -t mysql) == file && $(timeout --help 2>/dev/null) == *-k* ]]; then
        client=(timeout -k 1 10 mysql)
    fi
    # MySQL requires the optional defaults file before other client options.
    # Client defaults can enable vertical or auto-vertical output even in
    # batch mode; disable both so @@datadir stays one tab-separated field.
    # Append a NUL sentinel and read with -d '': a second NUL means mysql
    # emitted NUL before command substitution could silently drop it. Drain
    # the pipe so mysql never gets SIGPIPE before wait/PIPESTATUS.
    {
        local rc=0
        # Run the client in a subshell so a mysql shell function calling exec
        # or exit cannot skip the trailing NUL sentinel.
        ( "${client[@]}" "$@" --batch --skip-vertical --skip-auto-vertical-output --raw -N -e 'SELECT @@datadir;' ) || rc=$?
        printf '\0'
        exit "$rc"
    } | (
        # Keep exit local to the reader even if Bash inherited lastpipe.
        IFS= read -r -d '' output
        if IFS= read -r -d '' extra; then
            while IFS= read -r -d '' _; do :; done
            exit 42
        fi
        printf '%s' "$output"
    )
    statuses=("${PIPESTATUS[@]}")
    if (( statuses[0] == 124 )) && [[ ${client[0]} == timeout ]]; then
        printf 'mysql_datadir: SELECT @@datadir timed out after 10 seconds\n' >&2
        return 124
    fi
    if (( statuses[0] != 0 )); then
        printf 'mysql_datadir: SELECT @@datadir failed (mysql exit %d)\n' "${statuses[0]}" >&2
        return "${statuses[0]}"
    fi
    if (( statuses[1] != 0 )); then
        printf 'mysql_datadir: expected one absolute path from @@datadir\n' >&2
        return 1
    fi
}

has_control_chars() {
    local value=$1
    local LC_ALL=C
    [[ "$value" == *[$'\x01'-$'\x08'$'\x0a'-$'\x1f'$'\x7f']* ]] && return 0
    [[ "$value" == *$'\xc2'[$'\x80'-$'\x9f']* ]] && return 0

    local i=0 len=${#value} byte need=0 first_need=0 lead=""
    while [ "$i" -lt "$len" ]; do
        byte="${value:i:1}"
        if [ "$need" -gt 0 ]; then
            case "$byte" in
                [$'\x80'-$'\xbf']) ;;
                *) return 0 ;;
            esac
            if [ "$first_need" -eq 1 ]; then
                case "$lead" in
                    $'\xe0') [[ "$byte" == [$'\xa0'-$'\xbf'] ]] || return 0 ;;
                    $'\xed') [[ "$byte" == [$'\x80'-$'\x9f'] ]] || return 0 ;;
                    $'\xf0') [[ "$byte" == [$'\x90'-$'\xbf'] ]] || return 0 ;;
                    $'\xf4') [[ "$byte" == [$'\x80'-$'\x8f'] ]] || return 0 ;;
                esac
                first_need=0
            fi
            need=$((need - 1))
        else
            case "$byte" in
                [$'\x09'$'\x20'-$'\x7e']) ;;
                [$'\x80'-$'\xbf']) return 0 ;;
                [$'\xc2'-$'\xdf']) need=1 ;;
                $'\xe0') need=2; lead=$byte; first_need=1 ;;
                [$'\xe1'-$'\xec'$'\xee'-$'\xef']) need=2 ;;
                $'\xed') need=2; lead=$byte; first_need=1 ;;
                $'\xf0') need=3; lead=$byte; first_need=1 ;;
                [$'\xf1'-$'\xf3']) need=3 ;;
                $'\xf4') need=3; lead=$byte; first_need=1 ;;
                *) return 0 ;;
            esac
        fi
        i=$((i + 1))
    done
    [ "$need" -eq 0 ] && return 1
    return 0
}

validate_datadir() {
    local dir=$1
    case $dir in
        *$'\r\n') dir=${dir%$'\r\n'} ;;
        *$'\n')   dir=${dir%$'\n'} ;;
    esac

    if [[ $dir != /* ]] || has_control_chars "$dir"; then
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
