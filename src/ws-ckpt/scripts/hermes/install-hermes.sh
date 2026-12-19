#!/bin/bash

set -euo pipefail

# shellcheck source=lib-discover.sh
source "$(dirname "$0")/lib-discover.sh"

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
HERMES_BIN="${HERMES_BIN:-}"
HERMES_SKILLS_DIR="${HERMES_SKILLS_DIR:-${HERMES_HOME%/}/skills}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"
PLUGIN_DST="${HERMES_HOME%/}/plugins/ws-ckpt"
PLUGIN_BACKUP_ROOT="${HERMES_HOME%/}/plugins-backups"
SKILL_DST="${HERMES_SKILLS_DIR%/}/ws-ckpt"

choose_dry_run_backup_slot() {
    local base="$1"
    local candidate="$base"
    local suffix=1
    while [ -e "$candidate" ] || [ -L "$candidate" ]; do
        candidate="${base}.${suffix}"
        suffix=$((suffix + 1))
    done
    printf '%s\n' "$candidate"
}

reserve_backup_slot() {
    local base="$1"
    local candidate="$base"
    local suffix=1
    while true; do
        if mkdir "$candidate" 2>/dev/null; then
            printf '%s\n' "$candidate"
            return 0
        fi
        if [ ! -e "$candidate" ] && [ ! -L "$candidate" ]; then
            # Surface the real OS error (e.g. permission denied or ENOSPC).
            local rc=0
            mkdir "$candidate" || rc=$?
            if [ "$rc" -eq 0 ]; then
                printf '%s\n' "$candidate"
                return 0
            fi
            return "$rc"
        fi
        candidate="${base}.${suffix}"
        suffix=$((suffix + 1))
    done
}

if [ -z "$HERMES_BIN" ]; then
    HERMES_BIN="$(PATH="${PATH:+$PATH:}${HOME:+$HOME/.local/bin:}${HERMES_HOME%/}/bin:/usr/local/bin" command -v hermes 2>/dev/null || true)"
fi

# 1. Try plugin install (preferred)
if PLUGIN_SRC=$(find_plugin_src hermes); then
    src_real="$(CDPATH="" cd -P -- "$PLUGIN_SRC" && pwd -P)"
    if src_logical="$(CDPATH="" cd -L -- "$PLUGIN_SRC" 2>/dev/null && pwd -L)" \
        && [ "$(CDPATH="" cd -P -- "$src_logical" 2>/dev/null && pwd -P)" = "$src_real" ]; then
        PLUGIN_SRC="$src_logical"
    else
        PLUGIN_SRC="$src_real"
    fi
    backup_existing_dst=0
    same_plugin_dir=0
    if [ -d "$PLUGIN_DST" ]; then
        dst_real="$(CDPATH="" cd -P -- "$PLUGIN_DST" && pwd -P)"
        if [ "$src_real" = "$dst_real" ]; then
            same_plugin_dir=1
        elif [ ! -L "$PLUGIN_DST" ] && [[ "$src_real" == "${dst_real%/}"/* ]]; then
            echo "ERROR: plugin source '$PLUGIN_SRC' is inside destination directory '$PLUGIN_DST'; refusing to replace destination." >&2
            exit 1
        else
            backup_existing_dst=1
        fi
    elif [ -e "$PLUGIN_DST" ] || [ -L "$PLUGIN_DST" ]; then
        backup_existing_dst=1
    fi

    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: mkdir -p $(dirname "$PLUGIN_DST")"
        backup_dst=""
        if [ "$backup_existing_dst" = "1" ]; then
            backup_stamp="$(date +%Y%m%d-%H%M%S)"
            backup_slot="$(choose_dry_run_backup_slot "${PLUGIN_BACKUP_ROOT}/ws-ckpt.backup.${backup_stamp}")"
            backup_dst="${backup_slot}/ws-ckpt"
            echo "DRY-RUN: mkdir -p $backup_slot"
            echo "DRY-RUN: mv $PLUGIN_DST $backup_dst"
        fi
        if [ "$same_plugin_dir" = "1" ]; then
            echo "DRY-RUN: plugin already in place at $PLUGIN_DST"
        else
            echo "DRY-RUN: ln -sfn $PLUGIN_SRC $PLUGIN_DST"
        fi
        if [ -n "$backup_dst" ]; then
            echo "DRY-RUN: preserve existing ws-ckpt path at $backup_dst (automatic rollback on link failure)"
        fi
        if [ -n "$HERMES_BIN" ] && [ -f "$HERMES_BIN" ] && [ -x "$HERMES_BIN" ]; then
            echo "DRY-RUN: HERMES_HOME=${HERMES_HOME%/} timeout --kill-after=5s 30s $HERMES_BIN plugins enable ws-ckpt"
        else
            echo "DRY-RUN: hermes CLI not found; plugin would need manual enable"
        fi
        exit 0
    fi
    mkdir -p "$(dirname "$PLUGIN_DST")"
    backup_slot=""
    backup_dst=""
    backup_root_existed=0
    if [ "$backup_existing_dst" = "1" ]; then
        if [ -d "$PLUGIN_BACKUP_ROOT" ]; then
            backup_root_existed=1
        fi
        mkdir -p "$PLUGIN_BACKUP_ROOT"
        backup_stamp="$(date +%Y%m%d-%H%M%S)"
        slot_rc=0
        backup_slot="$(reserve_backup_slot "${PLUGIN_BACKUP_ROOT}/ws-ckpt.backup.${backup_stamp}")" || slot_rc=$?
        if [ "$slot_rc" -ne 0 ]; then
            if [ "$backup_root_existed" = "0" ]; then
                rmdir "$PLUGIN_BACKUP_ROOT" 2>/dev/null || true
            fi
            exit "$slot_rc"
        fi
        backup_dst="${backup_slot}/ws-ckpt"
        echo "Backing up existing ws-ckpt path to: $backup_dst"
        mv_rc=0
        mv "$PLUGIN_DST" "$backup_dst" || mv_rc=$?
        if [ "$mv_rc" -ne 0 ]; then
            rmdir "$backup_slot" 2>/dev/null || true
            if [ "$backup_root_existed" = "0" ]; then
                rmdir "$PLUGIN_BACKUP_ROOT" 2>/dev/null || true
            fi
            echo "ERROR: failed to move existing '$PLUGIN_DST' to backup '$backup_dst' (exit $mv_rc); refusing to replace destination." >&2
            exit "$mv_rc"
        fi
        echo "Preserved existing ws-ckpt path at: $backup_dst"
    fi
    if [ "$same_plugin_dir" != "1" ]; then
        ln_rc=0
        ln -sfn "$PLUGIN_SRC" "$PLUGIN_DST" || ln_rc=$?
        if [ "$ln_rc" -ne 0 ]; then
            if [ -n "$backup_dst" ]; then
                if [ -L "$PLUGIN_DST" ]; then
                    rm -f "$PLUGIN_DST"
                fi
                if [ ! -e "$PLUGIN_DST" ] && [ ! -L "$PLUGIN_DST" ] && mv "$backup_dst" "$PLUGIN_DST"; then
                    rmdir "$backup_slot" 2>/dev/null || true
                    if [ "$backup_root_existed" = "0" ]; then
                        rmdir "$PLUGIN_BACKUP_ROOT" 2>/dev/null || true
                    fi
                    echo "ERROR: failed to create plugin symlink '$PLUGIN_DST' -> '$PLUGIN_SRC' (exit $ln_rc); restored original path '$PLUGIN_DST'." >&2
                else
                    echo "ERROR: failed to create plugin symlink '$PLUGIN_DST' -> '$PLUGIN_SRC' (exit $ln_rc) and could not restore original path; backup preserved at: $backup_dst" >&2
                fi
            fi
            exit "$ln_rc"
        fi
    fi
    if [ -n "$HERMES_BIN" ] && [ -f "$HERMES_BIN" ] && [ -x "$HERMES_BIN" ]; then
        # Gateway reload can stall; bound even a CLI that ignores SIGTERM.
        HERMES_HOME="${HERMES_HOME%/}" timeout --kill-after=5s 30s "$HERMES_BIN" plugins enable ws-ckpt || {
            echo "Warning: hermes plugins enable failed or timed out; enable ws-ckpt manually." >&2
        }
    else
        echo "hermes CLI not found; add 'ws-ckpt' to plugins.enabled in ${HERMES_HOME%/}/config.yaml."
    fi
    if [ "$same_plugin_dir" = "1" ]; then
        echo "hermes ws-ckpt plugin already in place: $PLUGIN_DST"
    else
        echo "hermes ws-ckpt plugin linked: $PLUGIN_DST -> $PLUGIN_SRC"
    fi
    exit 0
fi

# 2. Fallback to skill install
if SKILL_SRC=$(find_skill_src); then
    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: mkdir -p $SKILL_DST"
        echo "DRY-RUN: cp -pr $SKILL_SRC/. $SKILL_DST/"
        exit 0
    fi
    mkdir -p "$SKILL_DST"
    cp -pr "$SKILL_SRC"/. "$SKILL_DST/"
    echo "skill installed to $SKILL_DST (from $SKILL_SRC)"
else
    print_search_error
    exit 1
fi
