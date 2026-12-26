#!/bin/bash
# workspace_backup.sh - Archive a workspace and prune old archives only after verification.
set -euo pipefail

SOURCE="${SOURCE:-/path/to/project}"
DEST="${DEST:-/backups/workspace}"
KEEP_DAYS="${KEEP_DAYS:-14}"
BACKUP_PREFIX="${BACKUP_PREFIX:-workspace}"

usage() {
    printf '%s\n' \
        'Usage: ./workspace_backup.sh [-h|--help]' \
        '' \
        'Archive SOURCE into DEST, verify the new archive, and only then prune' \
        'archives older than KEEP_DAYS. Any failure exits non-zero before pruning.'
}

check_space() {
    local avail_kb source_kb
    avail_kb="$(df --output=avail "$DEST" | tail -1)"
    source_kb="$(du -sk "$SOURCE" | cut -f1)"
    if [ "$avail_kb" -lt "$((source_kb * 2))" ]; then
        echo "[WARN] 目标空间可能不足：可用 $((avail_kb / 1024))MB，源数据 $((source_kb / 1024))MB" >&2
    fi
}

verify_archive() {
    local archive="$1"
    local rc=0
    if [ ! -f "$archive" ] || [ ! -s "$archive" ]; then
        echo "[FAIL] 备份文件不存在或为空：$archive" >&2
        return 1
    fi
    tar -tzf "$archive" > /dev/null || rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "[FAIL] 归档校验失败：$archive" >&2
        return "$rc"
    fi
}

prune_old_backups() {
    find "$DEST" -name "${BACKUP_PREFIX}_*.tar.gz" -mtime +"$KEEP_DAYS" -delete
    echo "已清理 ${KEEP_DAYS} 天前的旧备份"
}

run_backup() {
    local timestamp backup_file
    mkdir -p "$DEST"
    timestamp="$(date +%Y%m%d_%H%M%S)"
    backup_file="${DEST}/${BACKUP_PREFIX}_${timestamp}.tar.gz"
    check_space
    tar -czf "$backup_file" \
        --exclude='node_modules' \
        --exclude='__pycache__' \
        --exclude='*.log' \
        -C "$(dirname "$SOURCE")" "$(basename "$SOURCE")"
    verify_archive "$backup_file"
    echo "[OK] 备份成功：$backup_file ($(du -sh "$backup_file" | cut -f1))"
    prune_old_backups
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
    trap 'rc=$?; echo "[FAIL] 备份在第 $LINENO 行失败" >&2; exit "$rc"' ERR
    run_backup
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
