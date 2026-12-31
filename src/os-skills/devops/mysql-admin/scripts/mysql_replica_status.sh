#!/usr/bin/env bash
# Report one row per replication channel without running topology changes.

usage() {
    echo 'usage: mysql_replica_status.sh mysql|mysql-legacy|mariadb [--defaults-extra-file=PATH]' >&2
    exit 2
}

case ${1-} in
    mysql)        query='SHOW REPLICA STATUS' ;;
    mysql-legacy) query='SHOW SLAVE STATUS' ;;
    mariadb)      query='SHOW ALL SLAVES STATUS' ;;
    *) usage ;;
esac
shift
if (( $# > 1 )) || [[ $# == 1 && $1 != --defaults-extra-file=?* ]]; then
    usage
fi

# Keep mysql's status and diagnostics. Batch escaping keeps literal tabs
# and newlines in error messages from splitting fields or rows.
# Client defaults can enable vertical or auto-vertical output even in batch mode.
# Append a NUL sentinel inside an isolated producer so embedded NUL bytes
# cannot be silently dropped by command substitution even if mysql is a shell
# function using exec or exit.
query_replica_status() {
    local output extra
    local -a statuses
    {
        local rc=0
        ( mysql "$@" --batch --skip-vertical --skip-auto-vertical-output --skip-raw --column-names -e "$query" ) || rc=$?
        printf '\0'
        exit "$rc"
    } | (
        # Keep exit local to the reader even if Bash inherited lastpipe.
        if ! IFS= read -r -d '' output; then
            exit 42
        fi
        if IFS= read -r -d '' extra; then
            while IFS= read -r -d '' _; do :; done
            exit 42
        fi
        printf '%s' "$output"
    )
    statuses=("${PIPESTATUS[@]}")
    if (( statuses[0] != 0 )); then
        return "${statuses[0]}"
    fi
    if (( statuses[1] != 0 )); then
        echo 'mysql_replica_status: unexpected replication status output' >&2
        return 1
    fi
}

# Preserve trailing blank rows across command substitution using a trailing dot
# sentinel, then strip at most one final line ending (LF or CRLF).
rows=$(query_replica_status "$@" && printf '.') || exit "$?"
rows=${rows%.}
case $rows in
    *$'\r\n') rows=${rows%$'\r\n'} ;;
    *$'\n')   rows=${rows%$'\n'} ;;
esac
if [[ -z $rows ]]; then
    echo 'No replication status rows returned.'
    exit 0
fi

# The order and spelling vary by server. Check all rows before printing
# so a malformed result cannot hide one of the replication channels.
report=$(LC_ALL=C awk -F '\t' '
    BEGIN { OFS = FS }
    { sub(/\r$/, "") }
    NR == 1 {
        width = NF
        for (i = 1; i <= NF; i++) {
            if ($i ~ /^(Channel_Name|Connection_name)$/) {
                if (channel) { failed = 1; exit 1 }
                channel = i
            }
            if ($i ~ /^(Replica|Slave)_IO_Running$/) {
                if (io) { failed = 1; exit 1 }
                io = i
            }
            if ($i ~ /^(Replica|Slave)_SQL_Running$/) {
                if (sql) { failed = 1; exit 1 }
                sql = i
            }
            if ($i ~ /^Seconds_Behind_(Source|Master)$/) {
                if (lag) { failed = 1; exit 1 }
                lag = i
            }
            if ($i == "Last_IO_Error") {
                if (ioerr) { failed = 1; exit 1 }
                ioerr = i
            }
            if ($i == "Last_SQL_Error") {
                if (sqlerr) { failed = 1; exit 1 }
                sqlerr = i
            }
        }
        if (!(channel && io && sql && lag && ioerr && sqlerr)) { failed = 1; exit 1 }
        print "Channel", $io, $sql, $lag, $ioerr, $sqlerr
        next
    }
    NF != width { failed = 1; exit 1 }
    { print ($channel == "" ? "(default)" : $channel), $io, $sql, $lag, $ioerr, $sqlerr }
    END { if (failed || NR < 2) exit 1 }
' <<< "$rows") || {
    echo 'mysql_replica_status: unexpected replication status output' >&2
    exit 1
}
printf '%s\n' "$report"
