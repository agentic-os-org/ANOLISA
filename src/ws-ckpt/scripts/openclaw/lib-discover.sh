#!/bin/bash
# lib-discover.sh — Shared resource discovery helpers for install scripts.
# Usage: source "$(dirname "$0")/lib-discover.sh"

# find_cli DEFAULT_NAME STATE_DIR [OVERRIDE]
#   Return an executable path for use with env or timeout.
find_cli() {
    local name="${3:-$1}" state_dir="$2"
    local search_path="${PATH:+$PATH:}${HOME:+$HOME/.local/bin:}${state_dir%/}/bin:/usr/local/bin"
    local executable

    # Fallback directories always trail the inherited PATH. Parameter
    # expansion keeps an empty or unset PATH/HOME from adding "." or
    # aborting under set -u, and limits the extra directories to this lookup
    # so they cannot shadow utilities used for installation and cleanup.
    executable="$(PATH="$search_path" type -P -- "$name")" || return 1
    [ -f "$executable" ] && [ -x "$executable" ] || return 1
    printf '%s\n' "$executable"
}

# discover_dir REQUIRED_FILE... -- DIR...
#   Echoes the first directory containing every required file.
discover_dir() {
    local required_files=()
    while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
        required_files+=("$1")
        shift
    done
    [ "$#" -gt 0 ] || return 1
    shift

    local dir required_file
    for dir in "$@"; do
        [ -n "$dir" ] && [ -d "$dir" ] || continue
        for required_file in "${required_files[@]}"; do
            [ -f "$dir/$required_file" ] || continue 2
        done
        echo "$dir"
        return
    done
    return 1
}

# find_plugin_src COMPONENT
#   Searches plugin source paths in priority order for the given component
#   (e.g. "openclaw" or "hermes").
find_plugin_src() {
    local component="${1:?usage: find_plugin_src COMPONENT}"
    local candidates=()
    [ -n "${ANOLISA_TARGET_DIR:-}" ] && candidates+=("${ANOLISA_TARGET_DIR}/share/anolisa/plugins/ws-ckpt/${component}" "${ANOLISA_TARGET_DIR}/libexec/ws-ckpt/plugins/${component}")
    [ -n "${ANOLISA_PROJECT_ROOT:-}" ] && candidates+=("${ANOLISA_PROJECT_ROOT}/src/ws-ckpt/src/plugins/${component}")
    candidates+=("/usr/share/anolisa/plugins/ws-ckpt/${component}")
    candidates+=("/usr/local/share/anolisa/plugins/ws-ckpt/${component}")
    candidates+=("/usr/local/libexec/ws-ckpt/plugins/${component}" "/usr/libexec/ws-ckpt/plugins/${component}")
    [ -n "${HOME:-}" ] && candidates+=("${HOME}/.local/share/anolisa/plugins/ws-ckpt/${component}")
    case "$component" in
        openclaw)
            discover_dir package.json openclaw.plugin.json dist/src/index.js -- "${candidates[@]}"
            ;;
        hermes)
            discover_dir plugin.yaml __init__.py -- "${candidates[@]}"
            ;;
        *)
            return 1
            ;;
    esac
}

# find_skill_src
#   Searches skill source paths in priority order.
find_skill_src() {
    local candidates=()
    [ -n "${ANOLISA_TARGET_DIR:-}" ] && candidates+=("${ANOLISA_TARGET_DIR}/share/anolisa/skills/ws-ckpt" "${ANOLISA_TARGET_DIR}/share/ws-ckpt/skills")
    [ -n "${ANOLISA_PROJECT_ROOT:-}" ] && candidates+=("${ANOLISA_PROJECT_ROOT}/src/ws-ckpt/src/skills/ws-ckpt")
    candidates+=("/usr/share/anolisa/skills/ws-ckpt")
    candidates+=("/usr/local/share/anolisa/skills/ws-ckpt")
    candidates+=("/usr/local/share/ws-ckpt/skills" "/usr/share/ws-ckpt/skills")
    [ -n "${HOME:-}" ] && candidates+=("${HOME}/.local/share/anolisa/skills/ws-ckpt")
    discover_dir SKILL.md -- "${candidates[@]}"
}

# print_search_error
#   Prints a standard error message listing all searched paths.
print_search_error() {
    echo "ERROR: no plugin or skill source found. Searched paths:"
    echo "  - \${ANOLISA_TARGET_DIR}/share/anolisa/... (ANOLISA_TARGET_DIR=${ANOLISA_TARGET_DIR:-<unset>})"
    echo "  - /usr/share/anolisa/..."
    echo "  - /usr/local/share/anolisa/..."
    echo "  - /usr/local/libexec/ws-ckpt/plugins and /usr/local/share/ws-ckpt/skills"
    echo "  - /usr/libexec/ws-ckpt/plugins and /usr/share/ws-ckpt/skills"
    echo "  - ~/.local/share/anolisa/..."
    echo "  - \${ANOLISA_PROJECT_ROOT}/src/ws-ckpt/src/... (ANOLISA_PROJECT_ROOT=${ANOLISA_PROJECT_ROOT:-<unset>})"
    echo "Please install ws-ckpt or set ANOLISA_TARGET_DIR to staged output."
}
