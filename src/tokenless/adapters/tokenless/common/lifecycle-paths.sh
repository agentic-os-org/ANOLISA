#!/usr/bin/env bash
# Shared path handling for adapter lifecycle scripts.

tokenless_absolute_path() {
    # Keep absolute release aliases live when their targets change.
    if [[ "$1" = /* ]]; then
        # Only remove redundant separators and dots. A symlink before
        # ".." must still be followed by the filesystem.
        local path="$1"
        while [[ "$path" == *//* || "$path" == */./* ]]; do
            path="${path//\/\//\/}"
            path="${path//\/.\//\/}"
        done
        printf '%s\n' "$path"
        return 0
    fi
    local directory
    # Follow symlinks before processing .., just as opening the file would.
    directory="$(CDPATH='' cd -P -- "$(dirname -- "$1")" 2>/dev/null && pwd -P)" || return 1
    printf '%s/%s\n' "${directory%/}" "$(basename -- "$1")"
}

tokenless_link_points_to() {
    [ -L "$1" ] && [ "$1" -ef "$2" ]
}
