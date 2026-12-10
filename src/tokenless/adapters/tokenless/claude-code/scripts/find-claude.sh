#!/usr/bin/env bash
# Shared Claude Code CLI lookup for tokenless claude-code adapter scripts.
# Preserves explicit CLAUDE_BIN overrides and existing PATH priority; only falls
# back to standard Darwin Homebrew locations when default `claude` lookup fails.

resolve_claude_bin() {
    local requested="${1:-${CLAUDE_BIN:-}}"
    local resolved=""

    if [ -n "$requested" ]; then
        resolved="$(command -v "$requested" 2>/dev/null || true)"
        if [ -n "$resolved" ] && [ -x "$resolved" ] && [ ! -d "$resolved" ]; then
            printf '%s\n' "$resolved"
            return 0
        fi
        if [ "$requested" != "claude" ]; then
            return 1
        fi
    else
        resolved="$(command -v claude 2>/dev/null || true)"
        if [ -n "$resolved" ] && [ -x "$resolved" ] && [ ! -d "$resolved" ]; then
            printf '%s\n' "$resolved"
            return 0
        fi
    fi

    if [ "$(uname -s 2>/dev/null || true)" = "Darwin" ]; then
        local brew_dirs="${TOKENLESS_HOMEBREW_DIRS-/opt/homebrew/bin:/usr/local/bin}"
        local old_ifs="$IFS"
        local dir=""
        local candidate=""
        IFS=':'
        for dir in $brew_dirs; do
            if [ -z "$dir" ]; then
                continue
            fi
            candidate="${dir%/}/claude"
            if [ -x "$candidate" ] && [ ! -d "$candidate" ]; then
                IFS="$old_ifs"
                printf '%s\n' "$candidate"
                return 0
            fi
        done
        IFS="$old_ifs"
    fi

    return 1
}
