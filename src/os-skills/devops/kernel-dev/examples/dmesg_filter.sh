#!/bin/bash
# Shared dmesg filtering for kernel-dev example Makefiles.

dmesg_failure() {
    echo "Error: Failed to read kernel logs (dmesg exited $1)" >&2
}

dmesg_filter() {
    local module=$1
    awk -v mod="$module" 'BEGIN{m=tolower(mod)} {l=tolower($0); if (l ~ ("(^|[^a-z0-9_-])" m "([^a-z0-9_-]|$)")) print}'
}

show_dmesg() {
    local module=$1 limit=$2 empty_message=$3 output rc
    if output=$(dmesg); then
        printf '%s\n' "$output" | dmesg_filter "$module" | tail -n "$limit" | grep . || echo "$empty_message"
    else
        rc=$?
        dmesg_failure "$rc"
        return "$rc"
    fi
}

if (( $# != 3 )); then
    echo "Usage: dmesg_filter.sh MODULE LIMIT EMPTY_MESSAGE" >&2
    exit 2
fi
show_dmesg "$1" "$2" "$3"
