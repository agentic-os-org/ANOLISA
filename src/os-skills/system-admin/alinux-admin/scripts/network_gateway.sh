#!/bin/bash
# network_gateway.sh - Probe the first IPv4 default gateway without multi-route expansion.
set -euo pipefail

PING_COUNT="${PING_COUNT:-4}"

usage() {
    printf '%s\n' \
        'Usage: ./network_gateway.sh [-h|--help]' \
        '' \
        'Print the first IPv4 default gateway from `ip route show default` and ping it.' \
        'Set PING_COUNT to a positive integer to change the ping count (default: 4).'
}

is_valid_ping_count() {
    local value="$1"
    local LC_ALL=C
    [[ "$value" =~ ^[1-9][0-9]*$ ]]
}

is_ipv4() {
    local value="$1"
    local octet
    local -a octets
    [[ "$value" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 1
    IFS='.' read -r -a octets <<< "$value"
    for octet in "${octets[@]}"; do
        [[ "$octet" =~ ^(0|[1-9][0-9]{0,2})$ ]] || return 1
        ((octet <= 255)) || return 1
    done
    return 0
}

default_gateway() {
    local gateway rc
    # Drain the route dump so an early awk exit cannot give ip a SIGPIPE.
    # Bash may clear errexit inside command substitutions.
    gateway="$(ip route show default | awk '
        !found && /^default via / { print $3; found=1 }
        !found && /^default nhid [0-9]+ via / { print $5; found=1 }
    ')" || {
        rc=$?
        printf 'Error: default route lookup failed (status %d)\n' "$rc" >&2
        return "$rc"
    }
    if [ -n "$gateway" ] && ! is_ipv4 "$gateway"; then
        local candidates candidate
        # Rescan the same route forms as the first pass so a later nexthop
        # route can still supply the IPv4 gateway.
        candidates="$(ip route show default | awk '
            /^default via / { print $3 }
            /^default nhid [0-9]+ via / { print $5 }
        ')" || {
            rc=$?
            printf 'Error: default route lookup failed (status %d)\n' "$rc" >&2
            return "$rc"
        }
        gateway=""
        while IFS= read -r candidate; do
            if is_ipv4 "$candidate"; then
                gateway="$candidate"
                break
            fi
        done <<< "$candidates"
    fi
    if [ -z "$gateway" ] || ! is_ipv4 "$gateway"; then
        echo "Error: no IPv4 default gateway found" >&2
        return 1
    fi
    printf '%s\n' "$gateway"
}

ping_gateway() {
    local count="${PING_COUNT:-4}"
    local gateway
    if ! is_valid_ping_count "$count"; then
        printf 'Error: invalid PING_COUNT: %s (expected a positive integer)\n' "$count" >&2
        usage >&2
        return 2
    fi
    gateway="$(default_gateway)" || return "$?"
    echo "Default gateway: $gateway"
    ping -c "$count" "$gateway"
}

main() {
    if (( $# > 1 )); then
        echo "Error: unexpected argument: $2" >&2
        usage >&2
        return 2
    fi
    if (( $# == 1 )); then
        case "$1" in
            -h|--help)
                usage
                return 0
                ;;
            *)
                echo "Error: unexpected argument: $1" >&2
                usage >&2
                return 2
                ;;
        esac
    fi
    ping_gateway
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
