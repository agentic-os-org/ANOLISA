#!/bin/bash
# lvm_snapshot_backup.sh - Back up an LVM logical volume through a read-only snapshot.
set -euo pipefail

SNAPSHOT_NAME="${SNAPSHOT_NAME:-root_snap}"
SNAPSHOT_SIZE="${SNAPSHOT_SIZE:-5G}"
SOURCE_LV="${SOURCE_LV:-/dev/aliyun_vg/root}"
SNAPSHOT_LV="${SNAPSHOT_LV:-}"
MOUNT_POINT="${MOUNT_POINT:-/mnt/snap}"
BACKUP_DIR="${BACKUP_DIR:-/backups/system}"
BACKUP_PREFIX="${BACKUP_PREFIX:-system_snap}"
SUDO="${SUDO-sudo}"
SNAPSHOT_CREATED=0
MOUNTED=0
SETUP_IN_PROGRESS=0
PENDING_SIGNAL=""
TMP_BACKUP=""
TAR_PID=""

usage() {
    printf '%s\n' \
        'Usage: ./lvm_snapshot_backup.sh [-h|--help]' \
        '' \
        'Run without arguments to back up. Use -h or --help alone to show this help.' \
    'Review and clear TAR_OPTIONS for this backup before running.' \
        'Create a read-only LVM snapshot, archive it with tar, and always clean up' \
        'the mount and snapshot on exit or HUP/INT/TERM. Failure and signal statuses are preserved.'
}

derive_snapshot_lv() {
    local source="${SOURCE_LV:-}" name="${SNAPSHOT_NAME:-}" spec="" vg lv rest vg_dm lv_dm sep_count token
    if [ -n "${SNAPSHOT_LV:-}" ]; then
        return 0
    fi
    if [ -z "$name" ] || [[ "$name" == */* ]] || [ "$name" = "." ] || [ "$name" = ".." ]; then
        echo "Error: invalid SNAPSHOT_NAME '$name'; cannot derive SNAPSHOT_LV" >&2
        return 2
    fi
    case "$source" in
        /dev/mapper/*)
            rest="${source#/dev/mapper/}"
            if [ -n "$rest" ] && [[ "$rest" != */* ]]; then
                vg_dm=""
                lv_dm=""
                sep_count=0
                while [ -n "$rest" ]; do
                    if [[ "$rest" == --* ]]; then
                        token="--"
                        rest="${rest:2}"
                    elif [[ "$rest" == -* ]]; then
                        sep_count=$((sep_count + 1))
                        rest="${rest:1}"
                        continue
                    else
                        token="${rest:0:1}"
                        rest="${rest:1}"
                    fi
                    if [ "$sep_count" -eq 0 ]; then
                        vg_dm="${vg_dm}${token}"
                    else
                        lv_dm="${lv_dm}${token}"
                    fi
                done
                if [ "$sep_count" -eq 1 ] && [ -n "$vg_dm" ] && [ -n "$lv_dm" ] \
                    && [ "$vg_dm" != "." ] && [ "$vg_dm" != ".." ] \
                    && [ "$lv_dm" != "." ] && [ "$lv_dm" != ".." ]; then
                    SNAPSHOT_LV="/dev/mapper/${vg_dm}-${name//-/--}"
                    return 0
                fi
            fi
            ;;
        /dev/*) spec="${source#/dev/}" ;;
        /*) ;;
        */*) spec="$source" ;;
    esac
    if [[ "$spec" == */* ]]; then
        vg="${spec%%/*}"
        lv="${spec#*/}"
        if [ -n "$vg" ] && [ -n "$lv" ] && [[ "$lv" != */* ]] \
            && [ "$vg" != "." ] && [ "$vg" != ".." ] \
            && [ "$lv" != "." ] && [ "$lv" != ".." ]; then
            SNAPSHOT_LV="/dev/${vg}/${name}"
            return 0
        fi
    fi
    echo "Error: cannot derive SNAPSHOT_LV from SOURCE_LV '$source'; set SNAPSHOT_LV explicitly" >&2
    return 2
}

snapshot_mount_opts() {
    local fstype rc
    # Bash can clear errexit inside the caller's command substitution.
    fstype="$($SUDO blkid -o value -s TYPE "$SNAPSHOT_LV")" || {
        rc=$?
        printf 'Error: blkid failed for %s (exit %s)\n' "$SNAPSHOT_LV" "$rc" >&2
        return "$rc"
    }
    if [[ -z "${fstype//[[:space:]]/}" ]]; then
        printf 'Error: blkid returned no filesystem type for %s\n' "$SNAPSHOT_LV" >&2
        return 1
    fi
    if [ "$fstype" = "xfs" ]; then
        printf 'ro,nouuid\n'
    else
        printf 'ro\n'
    fi
}

signal_tar_group() {
    # Only address the private job started below, never the caller's group.
    if [ -n "$SUDO" ]; then
        $SUDO kill "-$1" -- "-$TAR_PID" 2>/dev/null && return 0
    fi
    kill "-$1" -- "-$TAR_PID" 2>/dev/null
}

stop_active_tar() {
    local attempt
    if [ -n "$TAR_PID" ]; then
        # A compressor may outlive tar and keep the snapshot busy. Allow a
        # short grace period even if the group leader has already exited.
        signal_tar_group TERM || true
        for ((attempt = 0; attempt < 20; attempt++)); do
            signal_tar_group 0 || break
            sleep 0.05
        done
        if ((attempt == 20)); then
            signal_tar_group KILL || true
        fi
        wait "$TAR_PID" 2>/dev/null || true
        TAR_PID=""
    fi
}

handle_signal() {
    local rc="$1"
    trap '' HUP INT TERM
    # Bash may run the trap after lvcreate or mount returns, before the
    # next assignment tells cleanup which resources we acquired.
    if [ "$SETUP_IN_PROGRESS" -eq 1 ]; then
        PENDING_SIGNAL="$rc"
        return
    fi
    exit "$rc"
}

finish_setup_step() {
    SETUP_IN_PROGRESS=0
    if [ -n "$PENDING_SIGNAL" ]; then
        exit "$PENDING_SIGNAL"
    fi
}

cleanup_snapshot() {
    # A failed setup command can reach EXIT directly through errexit.
    local rc=${PENDING_SIGNAL:-$?}
    local umount_rc=0
    local remove_rc=0
    trap - EXIT
    trap '' HUP INT TERM
    set +e
    stop_active_tar
    if [ -n "$TMP_BACKUP" ]; then
        $SUDO rm -f -- "$TMP_BACKUP"
        TMP_BACKUP=""
    fi
    if [ "$MOUNTED" -eq 1 ]; then
        $SUDO umount -- "$MOUNT_POINT"
        umount_rc=$?
        if [ "$umount_rc" -ne 0 ]; then
            echo "umount failed; keeping snapshot $SNAPSHOT_LV" >&2
            if [ "$rc" -eq 0 ]; then
                rc=$umount_rc
            fi
        fi
    fi
    if [ "$SNAPSHOT_CREATED" -eq 1 ] && [ "$umount_rc" -eq 0 ]; then
        $SUDO lvremove -f "$SNAPSHOT_LV"
        remove_rc=$?
        if [ "$remove_rc" -ne 0 ]; then
            echo "lvremove failed; snapshot remains at $SNAPSHOT_LV" >&2
            if [ "$rc" -eq 0 ]; then
                rc=$remove_rc
            fi
        fi
    fi
    exit "$rc"
}

run_backup() {
    local timestamp backup_file mount_opts tar_rc
    derive_snapshot_lv
    timestamp="$(date +%Y%m%d_%H%M%S)"
    backup_file="${BACKUP_DIR}/${BACKUP_PREFIX}_${timestamp}.tar.gz"
    $SUDO mkdir -p -- "$BACKUP_DIR"
    SETUP_IN_PROGRESS=1
    $SUDO lvcreate -L "$SNAPSHOT_SIZE" -s -n "$SNAPSHOT_NAME" "$SOURCE_LV"
    SNAPSHOT_CREATED=1
    finish_setup_step
    mount_opts="$(snapshot_mount_opts)"
    $SUDO mkdir -p -- "$MOUNT_POINT"
    SETUP_IN_PROGRESS=1
    $SUDO mount -o "$mount_opts" -- "$SNAPSHOT_LV" "$MOUNT_POINT"
    MOUNTED=1
    finish_setup_step
    # Stage into a private temporary file so a failed tar never publishes a
    # partial archive at the final path. Run tar asynchronously and wait so
    # HUP/INT/TERM traps fire immediately instead of blocking until tar ends.
    TMP_BACKUP="$($SUDO mktemp -- "${BACKUP_DIR}/.${BACKUP_PREFIX}_${timestamp}.XXXXXX")"
    # Bash gives the asynchronous job its own process group before exec.
    # Defer traps until we have recorded the leader, as for snapshot setup.
    SETUP_IN_PROGRESS=1
    set -m
    $SUDO tar -czf "$TMP_BACKUP" \
        --acls --xattrs --xattrs-include='user.*' \
        --exclude='./proc/*' \
        --exclude='./sys/*' \
        -C "$MOUNT_POINT" . &
    TAR_PID=$!
    set +m
    finish_setup_step
    tar_rc=0
    wait "$TAR_PID" || tar_rc=$?
    TAR_PID=""
    if [ "$tar_rc" -ne 0 ]; then
        return "$tar_rc"
    fi
    # Publish without replacing an existing archive; a same-second retry
    # must not overwrite the previous backup.
    $SUDO ln -T -- "$TMP_BACKUP" "$backup_file"
    $SUDO rm -f -- "$TMP_BACKUP"
    TMP_BACKUP=""
    printf '%s\n' "$backup_file"
}

main() {
    if [[ ${1-} == -h || ${1-} == --help ]]; then
        shift
        if (( $# == 0 )); then
            usage
            return 0
        fi
    fi
    # An explicit empty argument must not start a backup.
    if (( $# > 0 )); then
        printf 'Error: unexpected argument: %q\n' "$1" >&2
        usage >&2
        return 2
    fi
    # An inherited exclusion can leave a readable but incomplete snapshot.
    if [[ -n "${TAR_OPTIONS:-}" ]]; then
        echo "Review TAR_OPTIONS and clear it for this backup before retrying." >&2
        return 2
    fi
    trap cleanup_snapshot EXIT
    trap 'handle_signal 129' HUP
    trap 'handle_signal 130' INT
    trap 'handle_signal 143' TERM
    run_backup
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
