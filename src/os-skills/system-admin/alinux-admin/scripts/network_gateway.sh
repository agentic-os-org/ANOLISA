#!/bin/bash
# network_gateway.sh - Probe the first IPv4 default gateway without multi-route expansion.
set -euo pipefail

PING_COUNT="${PING_COUNT:-4}"

usage() {
    printf '%s\n' \
        'Usage: ./network_gateway.sh [-h|--help]' \
        '' \
        'Print the first IPv4 default gateway from `ip route show default` and ping it.' \
        'Set PING_COUNT to a positive integer up to 2147483647 to change the ping count (default: 4).'
}

# ping parses -c as a C int; larger counts overflow or are rejected by ping.
MAX_PING_COUNT=2147483647

is_valid_ping_count() {
    local value="$1"
    local LC_ALL=C
    [[ "$value" =~ ^[1-9][0-9]*$ ]] || return 1
    # Reject counts that overflow a C int before the route lookup or ping.
    if [ "${#value}" -gt 10 ]; then
        return 1
    fi
    (( 10#$value <= MAX_PING_COUNT ))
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
    local candidates gateway rc
    # Drain one route dump before choosing a gateway. A second lookup could
    # see different routes, and partial output from a failed ip is unusable.
    candidates="$(ip route show default | awk '
        /^default via / { print $3 }
        /^default nhid [0-9]+ via / { print $5 }
    ')" || {
        rc=$?
        printf 'Error: default route lookup failed (status %d)\n' "$rc" >&2
        return "$rc"
    }
    while IFS= read -r gateway; do
        if is_ipv4 "$gateway"; then
            printf '%s\n' "$gateway"
            return 0
        fi
    done <<< "$candidates"
    echo "Error: no IPv4 default gateway found" >&2
    return 1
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
        printf 'Error: unexpected argument: %s\n' "$2" >&2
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
                printf 'Error: unexpected argument: %s\n' "$1" >&2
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
