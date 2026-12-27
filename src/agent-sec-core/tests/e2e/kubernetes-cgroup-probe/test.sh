#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

if [[ ${1:-} == inside ]]; then
    shift
    driver=$1 pod_uid=$2 observer=$3 target=$4 hierarchy=$5 id=$6
    read -r visible_pid _ < /proc/self/stat
    [[ $visible_pid == 1 ]]
    [[ $$ == 1 && /proc/self/ns/pid -ef /proc/1/ns/pid ]]
    [[ $(awk '/^CapEff:/ {print $2}' /proc/self/status) == 000000c000000000 ]]
    [[ $(awk '/^NoNewPrivs:/ {print $2}' /proc/self/status) == 1 ]]
    level=$("$driver" "$pod_uid" "$observer" "$target" "$hierarchy" "$id")
    [[ $level =~ ^[0-9]+$ && $level -ge 2 && $level -lt 4096 ]]

    coproc NOISE { exec "$driver" noise; }
    noise=$NOISE_PID
    trap 'kill "$noise" 2>/dev/null || true; wait "$noise" || true' EXIT
    read -r ready <&"${NOISE[0]}"
    [[ $ready == ready ]]
    missing=$(printf '%064d' 3)
    for ((i=0; i<256; i++)); do
        printf '%s\n%s\n' "$target" "$missing"
    done | /usr/libexec/agent-sec/kubernetes-memory-cgroup "$pod_uid" "$observer" |
        awk -v expected="$hierarchy $id $level" '
            $0 != (NR % 2 ? expected : "target unavailable") {
                print "Unexpected response", NR, $0 > "/dev/stderr"; exit 1
            }
            END { if (NR != 512) exit 1 }'
    kill -0 "$noise"
    exit 0
fi

here=$(cd "$(dirname "$0")" && pwd)
src="$here/../../../v2/apps/asc-daemon/cgroup"
tmp=$(mktemp -d /tmp/kubernetes-cgroup-probe.XXXXXX)
trap 'rm -rf "$tmp" || true' EXIT
cp "$here/test.sh" "$tmp/test.sh"
flags=(-O2 -Wall -Wextra -Werror -I"$src")
gcc "${flags[@]}" "$here/reset.c" -o "$tmp/reset"
"$tmp/reset"
gcc "${flags[@]}" "$here/isolation.c" -pthread -o "$tmp/isolation" $(pkg-config --libs libbpf)

# The visible mount may start below the hierarchy root.
hierarchy=v1_memory
root=$(awk '$3=="cgroup" && $4 ~ /(^|,)memory(,|$)/ {print $2; exit}' /proc/mounts)
if [[ -z $root ]]; then
    hierarchy=v2_unified
    root=$(awk '$3=="cgroup2" {print $2; exit}' /proc/mounts)
    original=$(awk -F: '$1=="0" {print $3}' /proc/self/cgroup)
else
    original=$(awk -F: '$2 ~ /(^|,)memory(,|$)/ {print $3; exit}' /proc/self/cgroup)
fi
[[ -n $root && -n $original && -f "$root$original/cgroup.procs" ]]
pod_uid=$(cat /proc/sys/kernel/random/uuid)
observer=$(printf '%064d' 1)
target=$(printf '%064d' 2)
pod="$root/pod$pod_uid"
mkdir "$pod"
cleanup() {
    local status=$?
    echo "$$" 2>/dev/null > "$root$original/cgroup.procs" || true
    for d in "$pod/$observer" "$pod/$target" "$pod"; do
        if [[ -d $d ]]; then rmdir "$d" 2>/dev/null || true; fi
    done
    rm -rf "$tmp" || true
    return "$status"
}
trap cleanup EXIT
mkdir "$pod/$observer" "$pod/$target"
id=$(stat -c %i "$pod/$target")
echo "$$" > "$pod/$observer/cgroup.procs"
ulimit -l unlimited
(
    cd "$tmp"
    exec unshare --pid --fork --mount-proc --kill-child \
        "$tmp/isolation" limit \
        bash "$tmp/test.sh" inside "$tmp/isolation" "$pod_uid" "$observer" "$target" "$hierarchy" "$id"
)
