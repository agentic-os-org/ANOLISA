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
rows=$(mysql "$@" --batch --skip-vertical --skip-auto-vertical-output --skip-raw --column-names -e "$query") || exit "$?"
if [[ -z $rows ]]; then
    echo 'No replication status rows returned.'
    exit 0
fi

# The order and spelling vary by server. Check all rows before printing
# so a malformed result cannot hide one of the replication channels.
report=$(awk -F '\t' '
    BEGIN { OFS = FS }
    NR == 1 {
        width = NF
        for (i = 1; i <= NF; i++) {
            if ($i ~ /^(Channel_Name|Connection_name)$/) channel = i
            if ($i ~ /^(Replica|Slave)_IO_Running$/) io = i
            if ($i ~ /^(Replica|Slave)_SQL_Running$/) sql = i
            if ($i ~ /^Seconds_Behind_(Source|Master)$/) lag = i
            if ($i == "Last_IO_Error") ioerr = i
            if ($i == "Last_SQL_Error") sqlerr = i
        }
        if (!(channel && io && sql && lag && ioerr && sqlerr)) exit 1
        print "Channel", $io, $sql, $lag, $ioerr, $sqlerr
        next
    }
    NF != width { exit 1 }
    { print ($channel == "" ? "(default)" : $channel), $io, $sql, $lag, $ioerr, $sqlerr }
    END { if (NR < 2) exit 1 }
' <<< "$rows") || {
    echo 'mysql_replica_status: unexpected replication status output' >&2
    exit 1
}
printf '%s\n' "$report"
