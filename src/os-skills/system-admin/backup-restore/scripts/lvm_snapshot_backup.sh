#!/bin/bash
# lvm_snapshot_backup.sh - Back up an LVM logical volume through a read-only snapshot.
set -euo pipefail

SNAPSHOT_NAME="${SNAPSHOT_NAME:-root_snap}"
SNAPSHOT_SIZE="${SNAPSHOT_SIZE:-5G}"
SOURCE_LV="${SOURCE_LV:-/dev/aliyun_vg/root}"
SNAPSHOT_LV="${SNAPSHOT_LV:-/dev/aliyun_vg/${SNAPSHOT_NAME}}"
MOUNT_POINT="${MOUNT_POINT:-/mnt/snap}"
BACKUP_DIR="${BACKUP_DIR:-/backups/system}"
BACKUP_PREFIX="${BACKUP_PREFIX:-system_snap}"
SUDO="${SUDO-sudo}"
SNAPSHOT_CREATED=0
MOUNTED=0

usage() {
    printf '%s\n' \
        'Usage: ./lvm_snapshot_backup.sh [-h|--help]' \
        '' \
        'Create a read-only LVM snapshot, archive it with tar, and always clean up' \
        'the mount and snapshot. The failing command status is preserved.'
}

snapshot_mount_opts() {
    local fstype
    fstype="$($SUDO blkid -o value -s TYPE "$SNAPSHOT_LV")"
    if [ "$fstype" = "xfs" ]; then
        printf 'ro,nouuid\n'
    else
        printf 'ro\n'
    fi
}

cleanup_snapshot() {
    local rc=$?
    local umount_rc=0
    local remove_rc=0
    trap - EXIT
    set +e
    if [ "$MOUNTED" -eq 1 ]; then
        $SUDO umount "$MOUNT_POINT"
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
    local timestamp backup_file mount_opts
    timestamp="$(date +%Y%m%d_%H%M%S)"
    backup_file="${BACKUP_DIR}/${BACKUP_PREFIX}_${timestamp}.tar.gz"
    $SUDO mkdir -p "$BACKUP_DIR"
    $SUDO lvcreate -L "$SNAPSHOT_SIZE" -s -n "$SNAPSHOT_NAME" "$SOURCE_LV"
    SNAPSHOT_CREATED=1
    mount_opts="$(snapshot_mount_opts)"
    $SUDO mkdir -p "$MOUNT_POINT"
    $SUDO mount -o "$mount_opts" "$SNAPSHOT_LV" "$MOUNT_POINT"
    MOUNTED=1
    $SUDO tar -czf "$backup_file" \
        --exclude="${MOUNT_POINT}/proc" \
        --exclude="${MOUNT_POINT}/sys" \
        -C "$MOUNT_POINT" .
    printf '%s\n' "$backup_file"
}

main() {
    case "${1:-}" in
        -h|--help)
            usage
            return 0
            ;;
        "")
            ;;
        *)
            echo "Error: unexpected argument: $1" >&2
            usage >&2
            return 2
            ;;
    esac
    trap cleanup_snapshot EXIT
    run_backup
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
