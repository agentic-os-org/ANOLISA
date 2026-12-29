#!/bin/bash
# Shared dmesg filtering for kernel-dev example Makefiles.

usage_error() {
    printf 'Error: %s\n' "$1" >&2
    echo "Usage: dmesg_filter.sh MODULE LIMIT EMPTY_MESSAGE" >&2
    exit 2
}

validate_module() {
    local module="$1"
    if [[ ! "$module" =~ ^[A-Za-z0-9_][A-Za-z0-9_-]*$ ]]; then
        usage_error "Invalid module name: $module"
    fi
}

validate_limit() {
    local limit="$1"
    case "$limit" in
        ''|0*|*[!0-9]*)
            usage_error "Invalid line limit: $limit (expected a positive integer)"
            ;;
    esac
    if [ "${#limit}" -gt 10 ] || (( 10#$limit < 1 || 10#$limit > 2147483647 )); then
        usage_error "Invalid line limit: $limit (expected a positive integer)"
    fi
}

dmesg_failure() {
    echo "Error: Failed to read kernel logs (dmesg exited $1)" >&2
}

dmesg_filter() {
    local module=$1 normalized=${1//-/_}
    awk -v mod="$module" -v norm="$normalized" 'BEGIN{m=tolower(mod); n=tolower(norm); alt=(n == m ? m : "(" m "|" n ")")} {l=tolower($0); if (l ~ ("(^|[^a-z0-9_-])" alt "([^a-z0-9_-]|$)")) print}'
}

show_dmesg() {
    local module=$1 limit=$2 empty_message=$3 output filtered rc status=0
    validate_module "$module"
    validate_limit "$limit"
    if output=$(dmesg); then
        filtered=$(set -o pipefail; printf '%s\n' "$output" | dmesg_filter "$module" | tail -n "$limit") || status=$?
        if (( status != 0 )); then
            echo "Error: Failed to filter kernel logs (pipeline exited $status)" >&2
            return "$status"
        fi
        if [ -n "$filtered" ]; then
            printf '%s\n' "$filtered"
        else
            echo "$empty_message"
        fi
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
