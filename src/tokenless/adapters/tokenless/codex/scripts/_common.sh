#!/usr/bin/env bash
# _common.sh — Shared helpers for codex adapter scripts.
# Source this file from install.sh and uninstall.sh.

USER_HOME="${HOME:-}"
case "$USER_HOME" in
    /*) ;;
    *) USER_HOME="" ;;
esac

# Accept only an absolute path; anything else is treated as unset.
#
# Every root this adapter derives a destructive path from (`rm -f`, `rm -rf`)
# goes through here: a relative override must never resolve into the caller's
# working directory. Callers that must reject a relative override instead of
# ignoring it check the raw value themselves.
abs_or_empty() {
    case "${1:-}" in
        /*) printf '%s' "$1" ;;
        *) printf '' ;;
    esac
}

# Resolve the codex CLI binary.
resolve_codex() {
    # An explicit CODEX_BIN is authoritative. Silently substituting some other
    # codex found on the system would deregister against a different installation
    # than the one the caller pinned, so an unusable pin resolves to "not found"
    # and the caller fails closed instead of guessing.
    if [[ -n "${CODEX_BIN:-}" ]]; then
        if command -v "$CODEX_BIN" &>/dev/null; then
            echo "$CODEX_BIN"
        else
            echo ""
        fi
        return
    fi
    for candidate in codex /usr/local/bin/codex /usr/bin/codex; do
        if command -v "$candidate" &>/dev/null; then
            echo "$candidate"
            return
        fi
    done
    if [[ -n "$USER_HOME" ]]; then
        local cand="$USER_HOME/.local/bin/codex"
        if [[ -x "$cand" ]]; then
            echo "$cand"
            return
        fi
    fi
    # Last resort: direct path check
    for candidate in /usr/local/bin/codex /usr/bin/codex; do
        if [[ -x "$candidate" ]]; then
            echo "$candidate"
            return
        fi
    done
    echo ""
}

# Use the same bytes for creation and integrity checks. Even a locally edited
# manifest with our marketplace name can contain unrelated plugins.
# Before changing the template (including whitespace), teach the compatibility
# check to recognize previously shipped bytes so upgrades remain possible.
codex_marketplace_manifest() {
    cat <<JSON
{
    "name": "${MARKETPLACE_NAME}",
    "interface": {
        "displayName": "ANOLISA Tokenless"
    },
    "plugins": [
        {
            "name": "tokenless",
            "source": {
                "source": "local",
                "path": "./tokenless"
            },
            "policy": {
                "installation": "AVAILABLE"
            },
            "category": "developer-tools"
        }
    ]
}
JSON
}

# Allow a fresh or partially created layout, but never adopt a different
# source tree or follow a redirected marketplace or manifest.
codex_marketplace_compatible() {
    local root="$1" source="$2" dir
    local link="$root/tokenless" manifest="$root/.agents/plugins/marketplace.json"
    for dir in "$root" "$root/.agents" "$root/.agents/plugins"; do
        [[ ! -L "$dir" && ( ! -e "$dir" || -d "$dir" ) ]] || return 1
    done
    if [[ -L "$link" || -e "$link" ]]; then
        # Compare the directories themselves. This also resolves relative
        # symlink targets against the link parent, not the caller's cwd.
        [[ -L "$link" && "$link" -ef "$source" ]] || return 1
    fi
    if [[ -L "$manifest" || -e "$manifest" ]]; then
        [[ ! -L "$manifest" && -f "$manifest" ]] || return 1
        codex_marketplace_manifest | cmp -s - "$manifest" || return 1
    fi
    # A stale marker must never authorize removing a replacement file.
    local owner="$root/.agents/plugins/.tokenless-manifest"
    if [[ -L "$owner" || -e "$owner" ]]; then
        [[ ! -L "$owner" && -f "$owner" && "$owner" -ef "$manifest" ]] || return 1
    fi
    return 0
}
