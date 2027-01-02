#!/bin/bash
# Hermes Agent Installer

set -e

# Staged temp paths are registered here so HUP/INT/TERM remove them on exit.
TMP_PATHS=(); staged=""
cleanup_temp_paths() {
    local status=$? path
    trap - EXIT
    trap '' HUP INT TERM
    for path in ${TMP_PATHS[@]+"${TMP_PATHS[@]}"} ${staged:+"$staged"}; do
        rm -rf -- "$path" 2>/dev/null || true
    done
    exit "$status"
}
trap cleanup_temp_paths EXIT
trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM

# Colors
RED=$'\033[0;31m'
GREEN=$'\033[0;32m'
YELLOW=$'\033[0;33m'
BLUE=$'\033[0;34m'
MAGENTA=$'\033[0;35m'
CYAN=$'\033[0;36m'
NC=$'\033[0m' # No Color
BOLD=$'\033[1m'

# Configuration
REPO_URL_SSH="git@gitcode.com:GitHub_Trending/he/hermes-agent.git"
REPO_URL_HTTPS="https://gitcode.com/GitHub_Trending/he/hermes-agent.git"
HERMES_HOME="${HERMES_HOME:-}"
INSTALL_DIR="${HERMES_INSTALL_DIR:-}"
PYTHON_VERSION="3.11"
NODE_VERSION="22"
NPM_REGISTRY="https://registry.npmmirror.com"

# Options
USE_VENV=true
RUN_SETUP=false
BRANCH="main"
INSTALL_MINIMAL=true   # Default: minimal install (no heavy extras like daytona/playwright/whatsapp)
SKIP_TOKENLESS=false

# Detect non-interactive mode (e.g. curl | bash)
# When stdin is not a terminal, read -p will fail with EOF,
# causing set -e to silently abort the entire script.
if [ -t 0 ]; then
    IS_INTERACTIVE=true
else
    IS_INTERACTIVE=false
fi

has_control_chars() {
    local value="$1"
    local LC_ALL=C
    [[ "$value" == *[$'\x01'-$'\x1f'$'\x7f']* ]] && return 0
    [[ "$value" == *$'\xc2'[$'\x80'-$'\x9f']* ]] && return 0
    # Raw single-byte 0x80-0x9F and other invalid UTF-8 are control bytes,
    # while continuation bytes of valid multibyte characters are not.
    local i=0 len=${#value} byte need=0 lo=0 hi=0 code
    while [ "$i" -lt "$len" ]; do
        byte="${value:i:1}"
        if [ "$need" -gt 0 ]; then
            case "$byte" in
                [$'\x80'-$'\xbf']) ;;
                *) return 0 ;;
            esac
            if [ "$lo" -gt 0 ] || [ "$hi" -gt 0 ]; then
                code=$(printf '%d' "'$byte")
                if [ "$code" -lt "$lo" ] || [ "$code" -gt "$hi" ]; then
                    return 0
                fi
                lo=0
                hi=0
            fi
            need=$((need - 1))
        else
            case "$byte" in
                [$'\x20'-$'\x7e']) ;;
                [$'\x80'-$'\xbf']) return 0 ;;
                [$'\xc2'-$'\xdf']) need=1 ;;
                $'\xe0') need=2; lo=160; hi=191 ;;
                [$'\xe1'-$'\xec'$'\xee'-$'\xef']) need=2 ;;
                $'\xed') need=2; lo=128; hi=159 ;;
                $'\xf0') need=3; lo=144; hi=191 ;;
                [$'\xf1'-$'\xf3']) need=3 ;;
                $'\xf4') need=3; lo=128; hi=143 ;;
                *) return 0 ;;
            esac
        fi
        i=$((i + 1))
    done
    [ "$need" -eq 0 ] && return 1
    return 0
}

validate_path_option() {
    local flag="$1"
    local value="$2"
    if has_control_chars "$value"; then
        echo "Error: $flag must not contain control characters" >&2
        exit 1
    fi
}

# Parse arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        --no-venv)
            USE_VENV=false
            shift
            ;;
        --skip-setup)
            RUN_SETUP=false
            shift
            ;;
        --with-setup)
            RUN_SETUP=true
            shift
            ;;
        --branch)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --branch requires a non-empty value" >&2
                exit 1
            fi
            validate_path_option "--branch" "$2"
            if [[ "$2" == -* ]]; then
                echo "Error: --branch must not start with '-'" >&2
                exit 1
            fi
            BRANCH="$2"
            shift 2
            ;;
        --dir)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --dir requires a non-empty value" >&2
                exit 1
            fi
            validate_path_option "--dir" "$2"
            INSTALL_DIR="$2"
            shift 2
            ;;
        --hermes-home)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --hermes-home requires a non-empty value" >&2
                exit 1
            fi
            validate_path_option "--hermes-home" "$2"
            HERMES_HOME="$2"
            shift 2
            ;;
        --full)
            INSTALL_MINIMAL=false
            shift
            ;;
        --skip-tokenless)
            SKIP_TOKENLESS=true
            shift
            ;;
        -h|--help)
            echo "Hermes Agent Installer"
            echo ""
            echo "Usage: install.sh [OPTIONS]"
            echo ""
            echo "Options:"
            echo "  --no-venv      Don't create virtual environment"
            echo "  --with-setup   Run interactive setup wizard after install"
            echo "  --skip-setup   Skip interactive setup wizard (default)"
            echo "  --full         Install all extras (daytona, playwright, whatsapp, etc.)"
            echo "                 Default: minimal install for faster setup"
            echo "  --skip-tokenless  Skip tokenless plugin auto-installation"
            echo "  --branch NAME  Git branch to install (default: main)"
            echo "  --dir PATH     Installation directory (default: ~/.hermes/hermes-agent)"
            echo "  --hermes-home PATH  Data directory (default: ~/.hermes, or \$HERMES_HOME)"
            echo "  -h, --help     Show this help"
            exit 0
            ;;
        *)
            echo "Unknown option: $1"
            exit 1
            ;;
    esac
done

path_resolves_to_root() {
    local value="$1" resolved part count=0
    local -a parts=() stack=()
    case "$value" in
        /*) ;;
        *) return 1 ;;
    esac
    if [ -d "$value" ]; then
        resolved="$(cd -P -- "$value" 2>/dev/null && pwd -P)" || resolved=""
        if [ -n "$resolved" ]; then
            while [ "${resolved#//}" != "$resolved" ]; do
                resolved="${resolved#/}"
            done
            [ "$resolved" = "/" ]
            return
        fi
    fi
    IFS='/' read -r -a parts <<< "$value"
    for part in "${parts[@]}"; do
        case "$part" in
            ''|.) ;;
            ..) if [ "$count" -gt 0 ]; then count=$((count - 1)); fi ;;
            *) stack[$count]="$part"; count=$((count + 1)) ;;
        esac
    done
    [ "$count" -eq 0 ]
}

validate_home_dir() {
    if [ -z "${HOME:-}" ]; then
        printf 'Error: HOME must be set and non-empty.\n' >&2; exit 1
    fi
    case "$HOME" in
        /*) ;;
        *) printf 'Error: HOME must be an absolute path: %s\n' "$HOME" >&2; exit 1 ;;
    esac
    if [ ! -d "$HOME" ]; then
        printf 'Error: HOME is not a directory: %s\n' "$HOME" >&2; exit 1
    fi
    if has_control_chars "$HOME"; then
        printf 'Error: HOME must not contain control characters.\n' >&2; exit 1
    fi
    if path_resolves_to_root "$HOME"; then
        printf 'Error: HOME must not resolve to /.\n' >&2; exit 1
    fi
}

validate_home_dir
# Remember an explicit choice even when it overrides a different inherited home
# with the default path. The calling shell will not inherit our export.
HERMES_HOME_SELECTED="${HERMES_HOME:+yes}"
export HERMES_HOME="${HERMES_HOME:-${HOME%/}/.hermes}"

# Default the checkout under the selected HERMES_HOME unless overridden via
# --dir or HERMES_INSTALL_DIR, and keep HERMES_HOME exported for child tools.
if [[ -z "$INSTALL_DIR" && -n "$HERMES_HOME" ]]; then
    INSTALL_DIR="${HERMES_HOME%/}/hermes-agent"
fi

validate_path_option "HERMES_HOME" "$HERMES_HOME"
validate_path_option "HERMES_INSTALL_DIR" "$INSTALL_DIR"

# Later setup steps reuse both paths after entering the checkout.
if [[ -z "$INSTALL_DIR" ]]; then
    echo "Error: INSTALL_DIR must not be empty" >&2
    exit 1
fi
if [[ -z "$HERMES_HOME" ]]; then
    echo "Error: HERMES_HOME must not be empty" >&2
    exit 1
fi
# A quoted "~" or "~/..." is not expanded by the shell; resolve it against
# HOME before falling back to the working directory for relative paths.
if [[ "$INSTALL_DIR" == "~" ]]; then
    INSTALL_DIR="$HOME"
elif [[ "$INSTALL_DIR" == "~/"* ]]; then
    INSTALL_DIR="${HOME%/}/${INSTALL_DIR:2}"
fi
if [[ "$HERMES_HOME" == "~" ]]; then
    HERMES_HOME="$HOME"
elif [[ "$HERMES_HOME" == "~/"* ]]; then
    HERMES_HOME="${HOME%/}/${HERMES_HOME:2}"
fi
if [[ "$INSTALL_DIR" != /* ]]; then
    INSTALL_DIR="$PWD/$INSTALL_DIR"
fi
if [[ "$HERMES_HOME" != /* ]]; then
    HERMES_HOME="$PWD/$HERMES_HOME"
fi
if path_resolves_to_root "$HERMES_HOME"; then
    echo "Error: HERMES_HOME must not resolve to /." >&2
    exit 1
fi
if path_resolves_to_root "$INSTALL_DIR"; then
    echo "Error: INSTALL_DIR must not resolve to /." >&2
    exit 1
fi

# Display only. Never use the quoted hint as an executable.
HERMES_CLI_HINT=hermes
if [[ -n "$HERMES_HOME_SELECTED" ]]; then
    # Keep non-ASCII paths readable even in the C locale.
    quoted_home=${HERMES_HOME//\'/\'\\\'\'}
    HERMES_CLI_HINT="HERMES_HOME='$quoted_home' hermes"
fi

# The tokenless plugin step also runs after entering the checkout, so anchor
# the paths it searches here.
if [[ -n "${ANOLISA_TOKENLESS_ADAPTER_DIR:-}" && "$ANOLISA_TOKENLESS_ADAPTER_DIR" != /* ]]; then
    ANOLISA_TOKENLESS_ADAPTER_DIR="$PWD/$ANOLISA_TOKENLESS_ADAPTER_DIR"
fi
# Empty when the script is piped into bash and has no location of its own.
SCRIPT_PATH="${BASH_SOURCE[0]:-}"
if [[ -n "$SCRIPT_PATH" && "$SCRIPT_PATH" != /* ]]; then
    SCRIPT_PATH="$PWD/$SCRIPT_PATH"
fi

# ============================================================================
# Helper functions
# ============================================================================

print_banner() {
    echo ""
    printf '%s\n' "${MAGENTA}${BOLD}"
    echo "┌─────────────────────────────────────────────────────────┐"
    echo "│             ⚕ Hermes Agent Installer                    │"
    echo "├─────────────────────────────────────────────────────────┤"
    echo "│  An open source AI agent by Nous Research.              │"
    echo "└─────────────────────────────────────────────────────────┘"
    printf '%s\n' "${NC}"
}

log_info() {
    printf '%s\n' "${CYAN}→${NC} $1"
}

log_success() {
    printf '%s\n' "${GREEN}✓${NC} $1"
}

log_warn() {
    printf '%s\n' "${YELLOW}⚠${NC} $1"
}

log_error() {
    printf '%s\n' "${RED}✗${NC} $1"
}

can_use_tty() {
    # /dev/tty can exist even when this process has no controlling terminal.
    ( : < /dev/tty > /dev/tty ) 2>/dev/null
}

prompt_yes_no() {
    local question="$1"
    local default="${2:-yes}"
    local prompt_suffix
    local answer=""

    # Use case patterns (not ${var,,}) so this works on bash 3.2 (macOS /bin/bash).
    case "$default" in
        [yY]|[yY][eE][sS]|[tT][rR][uU][eE]|1) prompt_suffix="[Y/n]" ;;
        *) prompt_suffix="[y/N]" ;;
    esac

    if [ "$IS_INTERACTIVE" = true ]; then
        read -r -p "$question $prompt_suffix " answer || answer=""
    elif can_use_tty; then
        printf "%s %s " "$question" "$prompt_suffix" > /dev/tty
        IFS= read -r answer < /dev/tty || answer=""
    else
        answer=""
    fi

    answer="${answer#"${answer%%[![:space:]]*}"}"
    answer="${answer%"${answer##*[![:space:]]}"}"

    if [ -z "$answer" ]; then
        case "$default" in
            [yY]|[yY][eE][sS]|[tT][rR][uU][eE]|1) return 0 ;;
            *) return 1 ;;
        esac
    fi

    case "$answer" in
        [yY]|[yY][eE][sS]) return 0 ;;
        *) return 1 ;;
    esac
}

is_termux() {
    [ -n "${TERMUX_VERSION:-}" ] || [[ "${PREFIX:-}" == *"com.termux/files/usr"* ]]
}

get_command_link_dir() {
    if is_termux && [ -n "${PREFIX:-}" ]; then
        echo "$PREFIX/bin"
    else
        echo "$HOME/.local/bin"
    fi
}

get_command_link_display_dir() {
    if is_termux && [ -n "${PREFIX:-}" ]; then
        echo '$PREFIX/bin'
    else
        echo '~/.local/bin'
    fi
}

get_hermes_command_path() {
    local link_dir
    link_dir="$(get_command_link_dir)"
    if [ -f "$link_dir/hermes" ] && [ -x "$link_dir/hermes" ]; then
        echo "$link_dir/hermes"
    else
        echo "hermes"
    fi
}

# ============================================================================
# System detection
# ============================================================================

detect_os() {
    local os_release="/etc/os-release"
    local distro_id="" line="" val=""
    case "$(uname -s)" in
        Linux*)
            if is_termux; then
                OS="android"
                DISTRO="termux"
            else
                OS="linux"
                if [ -f "$os_release" ] && [ -r "$os_release" ]; then
                    while IFS= read -r line || [ -n "$line" ]; do
                        line="${line%$'\r'}"
                        case "$line" in
                            ID=*)
                                val="${line#ID=}"
                                val="${val#"${val%%[![:space:]]*}"}"
                                val="${val%"${val##*[![:space:]]}"}"
                                case "$val" in
                                    \"*\")
                                        val="${val#\"}"
                                        val="${val%\"}"
                                        ;;
                                    \'*\')
                                        val="${val#\'}"
                                        val="${val%\'}"
                                        ;;
                                esac
                                val="${val#"${val%%[![:space:]]*}"}"
                                val="${val%"${val##*[![:space:]]}"}"
                                distro_id="$val"
                                ;;
                        esac
                    done 2>/dev/null < "$os_release" || true
                fi
                DISTRO="${distro_id:-unknown}"
            fi
            ;;
        Darwin*)
            OS="macos"
            DISTRO="macos"
            ;;
        CYGWIN*|MINGW*|MSYS*)
            OS="windows"
            DISTRO="windows"
            log_error "Windows detected. Please use the PowerShell installer:"
            log_info "  irm https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.ps1 | iex"
            exit 1
            ;;
        *)
            OS="unknown"
            DISTRO="unknown"
            log_warn "Unknown operating system"
            ;;
    esac

    log_success "Detected: $OS ($DISTRO)"
}

# ============================================================================
# Dependency checks
# ============================================================================

install_uv() {
    if [ "$DISTRO" = "termux" ]; then
        log_info "Termux detected — using Python's stdlib venv + pip instead of uv"
        UV_CMD=""
        return 0
    fi

    log_info "Checking for uv package manager..."

    local uv_cand="" uv_ver="" cand="" label=""

    # Check common locations for a usable uv binary (PATH, ~/.local/bin, ~/.cargo/bin)
    uv_cand="$(command -v uv 2>/dev/null || true)"
    # Relative PATH entries must still resolve to the probed uv after cd.
    # Leave bare names alone so shell functions keep working.
    if [[ "$uv_cand" == */* && "$uv_cand" != /* ]]; then
        uv_cand="$PWD/$uv_cand"
    fi
    for label in "PATH" "~/.local/bin" "~/.cargo/bin"; do
        case "$label" in
            PATH) cand="$uv_cand" ;;
            "~/.local/bin") cand="$HOME/.local/bin/uv" ;;
            "~/.cargo/bin") cand="$HOME/.cargo/bin/uv" ;;
        esac
        [ -n "$cand" ] || continue
        [ "$label" != "PATH" ] && [ "$cand" = "$uv_cand" ] && continue
        if [ "${cand#*/}" = "$cand" ] || { [ -f "$cand" ] && [ -x "$cand" ]; }; then
            if uv_ver="$("$cand" --version 2>/dev/null)"; then
                uv_ver="${uv_ver%%$'\n'*}"
                uv_ver="${uv_ver//$'\r'/}"
                uv_ver="${uv_ver#"${uv_ver%%[![:space:]]*}"}"
                uv_ver="${uv_ver%"${uv_ver##*[![:space:]]}"}"
                if [ -n "$uv_ver" ] && [[ "$uv_ver" =~ ^uv[[:space:]]+[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*([[:space:]]+\(.*\))?$ ]]; then
                    UV_CMD="$cand"
                    UV_VERSION="$uv_ver"
                    [ "$label" = "PATH" ] && log_success "uv found ($UV_VERSION)" || log_success "uv found at $label ($UV_VERSION)"
                    return 0
                fi
            fi
            log_warn "uv at $label is unusable; continuing..."
        elif [ -e "$cand" ] || [ -L "$cand" ]; then
            log_warn "Skipping non-executable uv path at $cand"
        fi
    done

    # Install uv (scope pipefail to a subshell so curl failures are not masked by sh exiting 0 on EOF)
    log_info "Installing uv (fast Python package manager)..."
    if (set -o pipefail; curl --proto '=https' --proto-redir '=https' -LsSf https://astral.sh/uv/install.sh | sh 2>/dev/null); then
        hash -r 2>/dev/null || true
        local post_path_uv="" saw_candidate=false
        post_path_uv="$(command -v uv 2>/dev/null || true)"
        if [[ "$post_path_uv" == */* && "$post_path_uv" != /* ]]; then
            post_path_uv="$PWD/$post_path_uv"
        fi
        if [ "$post_path_uv" = "$HOME/.local/bin/uv" ] || [ "$post_path_uv" = "$HOME/.cargo/bin/uv" ]; then
            post_path_uv=""
        fi
        # uv installs to ~/.local/bin by default; verify candidate can actually execute
        for cand in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv" "$post_path_uv"; do
            [ -n "$cand" ] || continue
            if [ "${cand#*/}" = "$cand" ] || { [ -f "$cand" ] && [ -x "$cand" ]; }; then
                saw_candidate=true
                if uv_ver="$("$cand" --version 2>/dev/null)"; then
                    uv_ver="${uv_ver%%$'\n'*}"
                    uv_ver="${uv_ver//$'\r'/}"
                    uv_ver="${uv_ver#"${uv_ver%%[![:space:]]*}"}"
                    uv_ver="${uv_ver%"${uv_ver##*[![:space:]]}"}"
                    if [ -n "$uv_ver" ] && [[ "$uv_ver" =~ ^uv[[:space:]]+[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*([[:space:]]+\(.*\))?$ ]]; then
                        UV_CMD="$cand"
                        UV_VERSION="$uv_ver"
                        log_success "uv installed ($UV_VERSION)"
                        return 0
                    fi
                fi
                log_warn "Installed uv candidate at $cand is unusable; checking remaining locations..."
            elif [ -e "$cand" ] || [ -L "$cand" ]; then
                saw_candidate=true
                log_warn "Skipping non-executable uv path at $cand"
            fi
        done
        if [ "$saw_candidate" = "true" ]; then
            log_error "uv was installed but no usable uv binary could be executed"
            log_info "Install manually: https://docs.astral.sh/uv/getting-started/installation/"
        else
            log_error "uv installed but not found on PATH"
            log_info "Try adding ~/.local/bin to your PATH and re-running"
        fi
        exit 1
    else
        log_error "Failed to install uv"
        log_info "Install manually: https://docs.astral.sh/uv/getting-started/installation/"
        exit 1
    fi
}

check_python() {
    local cand="" py_ver=""
    # --version can succeed even when Python cannot initialize its stdlib.
    local startup_probe='import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'

    if [ "$DISTRO" = "termux" ]; then
        log_info "Checking Termux Python..."
        if cand="$(command -v python 2>/dev/null)" && [ -n "$cand" ]; then
            if { [ "${cand#*/}" = "$cand" ] || { [ -f "$cand" ] && [ -x "$cand" ]; }; } \
                && "$cand" -c "$startup_probe" >/dev/null 2>&1 \
                && py_ver="$("$cand" --version 2>/dev/null)"; then
                py_ver="${py_ver%%$'\n'*}"; py_ver="${py_ver//$'\r'/}"
                py_ver="${py_ver#"${py_ver%%[![:space:]]*}"}"; py_ver="${py_ver%"${py_ver##*[![:space:]]}"}"
                if [ -n "$py_ver" ] && [[ "$py_ver" =~ ^Python[[:space:]]+[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*$ ]]; then
                    # Relative PATH entries must still resolve after cd.
                    if [[ "$cand" == */* && "$cand" != /* ]]; then
                        cand="$PWD/$cand"
                    fi
                    PYTHON_PATH="$cand"; PYTHON_FOUND_VERSION="$py_ver"
                    log_success "Python found: $PYTHON_FOUND_VERSION"
                    return 0
                fi
            fi
            log_warn "Termux Python at $cand is unusable or older than 3.11; installing via pkg..."
        fi

        log_info "Installing Python via pkg..."
        if ! pkg install -y python >/dev/null; then
            log_error "Failed to install Python via pkg"
            log_info "Install Python 3.11+ manually: pkg install python"
            exit 1
        fi
        hash -r 2>/dev/null || true
        if cand="$(command -v python 2>/dev/null)" && [ -n "$cand" ] \
            && { [ "${cand#*/}" = "$cand" ] || { [ -f "$cand" ] && [ -x "$cand" ]; }; } \
            && "$cand" -c "$startup_probe" >/dev/null 2>&1 \
            && py_ver="$("$cand" --version 2>/dev/null)"; then
            py_ver="${py_ver%%$'\n'*}"; py_ver="${py_ver//$'\r'/}"
            py_ver="${py_ver#"${py_ver%%[![:space:]]*}"}"; py_ver="${py_ver%"${py_ver##*[![:space:]]}"}"
            if [ -n "$py_ver" ] && [[ "$py_ver" =~ ^Python[[:space:]]+[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*$ ]]; then
                # Relative PATH entries must still resolve after cd.
                if [[ "$cand" == */* && "$cand" != /* ]]; then
                    cand="$PWD/$cand"
                fi
                PYTHON_PATH="$cand"; PYTHON_FOUND_VERSION="$py_ver"
                log_success "Python installed: $PYTHON_FOUND_VERSION"
                return 0
            fi
        fi
        log_error "Python installation via pkg did not produce a usable Python 3.11+ binary"
        log_info "Install Python 3.11+ manually: pkg install python"
        exit 1
    fi

    log_info "Checking Python $PYTHON_VERSION..."

    # Let uv handle Python — it can download and manage Python versions
    # First check if a suitable Python is already available
    if cand="$("$UV_CMD" python find "$PYTHON_VERSION" 2>/dev/null)"; then
        cand="${cand%%$'\n'*}"; cand="${cand//$'\r'/}"
        cand="${cand#"${cand%%[![:space:]]*}"}"; cand="${cand%"${cand##*[![:space:]]}"}"
        if [ -n "$cand" ] && [ -f "$cand" ] && [ -x "$cand" ]; then
            if "$cand" -c "$startup_probe" >/dev/null 2>&1 \
                && py_ver="$("$cand" --version 2>/dev/null)"; then
                py_ver="${py_ver%%$'\n'*}"; py_ver="${py_ver//$'\r'/}"
                py_ver="${py_ver#"${py_ver%%[![:space:]]*}"}"; py_ver="${py_ver%"${py_ver##*[![:space:]]}"}"
                if [ -n "$py_ver" ] && [[ "$py_ver" =~ ^Python[[:space:]]+[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*$ ]]; then
                    PYTHON_PATH="$cand"; PYTHON_FOUND_VERSION="$py_ver"
                    log_success "Python found: $PYTHON_FOUND_VERSION"
                    return 0
                fi
            fi
            log_warn "Python candidate at $cand is unusable; installing via uv..."
        else
            log_warn "uv python find returned an unusable path (${cand:-empty}); installing via uv..."
        fi
    fi

    # Python not found — use uv to install it (no sudo needed!)
    log_info "Python $PYTHON_VERSION not found, installing via uv..."
    if "$UV_CMD" python install "$PYTHON_VERSION"; then
        if cand="$("$UV_CMD" python find "$PYTHON_VERSION" 2>/dev/null)"; then
            cand="${cand%%$'\n'*}"; cand="${cand//$'\r'/}"
            cand="${cand#"${cand%%[![:space:]]*}"}"; cand="${cand%"${cand##*[![:space:]]}"}"
            if [ -n "$cand" ] && [ -f "$cand" ] && [ -x "$cand" ] \
                && "$cand" -c "$startup_probe" >/dev/null 2>&1 \
                && py_ver="$("$cand" --version 2>/dev/null)"; then
                py_ver="${py_ver%%$'\n'*}"; py_ver="${py_ver//$'\r'/}"
                py_ver="${py_ver#"${py_ver%%[![:space:]]*}"}"; py_ver="${py_ver%"${py_ver##*[![:space:]]}"}"
                if [ -n "$py_ver" ] && [[ "$py_ver" =~ ^Python[[:space:]]+[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*$ ]]; then
                    PYTHON_PATH="$cand"; PYTHON_FOUND_VERSION="$py_ver"
                    log_success "Python installed: $PYTHON_FOUND_VERSION"
                    return 0
                fi
            fi
        fi
        log_error "Python $PYTHON_VERSION was installed via uv but no usable interpreter could be executed"
        log_info "Try running: uv python install $PYTHON_VERSION"
        exit 1
    else
        log_error "Failed to install Python $PYTHON_VERSION"
        log_info "Install Python $PYTHON_VERSION manually (e.g. uv python install $PYTHON_VERSION), then re-run this script"
        exit 1
    fi
}

check_git() {
    log_info "Checking Git..."
    GIT_VERSION=""

    _parse_git_version() {
        local LC_ALL=C
        local line="${1%%$'\n'*}"
        local prefix='^[[:blank:]]*git[[:blank:]]+version[[:blank:]]+'
        local apple='([[:blank:]]+\(Apple Git-[0-9]+(\.[0-9]+)*\))?'
        local banner_re="${prefix}([^[:blank:]]+)${apple}[[:blank:]]*$"

        # A wrapper may append diagnostics. Only the first line identifies Git.
        line="${line%$'\r'}"
        [[ $line =~ $banner_re ]] || return 1
        local version="${BASH_REMATCH[1]}"

        # Match the whole field, including release candidates and build suffixes.
        # Older Git releases can have more than three numeric components.
        local release='[0-9]+(\.[0-9]+)+'
        local candidate='([.-]rc[0-9]+)?'
        local build='\.(windows|msysgit)\.[0-9]+|(\.[0-9]+)*\.g[0-9a-f]+(\.dirty)?|\.dirty'
        local package='(-[0-9]|\+[[:alnum:]])[[:alnum:]]*([.+~-][[:alnum:]]+)*'
        local version_re="^${release}${candidate}($build|$package)?$"
        [[ $version =~ $version_re ]] || return 1
        GIT_VERSION="$version"
    }

    _probe_git_version() {
        local output
        # A failing shim can still print a plausible version on stdout.
        output="$(git --version 2>/dev/null)" || return 1
        _parse_git_version "$output"
    }

    if ! command -v git >/dev/null 2>&1; then
        log_error "Git not found"
    elif _probe_git_version; then
        log_success "Git $GIT_VERSION found"
        return 0
    else
        log_error "Git on PATH is not usable (git --version did not report a version)"
    fi

    if [ "$DISTRO" = "termux" ]; then
        log_info "Installing Git via pkg..."
        if pkg install -y git >/dev/null; then
            hash -r 2>/dev/null || true
            if command -v git >/dev/null 2>&1 && _probe_git_version; then
                log_success "Git $GIT_VERSION installed"
                return 0
            fi
        fi
        log_error "Git installation via pkg did not produce a usable git binary"
    fi

    log_info "Please install Git:"

    case "$OS" in
        linux)
            case "$DISTRO" in
                ubuntu|debian|raspbian|linuxmint|pop|elementary|zorin|kali|parrot|neon|devuan|mx|deepin)
                    log_info "  sudo apt update && sudo apt install git"
                    ;;
                fedora|rhel|centos|rocky|almalinux|alma|alinux|anolis|amzn|ol|oracle|scientific|cloudlinux)
                    log_info "  sudo dnf install git"
                    ;;
                arch|manjaro|endeavouros|garuda|artix|arcolinux)
                    log_info "  sudo pacman -S git"
                    ;;
                *)
                    log_info "  Use your package manager to install git"
                    ;;
            esac
            ;;
        android)
            log_info "  pkg install git"
            ;;
        macos)
            log_info "  xcode-select --install"
            log_info "  Or: brew install git"
            ;;
    esac

    exit 1
}

check_node() {
    log_info "Checking Node.js (for browser tools)..."

    local found_ver
    if command -v node &> /dev/null; then
        if found_ver="$(node --version 2>/dev/null)"; then
            found_ver="${found_ver%%$'\n'*}"
            found_ver="${found_ver//$'\r'/}"
            found_ver="${found_ver#"${found_ver%%[![:space:]]*}"}"
            found_ver="${found_ver%"${found_ver##*[![:space:]]}"}"
            if [ -n "$found_ver" ] && [[ "$found_ver" =~ ^v?[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*$ ]]; then
                log_success "Node.js $found_ver found"
                HAS_NODE=true
                return 0
            fi
        fi
        log_warn "Node.js on PATH is unusable; checking managed runtime..."
    fi

    # Check our own managed install from a previous run
    if [ -x "$HERMES_HOME/node/bin/node" ]; then
        if found_ver="$("$HERMES_HOME/node/bin/node" --version 2>/dev/null)"; then
            found_ver="${found_ver%%$'\n'*}"
            found_ver="${found_ver//$'\r'/}"
            found_ver="${found_ver#"${found_ver%%[![:space:]]*}"}"
            found_ver="${found_ver%"${found_ver##*[![:space:]]}"}"
            if [ -n "$found_ver" ] && [[ "$found_ver" =~ ^v?[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*$ ]]; then
                export PATH="$HERMES_HOME/node/bin:$PATH"
                log_success "Node.js $found_ver found (Hermes-managed)"
                HAS_NODE=true
                return 0
            fi
        fi
        log_warn "Hermes-managed Node.js at $HERMES_HOME/node/bin/node is unusable; continuing..."
    fi

    HAS_NODE=false
    if [ "$DISTRO" = "termux" ]; then
        log_info "Node.js not found — installing Node.js via pkg..."
    else
        log_info "Node.js not found — installing Node.js $NODE_VERSION LTS..."
    fi
    install_node
}

install_node() {
    if [ "$DISTRO" = "termux" ]; then
        log_info "Installing Node.js via pkg..."
        if pkg install -y nodejs >/dev/null; then
            # pkg can leave a shim that exits 0 with no version, so trim the
            # first line like the managed runtimes below and require a value.
            local installed_ver=""
            if installed_ver="$(node --version 2>/dev/null)"; then
                installed_ver="${installed_ver%%$'\n'*}"
                installed_ver="${installed_ver//$'\r'/}"
                installed_ver="${installed_ver#"${installed_ver%%[![:space:]]*}"}"
                installed_ver="${installed_ver%"${installed_ver##*[![:space:]]}"}"
            else
                installed_ver=""
            fi
            if [ -n "$installed_ver" ] && [[ "$installed_ver" =~ ^v?[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*$ ]]; then
                log_success "Node.js $installed_ver installed via pkg"
                HAS_NODE=true
            else
                log_warn "Node.js could not run after pkg install; continuing without it"
                HAS_NODE=false
            fi
        else
            log_warn "Failed to install Node.js via pkg"
            HAS_NODE=false
        fi
        return 0
    fi

    local node_dir="$HERMES_HOME/node"
    if [ -e "$node_dir" ] || [ -L "$node_dir" ]; then
        log_warn "Keeping existing path $node_dir. Skipping optional Node.js installation."
        HAS_NODE=false
        return 0
    fi

    local arch=$(uname -m)
    local node_arch
    case "$arch" in
        x86_64)        node_arch="x64"    ;;
        aarch64|arm64) node_arch="arm64"  ;;
        armv7l)        node_arch="armv7l" ;;
        *)
            log_warn "Unsupported architecture ($arch) for Node.js auto-install"
            log_info "Install manually: https://nodejs.org/en/download/"
            HAS_NODE=false
            return 0
            ;;
    esac

    local node_os
    case "$OS" in
        linux) node_os="linux"  ;;
        macos) node_os="darwin" ;;
        *)
            log_warn "Unsupported OS for Node.js auto-install"
            HAS_NODE=false
            return 0
            ;;
    esac

    # Resolve the latest v22.x.x tarball name from the index page
    local index_url="https://nodejs.org/dist/latest-v${NODE_VERSION}.x/"
    local index_html suffix pattern tarball_name=""
    if ! index_html=$(curl -fsSL "$index_url"); then
        log_warn "Could not fetch the Node.js download index. Skipping optional Node.js installation."
        HAS_NODE=false
        return 0
    fi

    # A missing xz entry is a normal fallback, even under set -eo pipefail.
    for suffix in xz gz; do
        pattern="node-v${NODE_VERSION}[.][0-9]+[.][0-9]+-${node_os}-${node_arch}[.]tar[.]$suffix"
        if [[ "$index_html" =~ $pattern ]]; then
            tarball_name="${BASH_REMATCH[0]}"
            break
        fi
    done

    if [ -z "$tarball_name" ]; then
        log_warn "Could not find Node.js $NODE_VERSION binary for $node_os-$node_arch"
        log_info "Install manually: https://nodejs.org/en/download/"
        HAS_NODE=false
        return 0
    fi

    local download_url="${index_url}${tarball_name}"
    local tmp_dir
    if ! tmp_dir=$(mktemp -d); then
        log_warn "Could not create a temporary directory. Skipping optional Node.js installation."
        HAS_NODE=false
        return 0
    fi
    TMP_PATHS+=("$tmp_dir")

    log_info "Downloading $tarball_name..."
    if ! curl -fsSL "$download_url" -o "$tmp_dir/$tarball_name"; then
        log_warn "Download failed"
        rm -rf "$tmp_dir"
        HAS_NODE=false
        return 0
    fi

    local node_label="${HERMES_HOME%/}/node"
    if [[ "$node_label" == "${HOME%/}/.hermes/node" ]]; then
        node_label='~/.hermes/node'
    fi
    log_info "Extracting to $node_label/..."
    local tar_flags=xf
    if [[ "$tarball_name" != *.tar.xz ]]; then
        tar_flags=xzf
    fi
    if ! tar "$tar_flags" "$tmp_dir/$tarball_name" -C "$tmp_dir"; then
        log_warn "Extraction failed"
        rm -rf "$tmp_dir"
        HAS_NODE=false
        return 0
    fi

    local extracted_dir
    extracted_dir=$(ls -d "$tmp_dir"/node-v* 2>/dev/null | head -1)

    if [ ! -d "$extracted_dir" ]; then
        log_warn "Extraction failed"
        rm -rf "$tmp_dir"
        HAS_NODE=false
        return 0
    fi

    # Publish by basename so a directory created during the download cannot
    # become a parent of the extracted tree. mv -n can skip a move and exit 0.
    local staged_node="$tmp_dir/node"
    if ! mkdir -p "$HERMES_HOME" ||
       ! mv "$extracted_dir" "$staged_node" ||
       ! mv -n "$staged_node" "$HERMES_HOME/" ||
       [ -e "$staged_node" ]; then
        log_warn "Could not install Node.js at $node_dir without replacing an existing path."
        rm -rf "$tmp_dir"
        HAS_NODE=false
        return 0
    fi
    rm -rf "$tmp_dir"

    local installed_ver=""
    if installed_ver="$("$node_dir/bin/node" --version 2>/dev/null)"; then
        installed_ver="${installed_ver%%$'\n'*}"
        installed_ver="${installed_ver//$'\r'/}"
        installed_ver="${installed_ver#"${installed_ver%%[![:space:]]*}"}"
        installed_ver="${installed_ver%"${installed_ver##*[![:space:]]}"}"
    else
        installed_ver=""
    fi

    if [ -n "$installed_ver" ] && [[ "$installed_ver" =~ ^v?[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*$ ]]; then
        if mkdir -p "$HOME/.local/bin" 2>/dev/null; then
            local tool
            for tool in node npm npx; do
                if ! ln -s "$node_dir/bin/$tool" "$HOME/.local/bin/" 2>/dev/null; then
                    log_warn "Could not link $HOME/.local/bin/$tool. Using the managed Node.js bin directory for setup."
                fi
            done
        else
            log_warn "Could not create $HOME/.local/bin. Using the managed Node.js bin directory for setup."
        fi

        export PATH="$node_dir/bin:$PATH"
        log_success "Node.js $installed_ver installed to $node_label/"
        HAS_NODE=true
    else
        log_warn "Installed Node.js at $node_dir/bin/node could not run; continuing without optional Node.js"
        HAS_NODE=false
        return 0
    fi
}

install_system_packages() {
    # Detect what's missing
    HAS_RIPGREP=false
    HAS_FFMPEG=false
    local need_ripgrep=false
    local need_ffmpeg=false

    local rg_out rg_ver
    log_info "Checking ripgrep (fast file search)..."
    if command -v rg &> /dev/null; then
        if rg_out="$(rg --version 2>/dev/null)"; then
            rg_ver="${rg_out%%$'\n'*}"
            rg_ver="${rg_ver//$'\r'/}"
            rg_ver="${rg_ver#"${rg_ver%%[![:space:]]*}"}"
            rg_ver="${rg_ver%"${rg_ver##*[![:space:]]}"}"
            if [ -n "$rg_ver" ] && [[ "$rg_ver" =~ ^ripgrep[[:space:]]+[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*([[:space:]]+\(.*\))?$ ]]; then
                log_success "$rg_ver found"
                HAS_RIPGREP=true
            else
                log_warn "ripgrep on PATH is not usable — will attempt installation"
                need_ripgrep=true
            fi
        else
            log_warn "ripgrep on PATH is not usable — will attempt installation"
            need_ripgrep=true
        fi
    else
        need_ripgrep=true
    fi

    local ffmpeg_out ffmpeg_line ffmpeg_ver
    log_info "Checking ffmpeg (TTS voice messages)..."
    if command -v ffmpeg &> /dev/null; then
        if ffmpeg_out="$(ffmpeg -version 2>/dev/null)"; then
            ffmpeg_line="${ffmpeg_out%%$'\n'*}"
            ffmpeg_line="${ffmpeg_line//$'\r'/}"
            ffmpeg_line="${ffmpeg_line#"${ffmpeg_line%%[![:space:]]*}"}"
            ffmpeg_line="${ffmpeg_line%"${ffmpeg_line##*[![:space:]]}"}"
            if [ -n "$ffmpeg_line" ] && [[ "$ffmpeg_line" =~ ^ffmpeg([[:space:]]+version[[:space:]]+|-)[^[:space:]]*[0-9] ]]; then
                ffmpeg_ver=""
                IFS=$' \t' read -r _ _ ffmpeg_ver _ <<< "$ffmpeg_line" || true
                ffmpeg_ver="${ffmpeg_ver:-$ffmpeg_line}"
                log_success "ffmpeg $ffmpeg_ver found"
                HAS_FFMPEG=true
            else
                log_warn "ffmpeg on PATH is not usable — will attempt installation"
                need_ffmpeg=true
            fi
        else
            log_warn "ffmpeg on PATH is not usable — will attempt installation"
            need_ffmpeg=true
        fi
    else
        need_ffmpeg=true
    fi

    # Termux always needs the Android build toolchain for the tested pip path,
    # even when ripgrep/ffmpeg are already present.
    if [ "$DISTRO" = "termux" ]; then
        local termux_pkgs=(clang rust make pkg-config libffi openssl)
        if [ "$need_ripgrep" = true ]; then
            termux_pkgs+=("ripgrep")
        fi
        if [ "$need_ffmpeg" = true ]; then
            termux_pkgs+=("ffmpeg")
        fi

        log_info "Installing Termux packages: ${termux_pkgs[*]}"
        if pkg install -y "${termux_pkgs[@]}" >/dev/null; then
            [ "$need_ripgrep" = true ] && HAS_RIPGREP=true && log_success "ripgrep installed"
            [ "$need_ffmpeg" = true ]  && HAS_FFMPEG=true  && log_success "ffmpeg installed"
            log_success "Termux build dependencies installed"
            return 0
        fi

        log_warn "Could not auto-install all Termux packages"
        log_info "Install manually: pkg install ${termux_pkgs[*]}"
        return 0
    fi

    # Nothing to install — done
    if [ "$need_ripgrep" = false ] && [ "$need_ffmpeg" = false ]; then
        return 0
    fi

    # Build a human-readable description + package list
    local desc_parts=()
    local pkgs=()
    if [ "$need_ripgrep" = true ]; then
        desc_parts+=("ripgrep for faster file search")
        pkgs+=("ripgrep")
    fi
    if [ "$need_ffmpeg" = true ]; then
        desc_parts+=("ffmpeg for TTS voice messages")
        pkgs+=("ffmpeg")
    fi
    # "${arr[*]}" joins with only the first IFS character, so join by hand.
    local description="${desc_parts[0]}"
    local part
    for part in "${desc_parts[@]:1}"; do
        description+=" and $part"
    done

    # ── macOS: brew ──
    if [ "$OS" = "macos" ]; then
        if command -v brew &> /dev/null; then
            log_info "Installing ${pkgs[*]} via Homebrew..."
            if brew install "${pkgs[@]}"; then
                [ "$need_ripgrep" = true ] && HAS_RIPGREP=true && log_success "ripgrep installed"
                [ "$need_ffmpeg" = true ]  && HAS_FFMPEG=true  && log_success "ffmpeg installed"
                return 0
            fi
        fi
        log_warn "Could not auto-install (brew not found or install failed)"
        log_info "Install manually: brew install ${pkgs[*]}"
        return 0
    fi

    # ── Linux: resolve package manager command ──
    local pkg_install=""
    case "$DISTRO" in
        ubuntu|debian|raspbian|linuxmint|pop|elementary|zorin|kali|parrot|neon|devuan|mx|deepin)
            pkg_install="apt install -y" ;;
        fedora|rhel|centos|rocky|almalinux|alma|alinux|anolis|amzn|ol|oracle|scientific|cloudlinux)
            pkg_install="dnf install -y" ;;
        arch|manjaro|endeavouros|garuda|artix|arcolinux)
            pkg_install="pacman -S --noconfirm" ;;
    esac

    if [ -n "$pkg_install" ]; then
        local install_cmd="$pkg_install ${pkgs[*]}"

        # Prevent needrestart/whiptail dialogs from blocking non-interactive installs
        case "$DISTRO" in
            ubuntu|debian|raspbian|linuxmint|pop|elementary|zorin|kali|parrot|neon|devuan|mx|deepin)
                export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a ;;
        esac

        # Already root — just install
        if [ "$(id -u)" -eq 0 ]; then
            log_info "Installing ${pkgs[*]}..."
            if $install_cmd; then
                [ "$need_ripgrep" = true ] && HAS_RIPGREP=true && log_success "ripgrep installed"
                [ "$need_ffmpeg" = true ]  && HAS_FFMPEG=true  && log_success "ffmpeg installed"
                return 0
            fi
        # Passwordless sudo — just install
        elif command -v sudo &> /dev/null && sudo -n true 2>/dev/null; then
            log_info "Installing ${pkgs[*]}..."
            if sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a $install_cmd; then
                [ "$need_ripgrep" = true ] && HAS_RIPGREP=true && log_success "ripgrep installed"
                [ "$need_ffmpeg" = true ]  && HAS_FFMPEG=true  && log_success "ffmpeg installed"
                return 0
            fi
        # sudo needs password — ask once for everything
        elif command -v sudo &> /dev/null; then
            if [ "$IS_INTERACTIVE" = true ]; then
                echo ""
                log_info "sudo is needed ONLY to install optional system packages (${pkgs[*]}) via your package manager."
                log_info "Hermes Agent itself does not require or retain root access."
                if prompt_yes_no "Install ${description}? (requires sudo)" "no"; then
                    if sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a $install_cmd; then
                        [ "$need_ripgrep" = true ] && HAS_RIPGREP=true && log_success "ripgrep installed"
                        [ "$need_ffmpeg" = true ]  && HAS_FFMPEG=true  && log_success "ffmpeg installed"
                        return 0
                    fi
                fi
            elif can_use_tty; then
                # Non-interactive (e.g. curl | bash) but a terminal is available.
                # Read the prompt from /dev/tty (same approach the setup wizard uses).
                echo ""
                log_info "sudo is needed ONLY to install optional system packages (${pkgs[*]}) via your package manager."
                log_info "Hermes Agent itself does not require or retain root access."
                if prompt_yes_no "Install ${description}?" "yes"; then
                    if sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a $install_cmd < /dev/tty; then
                        [ "$need_ripgrep" = true ] && HAS_RIPGREP=true && log_success "ripgrep installed"
                        [ "$need_ffmpeg" = true ]  && HAS_FFMPEG=true  && log_success "ffmpeg installed"
                        return 0
                    fi
                fi
            else
                log_warn "Non-interactive mode and no terminal available — cannot install system packages"
                log_info "Install manually after setup completes: sudo $install_cmd"
            fi
        fi
    fi

    # ── Fallback for ripgrep: cargo ──
    if [ "$need_ripgrep" = true ] && [ "$HAS_RIPGREP" = false ]; then
        if command -v cargo &> /dev/null; then
            log_info "Trying cargo install ripgrep (no sudo needed)..."
            if cargo install ripgrep; then
                log_success "ripgrep installed via cargo"
                HAS_RIPGREP=true
            fi
        fi
    fi

    # ── Show manual instructions for anything still missing ──
    if [ "$HAS_RIPGREP" = false ] && [ "$need_ripgrep" = true ]; then
        log_warn "ripgrep not installed (file search will use grep fallback)"
        show_manual_install_hint "ripgrep"
    fi
    if [ "$HAS_FFMPEG" = false ] && [ "$need_ffmpeg" = true ]; then
        log_warn "ffmpeg not installed (TTS voice messages will be limited)"
        show_manual_install_hint "ffmpeg"
    fi
}

show_manual_install_hint() {
    local pkg="$1"
    log_info "To install $pkg manually:"
    case "$OS" in
        linux)
            case "$DISTRO" in
                ubuntu|debian|raspbian|linuxmint|pop|elementary|zorin|kali|parrot|neon|devuan|mx|deepin)
                    log_info "  sudo apt install $pkg" ;;
                fedora|rhel|centos|rocky|almalinux|alma|alinux|anolis|amzn|ol|oracle|scientific|cloudlinux)
                    log_info "  sudo dnf install $pkg" ;;
                arch|manjaro|endeavouros|garuda|artix|arcolinux)
                    log_info "  sudo pacman -S $pkg" ;;
                *) log_info "  Use your package manager or visit the project homepage" ;;
            esac
            ;;
        android)
            log_info "  pkg install $pkg"
            ;;
        macos) log_info "  brew install $pkg" ;;
    esac
}

# ============================================================================
# Venv dependency check
# ============================================================================

# Global flag: set to true when venv already has all deps satisfied
VENV_DEPS_OK=false
# Set when manifest changed but the optional retry marker could not be written.
VENV_REFRESH_REQUIRED=false
# Set when only a reduced dependency set could be installed (the Termux
# extras fell back to the base package); the inputs are not satisfied yet.
VENV_DEPS_DEGRADED=false
# Shell config files that provide ~/.local/bin after setup_path runs.
HERMES_PATH_CONFIGS=()
HERMES_PATH_ON_PATH=false

can_reuse_venv() {
    # Never execute an interpreter through a symlinked venv component.
    [ -d venv ] && [ ! -L venv ] &&
        [ -d venv/bin ] && [ ! -L venv/bin ] &&
        [ -f venv/pyvenv.cfg ] && [ ! -L venv/pyvenv.cfg ]
}

check_venv_deps_satisfied() {
    # Returns 0 (true) if the venv exists and all Python dependencies are intact.
    # Returns 1 (false) if anything is missing or broken.
    if [ "$USE_VENV" = false ]; then
        return 1
    fi
    if ! can_reuse_venv; then
        return 1
    fi

    local venv_python="$INSTALL_DIR/venv/bin/python"
    local venv_hermes="$INSTALL_DIR/venv/bin/hermes"

    # venv python must be executable
    [ -x "$venv_python" ] || return 1

    # A searchable directory also passes -x.
    [ -f "$venv_hermes" ] && [ -x "$venv_hermes" ] || return 1

    # clone_repo leaves us in the source tree. Do not let that directory
    # or PYTHONPATH mask a broken editable install. Venv .pth files still run.
    if ! "$venv_python" -I -c "import hermes_cli" 2>/dev/null; then
        return 1
    fi

    # no broken dependency conflicts
    if ! "$venv_python" -I -m pip check 2>/dev/null; then
        return 1
    fi

    return 0
}

can_rebuild_venv() {
    # A failed dependency check alone does not identify a virtual environment.
    [ -d venv ] && [ ! -L venv ] && [ -f venv/pyvenv.cfg ] && [ ! -L venv/pyvenv.cfg ]
}

# ============================================================================
# Installation
# ============================================================================

clone_repo() {
    log_info "Installing to $INSTALL_DIR..."

    if [ -e "$INSTALL_DIR" ] || [ -L "$INSTALL_DIR" ]; then
        if [ -d "$INSTALL_DIR/.git" ] || { [ -f "$INSTALL_DIR/.git" ] && git -C "$INSTALL_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; }; then
            log_info "Existing installation found, updating..."
            cd "$INSTALL_DIR"

            local previous_head=""
            if [ -d venv ] && [ "$USE_VENV" = true ]; then
                previous_head="$(git rev-parse HEAD)"
            fi

            local autostash_ref=""
            if [ -n "$(git status --porcelain)" ]; then
                local stash_name
                stash_name="hermes-install-autostash-$(date -u +%Y%m%d-%H%M%S)-$$-$RANDOM"
                log_info "Local changes detected, stashing before update..."
                git stash push --include-untracked -m "$stash_name"
                # A dirty submodule shows up in status, but stash push can
                # succeed without saving anything in the parent. Only restore
                # an entry bearing this invocation's marker.
                autostash_ref="$(git stash list -1 --format=%H --grep-reflog="$stash_name$")"
            fi

            local update_status=0
            git fetch origin || update_status=$?
            if [ "$update_status" -eq 0 ]; then
                git checkout "$BRANCH" || update_status=$?
            fi
            if [ "$update_status" -eq 0 ]; then
                git pull --ff-only origin "$BRANCH" || update_status=$?
            fi

            # Checkout may already have changed the manifest even if pull
            # failed. Record it before a conflicting stash can abort the update.
            if [ -n "$previous_head" ]; then
                local inputs=(pyproject.toml)
                if [ "$DISTRO" = "termux" ]; then
                    inputs+=(constraints-termux.txt)
                fi
                # A retry marker must not be the first write into an unrelated directory.
                if ! git diff --quiet "$previous_head" HEAD -- "${inputs[@]}" &&
                    can_rebuild_venv; then
                    if ! mkdir -p venv/.hermes-deps-pending; then
                        VENV_REFRESH_REQUIRED=true
                        log_warn "Could not create dependency refresh marker at $INSTALL_DIR/venv/.hermes-deps-pending; refreshing dependencies in this run without a retry marker."
                    fi
                fi
            fi
            if [ "$update_status" -ne 0 ]; then
                if [ -n "$autostash_ref" ]; then
                    log_warn "Update failed; your local changes are preserved in git stash."
                    log_info "Restore manually with git stash apply --index $autostash_ref"
                fi
                return "$update_status"
            fi

            if [ -n "$autostash_ref" ]; then
                local restore_now="yes"
                local restore_answer=""
                if [ -t 0 ] && [ -t 1 ]; then
                    echo
                    log_warn "Local changes were stashed before updating."
                    log_warn "Restoring them may reapply local customizations onto the updated codebase."
                    printf "Restore local changes now? [Y/n] "
                    # EOF (Ctrl-D, or the terminal going away) is not an
                    # answer: fall through to the documented default instead of
                    # letting errexit abort the install after the update has
                    # already succeeded. `|| :` keeps a partial line that `read`
                    # consumed before the EOF (typing "n" then Ctrl-D is a normal
                    # way to submit "no"); a bare EOF leaves the variable empty.
                    read -r restore_answer || :
                    case "$restore_answer" in
                        ""|y|Y|yes|YES|Yes) restore_now="yes" ;;
                        *) restore_now="no" ;;
                    esac
                fi

                if [ "$restore_now" = "yes" ]; then
                    log_info "Restoring local changes..."
                    # The index can contain edits absent from the working tree.
                    if git stash apply --index "$autostash_ref"; then
                        local autostash_selector
                        autostash_selector="$(git stash list --format='%gd %H' |
                            awk -v oid="$autostash_ref" '$2 == oid { print $1; exit }')"
                        if [ -n "$autostash_selector" ]; then
                            git stash drop "$autostash_selector" >/dev/null
                        else
                            log_warn "The restored autostash is no longer listed; other stashes were left unchanged."
                        fi
                        log_warn "Local changes were restored on top of the updated codebase."
                        log_warn "Review git status, git diff and git diff --cached if Hermes behaves unexpectedly."
                    else
                        log_error "Update succeeded, but restoring local changes failed. Your changes are still preserved in git stash."
                        log_info "Check git status and resolve conflicts before retrying git stash apply --index $autostash_ref"
                        exit 1
                    fi
                else
                    log_info "Skipped restoring local changes."
                    log_info "Your changes are still preserved in git stash."
                    log_info "Restore manually with git stash apply --index $autostash_ref"
                fi
            fi
        else
            log_error "Path exists but is not a git repository: $INSTALL_DIR"
            log_info "Choose a different directory with --dir"
            exit 1
        fi
    else
        # Try SSH first (for private repo access), fall back to HTTPS
        # GIT_SSH_COMMAND disables interactive prompts and sets a short timeout
        # so SSH fails fast instead of hanging when no key is configured.
        log_info "Trying SSH clone..."
        if GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=5" \
           git clone --branch "$BRANCH" "$REPO_URL_SSH" "$INSTALL_DIR" 2>/dev/null; then
            log_success "Cloned via SSH"
        else
            # Git cleans up failed clones. A path left here may belong to
            # another installer, so never remove it to make room for a retry.
            if [ -e "$INSTALL_DIR" ] || [ -L "$INSTALL_DIR" ]; then
                log_error "SSH clone failed and the destination exists: $INSTALL_DIR"
                log_info "Check the path or choose a different directory with --dir"
                exit 1
            fi
            log_info "SSH failed, trying HTTPS..."
            if git clone --branch "$BRANCH" "$REPO_URL_HTTPS" "$INSTALL_DIR"; then
                log_success "Cloned via HTTPS"
            else
                log_error "Failed to clone repository"
                exit 1
            fi
        fi
    fi

    cd "$INSTALL_DIR"

    log_success "Repository ready"
}

setup_venv() {
    if [ "$USE_VENV" = false ]; then
        log_info "Skipping virtual environment (--no-venv)"
        return 0
    fi

    # A failed probe normally triggers a rebuild. Preserve occupied entries.
    if can_reuse_venv && [ -e venv/bin/hermes ] && [ ! -f venv/bin/hermes ]; then
        log_error "Not a regular file: $INSTALL_DIR/venv/bin/hermes. Move it aside and retry."
        return 1
    fi

    if check_venv_deps_satisfied; then
        log_success "Virtual environment already exists and dependencies are satisfied, skipping recreation"
        VENV_DEPS_OK=true
        return 0
    fi

    if [ -e venv ] || [ -L venv ]; then
        if ! can_rebuild_venv; then
            log_error "Refusing to replace $INSTALL_DIR/venv. Move it aside or choose another --dir."
            return 1
        fi
        log_info "Virtual environment exists but dependencies need updating, recreating..."
        rm -rf venv
    fi

    if [ "$DISTRO" = "termux" ]; then
        log_info "Creating virtual environment with Termux Python..."
        "$PYTHON_PATH" -m venv venv
        log_success "Virtual environment ready ($(./venv/bin/python --version 2>/dev/null))"
        return 0
    fi

    log_info "Creating virtual environment with Python $PYTHON_VERSION..."

    # Use uv venv for faster creation (no pip bootstrap overhead)
    # --seed installs pip/setuptools/wheel so the pip fallback path works if uv pip fails
    if "$UV_CMD" venv venv --python "$PYTHON_VERSION" --seed 2>/dev/null; then
        log_success "Virtual environment ready ($(./venv/bin/python --version 2>/dev/null))"
    else
        # Fallback to standard Python venv
        log_warn "uv venv failed, falling back to python -m venv..."
        "$PYTHON_PATH" -m venv venv
        log_success "Virtual environment ready ($(./venv/bin/python --version 2>/dev/null))"
    fi
}

install_deps() {
    local pending="$INSTALL_DIR/venv/.hermes-deps-pending"
    local recorded="$INSTALL_DIR/venv/.hermes-deps-inputs"
    local input_ids=""
    # The update compares commits before restoring local changes. Check the
    # actual files as well, including reversions of earlier local edits.
    if [ "$USE_VENV" = true ] && [ -f "$INSTALL_DIR/pyproject.toml" ]; then
        local inputs=(pyproject.toml)
        if [ "$DISTRO" = termux ] && [ -f "$INSTALL_DIR/constraints-termux.txt" ]; then
            inputs+=(constraints-termux.txt)
        fi
        if ! input_ids=$(git -C "$INSTALL_DIR" hash-object --no-filters -- "${inputs[@]}"); then
            input_ids=""
            VENV_REFRESH_REQUIRED=true
        elif [ -f "$recorded" ] && [ ! -L "$recorded" ]; then
            [[ "$(<"$recorded")" == "$input_ids" ]] || VENV_REFRESH_REQUIRED=true
        elif ! git -C "$INSTALL_DIR" diff --quiet HEAD -- "${inputs[@]}"; then
            # Older healthy installations have no record. Keep their fast
            # path unless the working copy differs from the checked-out tree.
            VENV_REFRESH_REQUIRED=true
        fi
    fi
    # pip check sees installed metadata, not new requirements or missing extras.
    # Termux uses its own dependency set regardless of --full.
    if [ "$VENV_DEPS_OK" = true ] && [ "$VENV_REFRESH_REQUIRED" = false ] && [ ! -d "$pending" ] &&
        { [ "$INSTALL_MINIMAL" = true ] || [ "$DISTRO" = "termux" ]; }; then
        log_success "Dependencies already satisfied, skipping installation"
        return 0
    fi

    install_python_packages
    if [ "$VENV_DEPS_DEGRADED" = true ] && [ "$USE_VENV" = true ]; then
        # Only the base package landed. Keep a retry marker and do not
        # record these inputs as satisfied, so rerunning after fixing the
        # cause retries the full dependency set instead of skipping it.
        if ! mkdir -p "$pending"; then
            log_warn "Could not create dependency refresh marker at $pending; rerunning may skip the remaining dependencies."
        fi
    elif [ -n "$input_ids" ]; then
        if [ -L "$recorded" ] || { [ -e "$recorded" ] && [ ! -f "$recorded" ]; } ||
           ! staged=$(mktemp "$recorded.XXXXXXXX") ||
           ! printf '%s\n' "$input_ids" > "$staged" || ! mv -f "$staged" "$recorded"; then
            [ -z "$staged" ] || rm -f "$staged" || true
            log_warn "Could not record the installed dependency inputs at $recorded"
        fi
    fi
    if [ "$USE_VENV" = true ] && [ "$VENV_DEPS_DEGRADED" = false ] && [ -d "$pending" ]; then
        rmdir "$pending"
    fi
}

install_python_packages() {
    log_info "Installing dependencies..."

    if [ "$DISTRO" = "termux" ]; then
        if [ "$USE_VENV" = true ]; then
            export VIRTUAL_ENV="$INSTALL_DIR/venv"
            PIP_PYTHON="$INSTALL_DIR/venv/bin/python"
        else
            PIP_PYTHON="$PYTHON_PATH"
        fi

        if [ -z "${ANDROID_API_LEVEL:-}" ]; then
            ANDROID_API_LEVEL="$(getprop ro.build.version.sdk 2>/dev/null || true)"
            if [ -z "$ANDROID_API_LEVEL" ]; then
                ANDROID_API_LEVEL=24
            fi
            export ANDROID_API_LEVEL
            log_info "Using ANDROID_API_LEVEL=$ANDROID_API_LEVEL for Android wheel builds"
        fi

        if ! "$PIP_PYTHON" -m pip install --upgrade pip setuptools wheel >/dev/null; then
            log_warn "Could not upgrade pip/setuptools/wheel; continuing with existing versions..."
        fi
        if ! "$PIP_PYTHON" -m pip install -e '.[termux]' -c constraints-termux.txt; then
            VENV_DEPS_DEGRADED=true
            log_warn "Termux feature install (.[termux]) failed, trying base install..."
            if ! "$PIP_PYTHON" -m pip install -e '.' -c constraints-termux.txt; then
                log_error "Package installation failed on Termux."
                log_info "Ensure these packages are installed: pkg install clang rust make pkg-config libffi openssl"
                log_info "Then re-run: cd $INSTALL_DIR && python -m pip install -e '.[termux]' -c constraints-termux.txt"
                exit 1
            fi
        fi

        log_success "Main package installed"
        log_info "Termux note: browser/WhatsApp tooling is not installed by default; see the Termux guide for optional follow-up steps."

        if [ -d "tinker-atropos" ] && [ -f "tinker-atropos/pyproject.toml" ]; then
            log_info "tinker-atropos submodule found — skipping install (optional, for RL training)"
            log_info "  To install later: $PIP_PYTHON -m pip install -e \"./tinker-atropos\""
        fi

        log_success "All dependencies installed"
        return 0
    fi

    if [ "$USE_VENV" = true ]; then
        # Tell uv to install into our venv (no need to activate)
        export VIRTUAL_ENV="$INSTALL_DIR/venv"
    fi

    # On Debian/Ubuntu and their derivatives (including WSL), some Python
    # packages need build tools. Check and offer to install them if missing.
    local apt_family=false
    case "$DISTRO" in
        ubuntu|debian|raspbian|linuxmint|pop|elementary|zorin|kali|parrot|neon|devuan|mx|deepin)
            apt_family=true ;;
    esac
    if [ "$apt_family" = true ]; then
        local need_build_tools=false
        for pkg in gcc python3-dev libffi-dev; do
            local dpkg_info=""
            if ! dpkg_info="$(dpkg -s "$pkg" 2>/dev/null)"; then
                need_build_tools=true
                break
            fi
            # dpkg -s exits 0 for removed config-files and broken states;
            # accept only packages that are fully installed (or held installed).
            case $'\n'"$dpkg_info"$'\n' in
                *$'\nStatus: install ok installed\n'*|*$'\nStatus: hold ok installed\n'*) ;;
                *)
                    need_build_tools=true
                    break
                    ;;
            esac
        done
        if [ "$need_build_tools" = true ]; then
            log_info "Some build tools may be needed for Python packages..."
            if [ "$(id -u)" -eq 0 ]; then
                # Containers and CI often run as root without sudo installed.
                if DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get update -qq \
                    && DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -qq build-essential python3-dev libffi-dev >/dev/null 2>&1; then
                    log_success "Build tools installed"
                else
                    log_warn "Failed to install build tools (build-essential, python3-dev, libffi-dev)"
                fi
            elif command -v sudo &> /dev/null; then
                if sudo -n true 2>/dev/null; then
                    if sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -qq build-essential python3-dev libffi-dev >/dev/null 2>&1; then
                        log_success "Build tools installed"
                    else
                        log_warn "Failed to install build tools (build-essential, python3-dev, libffi-dev)"
                    fi
                else
                    if [ "${IS_INTERACTIVE:-}" = true ]; then
                        log_info "sudo is needed ONLY to install build tools (build-essential, python3-dev, libffi-dev) via apt."
                        log_info "Hermes Agent itself does not require or retain root access."
                        if prompt_yes_no "Install build tools?" "yes"; then
                            if sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -qq build-essential python3-dev libffi-dev >/dev/null 2>&1; then
                                log_success "Build tools installed"
                            else
                                log_warn "Failed to install build tools (build-essential, python3-dev, libffi-dev)"
                            fi
                        fi
                    elif declare -F can_use_tty >/dev/null 2>&1 && can_use_tty; then
                        # Non-interactive stdin (e.g. curl | bash) with a controlling terminal.
                        log_info "sudo is needed ONLY to install build tools (build-essential, python3-dev, libffi-dev) via apt."
                        log_info "Hermes Agent itself does not require or retain root access."
                        if prompt_yes_no "Install build tools?" "yes"; then
                            if { sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -qq build-essential python3-dev libffi-dev >/dev/null 2>&1; } < /dev/tty; then
                                log_success "Build tools installed"
                            else
                                log_warn "Failed to install build tools (build-essential, python3-dev, libffi-dev)"
                            fi
                        fi
                    else
                        log_warn "Non-interactive mode and no terminal available — cannot install build tools (build-essential, python3-dev, libffi-dev)"
                        log_info "Install manually after setup completes: sudo apt-get update && sudo apt-get install -y build-essential python3-dev libffi-dev"
                    fi
                fi
            else
                log_warn "Build tools are missing and neither root nor sudo is available."
                log_info "Install build-essential, python3-dev and libffi-dev manually, then re-run."
            fi
        fi
    fi

    # Install the main package.
    # Use uv pip install (Rust-based resolver, no backtracking) for significantly faster installs.
    # Default: minimal install without heavy optional extras (daytona, playwright, whatsapp, etc.).
    # Pass --full to install everything: bash install.sh --full
    if [ "$USE_VENV" = true ]; then
        PIP_PYTHON="$INSTALL_DIR/venv/bin/python"
        export VIRTUAL_ENV="$INSTALL_DIR/venv"
    else
        PIP_PYTHON="$PYTHON_PATH"
    fi

    if [ "$INSTALL_MINIMAL" = true ]; then
        INSTALL_EXTRAS="."
        log_info "Installing package (minimal, no heavy extras) with uv..."
        log_info "Tip: use --full flag to also install daytona/playwright/whatsapp extras"
    else
        INSTALL_EXTRAS=".[all]"
        log_info "Installing package with all extras (.[all]) with uv..."
    fi

    if ! "$UV_CMD" pip install -e "$INSTALL_EXTRAS" \
        --no-config \
        --index-url https://mirrors.aliyun.com/pypi/simple/ \
        --python "$PIP_PYTHON"; then
        log_warn "uv pip install failed, falling back to pip..."
        log_info "Upgrading pip..."
        if ! "$PIP_PYTHON" -m pip install --upgrade pip setuptools wheel -i https://mirrors.aliyun.com/pypi/simple/ -q; then
            log_warn "Could not upgrade pip/setuptools/wheel; continuing with existing versions..."
        fi
        if ! "$PIP_PYTHON" -m pip install -e "$INSTALL_EXTRAS" -i https://mirrors.aliyun.com/pypi/simple/; then
            # Last resort: base install without any extras
            log_warn "Install with extras failed, trying base install..."
            if ! "$PIP_PYTHON" -m pip install -e "." -i https://mirrors.aliyun.com/pypi/simple/; then
                log_error "Package installation failed."
                log_info "Check that build tools are installed: apt-get install build-essential python3-dev libffi-dev (prefix with sudo when not root)"
                log_info "Then re-run: cd $INSTALL_DIR && source venv/bin/activate && pip install -e '.' -i https://mirrors.aliyun.com/pypi/simple/"
                exit 1
            fi
        fi
    fi

    log_success "Main package installed"

    # tinker-atropos (RL training) is optional — skip by default.
    # To enable RL tools: git submodule update --init tinker-atropos && pip install -e "./tinker-atropos"
    if [ -d "tinker-atropos" ] && [ -f "tinker-atropos/pyproject.toml" ]; then
        log_info "tinker-atropos submodule found — skipping install (optional, for RL training)"
        log_info "  To install: $PIP_PYTHON -m pip install -e \"./tinker-atropos\" -i https://mirrors.aliyun.com/pypi/simple/"
    fi

    log_success "All dependencies installed"
}

setup_path() {

    config_has_path_entry() {
        local config_file="$1" bin_dir="$2"
        [ -r "$config_file" ] || return 1
        if ! command -v awk >/dev/null 2>&1; then
            grep -qF -- "$bin_dir" "$config_file" 2>/dev/null
            return
        fi
        LC_ALL=C awk -v bin="$bin_dir" '
        function regex_escape(s,    i, c, out) {
            out = ""
            for (i = 1; i <= length(s); i++) {
                c = substr(s, i, 1)
                out = out (c ~ /[A-Za-z0-9_\/]/ ? c : "\\" c)
            }
            return out
        }
        function entry_matches(e) {
            sub(/\/$/, "", e); sub(/\$\{[^}]*\}$/, "", e); sub(/\$[A-Za-z_][A-Za-z0-9_]*$/, "", e)
            return e == "$HOME/" bin || e == "${HOME}/" bin || e == "~/" bin || e ~ ("^/(home/[^/]+|Users/[^/]+|root)/" bin_re "$")
        }
        function line_has_entry(s,    i, n, c, q, esc, depth, start, value, j, ch, q2, esc2, e) {
            n = length(s); q = ""; esc = 0; depth = 0
            for (i = 1; i <= n; i++) {
                c = substr(s, i, 1)
                if (esc) { esc = 0; continue }
                if (c == "\\" && q != "\047") { esc = 1; continue }
                if (q != "") { if (c == q) q = ""; continue }
                if (c == "\"" || c == "\047") { q = c; continue }
                if (c == "#" && (i == 1 || substr(s, i - 1, 1) ~ /[ \t]/)) break
                if (c == "(") { depth++; continue }
                if (c == ")") { if (depth > 0) depth--; continue }
                if (depth > 0) continue
                if (substr(s, i, 5) != "PATH=" && substr(s, i, 6) != "PATH+=") continue
                if (i > 1 && substr(s, i - 1, 1) !~ /[ \t;&|]/) continue
                start = i + (substr(s, i, 5) == "PATH=" ? 5 : 6)
                j = start; value = ""; q2 = ""; esc2 = 0
                while (j <= n) {
                    ch = substr(s, j, 1)
                    if (esc2) { value = value ch; esc2 = 0; j++; continue }
                    if (ch == "\\" && q2 != "\047") { esc2 = 1; j++; continue }
                    if (q2 != "") { if (ch == q2) { q2 = ""; j++; continue } value = value ch; j++; continue }
                    if (ch == "\"" || ch == "\047") { q2 = ch; j++; continue }
                    if (ch ~ /[ \t;&|()]/) break
                    value = value ch; j++
                }
                sub(/\\$/, "", value); gsub(/\$\{HOME\}/, "$HOME", value)
                while (match(value, /\$\{[^}]*\}/)) value = substr(value, 1, RSTART - 1) substr(value, RSTART + RLENGTH)
                e = ""
                for (k = 1; k <= length(value) + 1; k++) {
                    ch = (k <= length(value) ? substr(value, k, 1) : ":")
                    if (ch == ":") { if (entry_matches(e)) return 1; e = "" } else e = e ch
                }
                i = j - 1
            }
            return 0
        }
        function count_parens(s,    i, c, q, esc, depth) {
            q = ""; esc = 0; depth = 0
            for (i = 1; i <= length(s); i++) {
                c = substr(s, i, 1)
                if (esc) { esc = 0; continue }
                if (c == "\\" && q != "\047") { esc = 1; continue }
                if (q != "") { if (c == q) q = ""; continue }
                if (c == "\"" || c == "\047") { q = c; continue }
                if (c == "(") depth++
                else if (c == ")") depth--
            }
            return depth
        }
        BEGIN { found = 0; in_func = 0; brace = 0; in_sub = 0; heredoc = ""; heredoc_tabs = 0; bin_re = regex_escape(bin) }
        {
            line = $0
            if (heredoc != "") {
                check = line; if (heredoc_tabs) sub(/^\t+/, "", check)
                if (check == heredoc) heredoc = ""
                next
            }
            if (!in_func) {
                t = line; sub(/^[ \t]+/, "", t)
                if (t ~ /^(function[ \t]+)?[A-Za-z_][A-Za-z0-9_]*[ \t]*\(\)[ \t]*\{/ || t ~ /^function[ \t]+[A-Za-z_][A-Za-z0-9_]*[ \t]*\{/) { in_func = 1; brace = 0 }
            }
            if (in_func) {
                q = ""; esc = 0
                for (i = 1; i <= length(line); i++) {
                    c = substr(line, i, 1)
                    if (esc) { esc = 0; continue }
                    if (c == "\\" && q != "\047") { esc = 1; continue }
                    if (q != "") { if (c == q) q = ""; continue }
                    if (c == "\"" || c == "\047") { q = c; continue }
                    if (c == "{") brace++; else if (c == "}") brace--
                }
                if (brace <= 0) in_func = 0
                next
            }
            t = line; sub(/^[ \t]+/, "", t)
            if (t == "") next
            if (in_sub > 0) { in_sub += count_parens(line); next }
            if (t ~ /^\(/) { d = count_parens(line); if (d > 0) in_sub = d; next }
            if (line_has_entry(line)) { found = 1; exit }
            if (match(line, /<<-?[ \t]*["\047]?[A-Za-z_][A-Za-z0-9_]*["\047]?/)) {
                tok = substr(line, RSTART, RLENGTH)
                heredoc_tabs = (substr(tok, 1, 3) == "<<-")
                sub(/^<<-?[ \t]*["\047]?/, "", tok); sub(/["\047]?$/, "", tok)
                heredoc = tok
            }
        }
        END { exit (found ? 0 : 1) }
        ' "$config_file"
    }
    log_info "Setting up hermes command..."
    HERMES_PATH_CONFIGS=()
    HERMES_PATH_ON_PATH=false

    local command_link_dir
    local command_link_display_dir
    local python_bin_dir
    local python_scripts_dir
    command_link_dir="$(get_command_link_dir)"
    command_link_display_dir="$(get_command_link_display_dir)"

    if [ "$USE_VENV" = true ]; then
        HERMES_BIN="$INSTALL_DIR/venv/bin/hermes"
    else
        HERMES_BIN="$(command -v hermes 2>/dev/null || true)"
        case "$HERMES_BIN" in
            */*) [ -f "$HERMES_BIN" ] && [ -x "$HERMES_BIN" ] || HERMES_BIN="" ;;
            *) HERMES_BIN="" ;;
        esac
        if [ -z "$HERMES_BIN" ] && [ -n "${PYTHON_PATH:-}" ]; then
            case "$PYTHON_PATH" in
                */*)
                    python_bin_dir="$(dirname "$PYTHON_PATH")"
                    if [ -f "${python_bin_dir%/}/hermes" ] && [ -x "${python_bin_dir%/}/hermes" ]; then
                        HERMES_BIN="${python_bin_dir%/}/hermes"
                    fi
                    ;;
            esac
        fi
        if [ -z "$HERMES_BIN" ] && [ -n "${PYTHON_PATH:-}" ] && [ -f "$PYTHON_PATH" ] && [ -x "$PYTHON_PATH" ]; then
            python_scripts_dir="$("$PYTHON_PATH" -c 'import sysconfig; print(sysconfig.get_path("scripts") or "")' 2>/dev/null || true)"
            if [ -n "$python_scripts_dir" ] && [ -f "${python_scripts_dir%/}/hermes" ] && [ -x "${python_scripts_dir%/}/hermes" ]; then
                HERMES_BIN="${python_scripts_dir%/}/hermes"
            fi
        fi
        if [ -z "$HERMES_BIN" ] && [ -f "${command_link_dir%/}/hermes" ] && [ -x "${command_link_dir%/}/hermes" ]; then
            HERMES_BIN="${command_link_dir%/}/hermes"
        fi
        if [ -z "$HERMES_BIN" ]; then
            log_warn "hermes not found on PATH after install"
            return 0
        fi
        # Relative symlink targets are resolved from the directory containing the link.
        if [[ "$HERMES_BIN" != /* ]]; then
            HERMES_BIN="$PWD/$HERMES_BIN"
        fi
    fi

    # Verify the entry point script was actually generated
    if [ ! -f "$HERMES_BIN" ] || [ ! -x "$HERMES_BIN" ]; then
        log_warn "hermes entry point not found at $HERMES_BIN"
        log_info "This usually means the pip install didn't complete successfully."
        if [ "$DISTRO" = "termux" ]; then
            log_info "Try: cd $INSTALL_DIR && python -m pip install -e '.[termux]' -c constraints-termux.txt"
        else
            log_info "Try: cd $INSTALL_DIR && uv pip install -e '.[all]'"
        fi
        return 0
    fi

    # Create a user-facing shim for the hermes command.
    if ! mkdir -p "$command_link_dir" 2>/dev/null; then
        log_warn "Could not create $command_link_dir; hermes was not linked."
        log_info "Fix the path and re-run this script to create the hermes command."
        return 0
    fi
    if [ -d "$command_link_dir/hermes" ] && [ ! -L "$command_link_dir/hermes" ]; then
        log_warn "Cannot link hermes: $command_link_dir/hermes is a directory."
        log_info "Move it aside and re-run this script to create the hermes command."
        return 0
    fi
    if [ "$HERMES_BIN" -ef "$command_link_dir/hermes" ]; then
        log_info "hermes is already available at $command_link_display_dir/hermes"
    else
        ln -sfn "$HERMES_BIN" "$command_link_dir/hermes" 2>/dev/null || {
            log_warn "Could not link $command_link_display_dir/hermes; add it manually after fixing permissions."
            return 0
        }
        log_success "Symlinked hermes → $command_link_display_dir/hermes"
    fi

    if [ "$DISTRO" = "termux" ]; then
        export PATH="$command_link_dir:$PATH"
        log_info "$command_link_display_dir is the native Termux command path"
        log_success "hermes command ready"
        return 0
    fi

    # Check if ~/.local/bin is on PATH; if not, add it to shell config.
    # Detect the user's actual login shell (not the shell running this script,
    # which is always bash when piped from curl).
    if ! printf '%s\n' "$PATH" | tr ':' '\n' | grep -qxF -- "$command_link_dir"; then
        SHELL_CONFIGS=()
        IS_FISH=false
        local bash_login_extra=""
        local home_dir="$HOME"
        while [ "$home_dir" != "/" ] && [ "${home_dir%/}" != "$home_dir" ]; do
            home_dir="${home_dir%/}"
        done
        local zsh_dir="$home_dir"
        if [ -n "${ZDOTDIR:-}" ] && [ "${ZDOTDIR#/}" != "$ZDOTDIR" ]; then
            zsh_dir="$ZDOTDIR"
            while [ "$zsh_dir" != "/" ] && [ "${zsh_dir%/}" != "$zsh_dir" ]; do
                zsh_dir="${zsh_dir%/}"
            done
        fi
        local zshrc_file="${zsh_dir%/}/.zshrc"
        local zprofile_file="${zsh_dir%/}/.zprofile"
        LOGIN_SHELL="$(basename "${SHELL:-/bin/bash}")"
        case "$LOGIN_SHELL" in
            zsh)
                local zsh_rc_display="~/.zshrc"
                if [ "$zsh_dir" != "$home_dir" ]; then
                    zsh_rc_display="$zshrc_file"
                fi
                if [ -f "$zshrc_file" ]; then
                    SHELL_CONFIGS+=("$zshrc_file")
                elif [ -e "$zshrc_file" ] || [ -L "$zshrc_file" ]; then
                    log_warn "Skipping $zshrc_file: not a regular file"
                elif { [ -d "$zsh_dir" ] || mkdir -p "$zsh_dir" 2>/dev/null; } && touch "$zshrc_file" 2>/dev/null; then
                    # Interactive Zsh reads $ZDOTDIR/.zshrc (or ~/.zshrc), not .zprofile.
                    SHELL_CONFIGS+=("$zshrc_file")
                else
                    log_warn "Could not create $zsh_rc_display; add ~/.local/bin to PATH there if needed."
                fi
                [ -f "$zprofile_file" ] && SHELL_CONFIGS+=("$zprofile_file")
                ;;
            bash)
                if [ -f "$HOME/.bashrc" ]; then
                    SHELL_CONFIGS+=("$HOME/.bashrc")
                elif [ -e "$HOME/.bashrc" ] || [ -L "$HOME/.bashrc" ]; then
                    log_warn "Skipping $HOME/.bashrc: not a regular file"
                elif touch "$HOME/.bashrc" 2>/dev/null; then
                    # Interactive Bash reads ~/.bashrc, not the login files below.
                    SHELL_CONFIGS+=("$HOME/.bashrc")
                else
                    log_warn "Could not create ~/.bashrc; add ~/.local/bin to PATH there if needed."
                fi
                if [ -f "$HOME/.bash_profile" ]; then
                    SHELL_CONFIGS+=("$HOME/.bash_profile")
                elif [ -f "$HOME/.bash_login" ]; then
                    if [ -w "$HOME/.bash_login" ]; then
                        bash_login_extra="$HOME/.bash_login"
                    else
                        log_warn "Could not update ~/.bash_login; add ~/.local/bin to PATH there if needed."
                    fi
                elif { [ -e "$HOME/.profile" ] || [ -L "$HOME/.profile" ]; } && [ ! -f "$HOME/.profile" ]; then
                    log_warn "Skipping $HOME/.profile: not a regular file"
                elif [ ! -f "$HOME/.profile" ]; then
                    # Use the lowest-precedence login file for a fresh Bash home.
                    bash_login_extra="$HOME/.profile"
                fi
                if [ -n "$bash_login_extra" ]; then
                    SHELL_CONFIGS+=("$bash_login_extra")
                fi
                ;;
            fish)
                # fish uses ~/.config/fish/config.fish and fish_add_path — not export PATH=
                IS_FISH=true
                if [ -n "${XDG_CONFIG_HOME:-}" ] && [ "${XDG_CONFIG_HOME#/}" != "$XDG_CONFIG_HOME" ]; then
                    FISH_CONFIG="${XDG_CONFIG_HOME%/}/fish/config.fish"
                else
                    FISH_CONFIG="$HOME/.config/fish/config.fish"
                fi
                mkdir -p "$(dirname "$FISH_CONFIG")" 2>/dev/null || true
                if [ ! -e "$FISH_CONFIG" ] && [ ! -L "$FISH_CONFIG" ]; then
                    touch "$FISH_CONFIG" 2>/dev/null || true
                fi
                ;;
            *)
                [ -f "$HOME/.bashrc" ] && SHELL_CONFIGS+=("$HOME/.bashrc")
                [ -f "$zshrc_file" ] && SHELL_CONFIGS+=("$zshrc_file")
                ;;
        esac
        # Also ensure ~/.profile has it (sourced by login shells on
        # Ubuntu/Debian/WSL even when ~/.bashrc is skipped)
        [ "$IS_FISH" = "false" ] && [ -f "$HOME/.profile" ] && SHELL_CONFIGS+=("$HOME/.profile")

        PATH_LINE='export PATH="$HOME/.local/bin:$PATH"'
        PATH_HANDLED=false

        # Grouped so a failing redirect (read-only file, missing parent
        # directory, full disk) only warns instead of aborting under set -e.
        _append_path_entry() {
            local config_file="$1"
            if [ "$config_file" = "$bash_login_extra" ]; then
                # An earlier sourced config may already have added this entry.
                {
                    echo "" >> "$config_file" \
                        && echo "# Hermes Agent — ensure ~/.local/bin is on PATH" >> "$config_file" \
                        && printf '%s\n' \
                            'case ":$PATH:" in' \
                            '    *":$HOME/.local/bin:"*) ;;' \
                            "    *) $PATH_LINE ;;" \
                            'esac' >> "$config_file"
                } 2>/dev/null
            else
                {
                    echo "" >> "$config_file" \
                        && echo "# Hermes Agent — ensure ~/.local/bin is on PATH" >> "$config_file" \
                        && echo "$PATH_LINE" >> "$config_file"
                } 2>/dev/null
            fi
        }

        for SHELL_CONFIG in "${SHELL_CONFIGS[@]}"; do
            if { [ -e "$SHELL_CONFIG" ] || [ -L "$SHELL_CONFIG" ]; } && [ ! -f "$SHELL_CONFIG" ]; then
                log_warn "Skipping $SHELL_CONFIG: not a regular file"
                continue
            fi
            if ! config_has_path_entry "$SHELL_CONFIG" ".local/bin"; then
                if [ -e "$SHELL_CONFIG" ] && [ ! -w "$SHELL_CONFIG" ]; then
                    log_warn "Could not update $SHELL_CONFIG; add ~/.local/bin to PATH there if needed."
                    continue
                fi
                if [ ! -e "$SHELL_CONFIG" ] && [ ! -w "$(dirname "$SHELL_CONFIG")" ]; then
                    log_warn "Could not create $SHELL_CONFIG; add ~/.local/bin to PATH there if needed."
                    continue
                fi
                if ! _append_path_entry "$SHELL_CONFIG"; then
                    log_warn "Could not update $SHELL_CONFIG; add ~/.local/bin to PATH there if needed."
                    continue
                fi
                log_success "Added ~/.local/bin to PATH in $SHELL_CONFIG"
            fi
            PATH_HANDLED=true
            HERMES_PATH_CONFIGS+=("$SHELL_CONFIG")
        done

        # fish uses fish_add_path instead of export PATH=...
        if [ "$IS_FISH" = "true" ]; then
            if { [ -e "$FISH_CONFIG" ] || [ -L "$FISH_CONFIG" ]; } && [ ! -f "$FISH_CONFIG" ]; then
                log_warn "Skipping $FISH_CONFIG: not a regular file"
            elif ! grep -v '^[[:space:]]*#' "$FISH_CONFIG" 2>/dev/null | grep -qE '(^|[[:space:];&|(])fish_add_path[[:space:]]+([^#;&|]*[=:"'\''[:space:]})])?(\$HOME|\$\{HOME\}|~|/home/[^/:[:space:]#&|)]+|/Users/[^/:[:space:]#&|)]+|/root)/\.local/bin/?($|\\$|["'\''[:space:];&#|)$])'; then
                if [ ! -w "$FISH_CONFIG" ] || [ ! -w "$(dirname "$FISH_CONFIG")" ]; then
                    log_warn "Could not update $FISH_CONFIG; add fish_add_path manually."
                elif ! {
                    echo "" >> "$FISH_CONFIG" \
                        && echo "# Hermes Agent — ensure ~/.local/bin is on PATH" >> "$FISH_CONFIG" \
                        && echo 'fish_add_path "$HOME/.local/bin"' >> "$FISH_CONFIG"
                } 2>/dev/null; then
                    log_warn "Could not update $FISH_CONFIG; add fish_add_path manually."
                else
                    log_success "Added ~/.local/bin to PATH in $FISH_CONFIG"
                    PATH_HANDLED=true
                    HERMES_PATH_CONFIGS+=("$FISH_CONFIG")
                fi
            else
                PATH_HANDLED=true
                HERMES_PATH_CONFIGS+=("$FISH_CONFIG")
            fi
        fi

        if [ "$PATH_HANDLED" != true ]; then
            log_warn "Could not update any shell config to add ~/.local/bin to PATH"
            log_info "Add manually: $PATH_LINE"
        fi
    else
        HERMES_PATH_ON_PATH=true
        log_info "~/.local/bin already on PATH"
    fi

    # Export for current session so hermes works immediately
    export PATH="$command_link_dir:$PATH"

    log_success "hermes command ready"
}

_replace_env_file() {
    local src="$1"
    local dst="$2"
    local py=""

    if [ "${USE_VENV:-true}" = true ] && [ -x "$INSTALL_DIR/venv/bin/python" ]; then
        py="$INSTALL_DIR/venv/bin/python"
    elif [ -n "${PYTHON_PATH:-}" ] && [ -x "$PYTHON_PATH" ]; then
        py="$PYTHON_PATH"
    elif command -v python3 >/dev/null 2>&1; then
        py="$(command -v python3)"
    elif command -v python >/dev/null 2>&1; then
        py="$(command -v python)"
    fi

    if [ -n "$py" ]; then
        # Another process can finish setup while this template is being staged.
        # Only dangling links and links to directories are replacement targets.
        "$py" -I -c '
import errno, os, sys

src, dst = sys.argv[1:]
if os.path.islink(dst) and (not os.path.exists(dst) or os.path.isdir(dst)):
    os.replace(src, dst)
else:
    try:
        os.link(src, dst)
    except OSError as exc:
        # Leave the stage for mv -n on filesystems without hard links.
        if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.ENOSYS):
            sys.exit(str(exc))
    else:
        os.unlink(src)
' "$src" "$dst" || return 1
        [ -e "$src" ] || return 0
    fi

    local option=-n
    if [ -L "$dst" ] && { [ ! -e "$dst" ] || [ -d "$dst" ]; }; then
        option=-f
    fi
    if mv --version 2>/dev/null | grep -qi 'GNU'; then
        mv "$option" -T "$src" "$dst" || return 1
    else
        # Without -T, a directory created at dst can receive the template
        # as a child. Give it its final name privately and move to the parent.
        local stage
        stage="$(mktemp -d "$src.XXXXXXXX")" || return 1
        TMP_PATHS+=("$stage")
        mv "$src" "$stage/${dst##*/}" || return 1
        src="$stage/${dst##*/}"
        if [ "$option" = -f ] && [ -L "$dst" ] && { [ ! -e "$dst" ] || [ -d "$dst" ]; }; then
            rm -f "$dst" || return 1
        fi
        mv -n "$src" "${dst%/*}/" || return 1
    fi
    # mv -n can report success even when the destination was already occupied.
    [ ! -e "$src" ]
}

_copy_bundled_skills() (
    local destination="$1" stage entries
    # A partial copy looks like personal content and prevents a clean retry.
    stage="$(mktemp -d "$destination/.hermes-copy.XXXXXXXX")" || return 1
    # cp can preserve read-only directory modes. Only change directories in
    # our staging tree, without following any bundled symlinks.
    trap '
        find "$stage" -type d -exec chmod u+rwx {} +
        rm -rf -- "$stage"
    ' EXIT
    cp -r "$INSTALL_DIR/skills/"* "$stage/" || return 1

    # Do not merge with personal entries added during the copy.
    entries="$(find "$destination/." ! -name . -prune ! -name .bundled_manifest \
        ! -name "${stage##*/}" -print)" || return 1
    [ -z "$entries" ] || return 1

    # mv -n can skip a name and still succeed. Confirm nothing was skipped.
    mv -n "$stage/"* "$destination/" || return 1
    rmdir "$stage" || return 1
    trap - EXIT
)

copy_config_templates() {
    log_info "Setting up configuration files..."

    # Create the selected data directory independently of the checkout.
    mkdir -p "$HERMES_HOME"/{cron,sessions,logs,pairing,hooks,image_cache,audio_cache,memories,skills}

    local home_label="${HERMES_HOME%/}"
    if [[ "$home_label" == "${HOME%/}/.hermes" ]]; then
        home_label='~/.hermes'
    fi
    local env_file="$HERMES_HOME/.env"
    if [ -f "$env_file" ]; then
        if [ ! -L "$env_file" ]; then
            local env_mode
            if ! env_mode="$(stat -c '%a' "$env_file" 2>/dev/null || stat -f '%OLp' "$env_file" 2>/dev/null)" \
                || ! [[ "$env_mode" =~ ^[0-7]+$ ]]; then
                log_error "Could not read permissions on $env_file"
                return 1
            fi
            if (( 8#$env_mode & 077 )); then
                if ! chmod go-rwx "$env_file"; then
                    log_error "Could not restrict permissions on $env_file"
                    return 1
                fi
                log_warn "Restricted permissions on $env_file by removing group and other access"
            fi
        fi
        log_info "$home_label/.env already exists, keeping it"
    elif [ ! -e "$env_file" ] || { [ -L "$env_file" ] && [ -d "$env_file" ]; }; then
        local env_tmp created_message="Created $home_label/.env"
        if ! env_tmp="$(umask 077 && mktemp "$env_file.XXXXXX")"; then
            log_error "Could not stage a private .env file in $HERMES_HOME"
            return 1
        fi
        TMP_PATHS+=("$env_tmp")
        if [ -f "$INSTALL_DIR/.env.example" ]; then
            if ! cat "$INSTALL_DIR/.env.example" > "$env_tmp"; then
                rm -f "$env_tmp"
                return 1
            fi
            created_message="Created $home_label/.env from template"
        fi
        # Rename the directory entry itself on every platform, including when
        # .env is a symlink to a directory that mv would treat as a destination.
        if ! chmod 600 "$env_tmp" || ! _replace_env_file "$env_tmp" "$env_file"; then
            rm -f "$env_tmp"
            log_error "Could not install a private .env file at $env_file"
            return 1
        fi
        log_success "$created_message"
    else
        log_error "Cannot set up $env_file: expected a regular file, found an unsupported path"
        return 1
    fi

    # Create config.yaml privately (0600), replacing
    # dangling or directory symlinks atomically and rejecting non-regular paths.
    local config_file="$HERMES_HOME/config.yaml"
    if [ -f "$config_file" ]; then
        log_info "$home_label/config.yaml already exists, keeping it"
    elif [ ! -e "$config_file" ] || { [ -L "$config_file" ] && [ -d "$config_file" ]; }; then
        if [ -f "$INSTALL_DIR/cli-config.yaml.example" ]; then
            local config_tmp
            if ! config_tmp="$(umask 077 && mktemp "$HERMES_HOME/.config.yaml.XXXXXX")"; then
                log_error "Could not stage a private config.yaml file in $HERMES_HOME"
                return 1
            fi
            TMP_PATHS+=("$config_tmp")
            if ! cat "$INSTALL_DIR/cli-config.yaml.example" > "$config_tmp"; then
                rm -f "$config_tmp"
                return 1
            fi
            if ! chmod 600 "$config_tmp" || ! _replace_env_file "$config_tmp" "$config_file"; then
                rm -f "$config_tmp"
                log_error "Could not install a private config.yaml file at $config_file"
                return 1
            fi
            log_success "Created $home_label/config.yaml from template"
        elif [ -L "$config_file" ] && [ -d "$config_file" ]; then
            log_error "Cannot set up $config_file: expected a regular file, found an unsupported path"
            return 1
        fi
    else
        log_error "Cannot set up $config_file: expected a regular file, found an unsupported path"
        return 1
    fi

    # Create SOUL.md privately (0600), replacing dangling or directory symlinks
    # atomically and rejecting non-regular paths.
    local soul_file="$HERMES_HOME/SOUL.md"
    if [ -f "$soul_file" ]; then
        :
    elif [ ! -e "$soul_file" ] || { [ -L "$soul_file" ] && [ -d "$soul_file" ]; }; then
        local soul_tmp
        if ! soul_tmp="$(umask 077 && mktemp "$HERMES_HOME/.SOUL.md.XXXXXX")"; then
            log_error "Could not stage a private SOUL.md file in $HERMES_HOME"
            return 1
        fi
        TMP_PATHS+=("$soul_tmp")
        cat > "$soul_tmp" << 'SOUL_EOF' || { rm -f "$soul_tmp"; return 1; }
# Hermes Agent Persona

<!--
This file defines the agent's personality and tone.
The agent will embody whatever you write here.
Edit this to customize how Hermes communicates with you.

Examples:
  - "You are a warm, playful assistant who uses kaomoji occasionally."
  - "You are a concise technical expert. No fluff, just facts."
  - "You speak like a friendly coworker who happens to know everything."

This file is loaded fresh each message -- no restart needed.
Delete the contents (or this file) to use the default personality.
-->
SOUL_EOF
        if ! chmod 600 "$soul_tmp" || ! _replace_env_file "$soul_tmp" "$soul_file"; then
            rm -f "$soul_tmp"
            log_error "Could not install a private SOUL.md file at $soul_file"
            return 1
        fi
        log_success "Created $home_label/SOUL.md (edit to customize personality)"
    else
        log_error "Cannot set up $soul_file: expected a regular file, found an unsupported path"
        return 1
    fi

    log_success "Configuration directory ready: $home_label/"

    # Seed bundled skills into the selected home (manifest-based, one-time per skill)
    log_info "Syncing bundled skills to $home_label/skills/ ..."
    local sync_python="$INSTALL_DIR/venv/bin/python"
    if [ "$USE_VENV" = false ]; then
        sync_python="$PYTHON_PATH"
    fi
    if "$sync_python" "$INSTALL_DIR/tools/skills_sync.py" 2>/dev/null; then
        log_success "Skills synced to $home_label/skills/"
    elif [ -d "$INSTALL_DIR/skills" ]; then
        # A plain copy cannot merge personal edits. Inspect only direct entries
        # and ignore the exact manifest name, never parts of other names.
        local skills_dir="$HERMES_HOME/skills" entries
        if ! entries="$(find "$skills_dir/." ! -name . -prune ! -name .bundled_manifest -print)"; then
            log_warn "Could not inspect $skills_dir. Skipping the bundled skill copy."
        elif [ -z "$entries" ]; then
            if _copy_bundled_skills "$skills_dir"; then
                log_success "Skills copied to $skills_dir/"
            else
                log_warn "Could not copy bundled skills to $skills_dir. Check for a partial copy."
            fi
        fi
    fi
}

install_node_deps() {
    if [ "$HAS_NODE" = false ]; then
        log_info "Skipping Node.js dependencies (Node not installed)"
        return 0
    fi

    if [ "$INSTALL_MINIMAL" = true ]; then
        log_info "Skipping Node.js/browser dependencies (minimal install)"
        log_info "Tip: use --full flag to install browser tools, Playwright, WhatsApp bridge, TUI"
        return 0
    fi

    if [ "$DISTRO" = "termux" ]; then
        log_info "Skipping automatic Node/browser dependency setup on Termux"
        log_info "Browser automation is not part of the tested Termux install path yet."
        log_info "If you want to experiment manually later, run: cd $INSTALL_DIR && npm install"
        return 0
    fi

    if [ -f "$INSTALL_DIR/package.json" ]; then
        # Let npx inherit the mirror without changing the user's npmrc.
        local -x npm_config_registry="$NPM_REGISTRY"

        log_info "Installing Node.js dependencies (browser tools)..."
        cd "$INSTALL_DIR"
        if npm install --registry="$NPM_REGISTRY" --silent 2>/dev/null; then
            log_success "Node.js dependencies installed"
        else
            log_warn "npm install failed (browser tools may not work)"
            log_info "Retry manually: cd $INSTALL_DIR && npm install --registry=$NPM_REGISTRY"
        fi

        # Install WhatsApp Bridge dependencies if present.
        # NOTE: @whiskeysockets/baileys is fetched directly from GitHub (not npm registry),
        # so --registry mirror does NOT help. Use a timeout when available to avoid hanging.
        if [ -f "$INSTALL_DIR/scripts/whatsapp-bridge/package.json" ]; then
            local -a bridge_timeout=()
            if command -v timeout >/dev/null 2>&1; then
                bridge_timeout=(timeout 120)
            elif command -v gtimeout >/dev/null 2>&1; then
                bridge_timeout=(gtimeout 120)
            fi
            if [ "${#bridge_timeout[@]}" -gt 0 ]; then
                log_info "Installing WhatsApp Bridge dependencies (timeout 120s)..."
            else
                log_info "Installing WhatsApp Bridge dependencies (no timeout command available)..."
            fi
            log_warn "Note: WhatsApp Bridge has a GitHub dependency (@whiskeysockets/baileys)."
            log_warn "This step may be slow or fail in environments with restricted GitHub access."
            cd "$INSTALL_DIR/scripts/whatsapp-bridge"
            if "${bridge_timeout[@]}" npm install --registry="$NPM_REGISTRY" --silent 2>/dev/null; then
                log_success "WhatsApp Bridge dependencies installed"
            else
                log_warn "WhatsApp Bridge npm install timed out or failed (WhatsApp tools will not work)"
                log_info "To install manually when GitHub is accessible:"
                log_info "  cd $INSTALL_DIR/scripts/whatsapp-bridge && npm install"
            fi
            cd "$INSTALL_DIR"
        fi

        # Install Playwright browser + system dependencies.
        # Playwright's --with-deps only supports apt-based systems natively.
        # For Arch/Manjaro we install the system libs via pacman first.
        # Other systems must install Chromium dependencies manually.
        export PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright
        log_info "Using Playwright mirror: $PLAYWRIGHT_DOWNLOAD_HOST"
        log_info "Installing browser engine (Playwright Chromium)..."
        local playwright_ok=false
        case "$DISTRO" in
            ubuntu|debian|raspbian|pop|linuxmint|elementary|zorin|kali|parrot|neon|devuan|mx|deepin)
                log_info "Playwright may request sudo to install browser system dependencies (shared libraries)."
                log_info "This is standard Playwright setup — Hermes itself does not require root access."
                if cd "$INSTALL_DIR" && npx --yes playwright install --with-deps chromium 2>/dev/null; then
                    playwright_ok=true
                else
                    log_warn "Playwright browser installation failed — browser tools will not work."
                    log_warn "Try running manually: cd $INSTALL_DIR && npx --yes playwright install --with-deps chromium"
                fi
                ;;
            arch|manjaro|endeavouros|garuda|artix|arcolinux)
                if command -v pacman &> /dev/null; then
                    log_info "Arch/Manjaro detected — installing Chromium system dependencies via pacman..."
                    if command -v sudo &> /dev/null && sudo -n true 2>/dev/null; then
                        sudo NEEDRESTART_MODE=a pacman -S --noconfirm --needed \
                            nss atk at-spi2-core cups libdrm libxkbcommon mesa pango cairo alsa-lib >/dev/null 2>&1 || true
                    elif [ "$(id -u)" -eq 0 ]; then
                        pacman -S --noconfirm --needed \
                            nss atk at-spi2-core cups libdrm libxkbcommon mesa pango cairo alsa-lib >/dev/null 2>&1 || true
                    else
                        log_warn "Cannot install browser deps without sudo. Run manually:"
                        log_warn "  sudo pacman -S nss atk at-spi2-core cups libdrm libxkbcommon mesa pango cairo alsa-lib"
                    fi
                fi
                if cd "$INSTALL_DIR" && npx --yes playwright install chromium 2>/dev/null; then
                    playwright_ok=true
                else
                    log_warn "Playwright browser installation failed — browser tools will not work."
                fi
                ;;
            fedora|rhel|centos|rocky|alma|almalinux|alinux|anolis|amzn|ol|oracle|scientific|cloudlinux)
                log_warn "Playwright does not support automatic dependency installation on RPM-based systems."
                log_info "Install Chromium system dependencies manually before using browser tools:"
                log_info "  sudo dnf install nss atk at-spi2-core cups-libs libdrm libxkbcommon mesa-libgbm pango cairo alsa-lib"
                if cd "$INSTALL_DIR" && npx --yes playwright install chromium 2>/dev/null; then
                    playwright_ok=true
                else
                    log_warn "Playwright browser installation failed — install dependencies above and retry."
                    log_info "Retry: export PLAYWRIGHT_DOWNLOAD_HOST=$PLAYWRIGHT_DOWNLOAD_HOST && cd $INSTALL_DIR && npx --yes playwright install chromium"
                fi
                ;;
            opensuse*|sles)
                log_warn "Playwright does not support automatic dependency installation on zypper-based systems."
                log_info "Install Chromium system dependencies manually before using browser tools:"
                log_info "  sudo zypper install mozilla-nss libatk-1_0-0 at-spi2-core cups-libs libdrm2 libxkbcommon0 Mesa-libgbm1 pango cairo libasound2"
                if cd "$INSTALL_DIR" && npx --yes playwright install chromium 2>/dev/null; then
                    playwright_ok=true
                else
                    log_warn "Playwright browser installation failed — install dependencies above and retry."
                fi
                ;;
            *)
                log_warn "Playwright does not support automatic dependency installation on $DISTRO."
                log_info "Install Chromium/browser system dependencies for your distribution, then run:"
                log_info "  cd $INSTALL_DIR && npx --yes playwright install chromium"
                log_info "Browser tools will not work until dependencies are installed."
                if cd "$INSTALL_DIR" && npx --yes playwright install chromium 2>/dev/null; then
                    playwright_ok=true
                else
                    log_warn "Playwright browser installation failed (run 'npx playwright install chromium' manually later)"
                fi
                ;;
        esac
        if [ "$playwright_ok" = true ]; then
            log_success "Browser engine setup complete"
        fi
    fi

    # Install TUI dependencies
    if [ -f "$INSTALL_DIR/ui-tui/package.json" ]; then
        log_info "Installing TUI dependencies..."
        cd "$INSTALL_DIR/ui-tui"
        if npm install --registry="$NPM_REGISTRY" --silent 2>/dev/null; then
            log_success "TUI dependencies installed"
        else
            log_warn "TUI npm install failed (hermes --tui may not work)"
            log_info "Retry manually: cd $INSTALL_DIR/ui-tui && npm install --registry=$NPM_REGISTRY"
        fi
    fi


}

run_setup_wizard() {
    if [ "$RUN_SETUP" = false ]; then
        log_info "Setup wizard skipped (run with --with-setup to configure interactively, or run $HERMES_CLI_HINT setup later)"
        return 0
    fi

    # The setup wizard reads from /dev/tty, so it works even when the
    # install script itself is piped (curl | bash). Only skip if no
    # terminal is available at all (e.g. Docker build, CI).
    if ! can_use_tty; then
        log_info "Setup wizard skipped (no terminal available). Run $HERMES_CLI_HINT setup after install."
        return 0
    fi

    echo ""
    log_info "Starting setup wizard..."
    echo ""

    cd "$INSTALL_DIR"

    # Run setup with the same interpreter used to install Hermes.
    # Redirect stdin from /dev/tty so interactive prompts work when piped from curl.
    if [ "$USE_VENV" = true ]; then
        "$INSTALL_DIR/venv/bin/python" -m hermes_cli.main setup < /dev/tty
    else
        "$PYTHON_PATH" -m hermes_cli.main setup < /dev/tty
    fi
}

_read_env_value() {
    local env_file="$1"
    local target_key="$2"
    local value=""
    local line key raw_val rest parsed i ch next_ch closed

    if [ ! -f "$env_file" ] || [ ! -r "$env_file" ]; then
        return 0
    fi

    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        line="${line#"${line%%[![:space:]]*}"}"
        case "$line" in
            ''|'#'*) continue ;;
            export[[:space:]]*)
                line="${line#export}"
                line="${line#"${line%%[![:space:]]*}"}"
                ;;
        esac
        case "$line" in
            *=*) ;;
            *) continue ;;
        esac

        key="${line%%=*}"
        key="${key%"${key##*[![:space:]]}"}"
        if [ "$key" != "$target_key" ]; then
            continue
        fi

        raw_val="${line#*=}"
        raw_val="${raw_val#"${raw_val%%[![:space:]]*}"}"

        case "$raw_val" in
            \"*)
                parsed=""
                closed=false
                rest="${raw_val#\"}"
                i=0
                while [ "$i" -lt "${#rest}" ]; do
                    ch="${rest:i:1}"
                    if [ "$ch" = "\\" ] && [ $((i + 1)) -lt "${#rest}" ]; then
                        next_ch="${rest:$((i + 1)):1}"
                        if [ "$next_ch" = "\"" ] || [ "$next_ch" = "\\" ]; then
                            parsed="${parsed}${next_ch}"
                            i=$((i + 2))
                            continue
                        fi
                    fi
                    if [ "$ch" = "\"" ]; then
                        rest="${rest:$((i + 1))}"
                        rest="${rest#"${rest%%[![:space:]]*}"}"
                        case "$rest" in
                            ''|'#'*) closed=true ;;
                        esac
                        break
                    fi
                    parsed="${parsed}${ch}"
                    i=$((i + 1))
                done
                if [ "$closed" = true ]; then
                    value="$parsed"
                else
                    value="${raw_val%"${raw_val##*[![:space:]]}"}"
                fi
                ;;
            \'*)
                rest="${raw_val#\'}"
                case "$rest" in
                    *\'*)
                        parsed="${rest%%\'*}"
                        rest="${rest#*\'}"
                        rest="${rest#"${rest%%[![:space:]]*}"}"
                        case "$rest" in
                            ''|'#'*) value="$parsed" ;;
                            *) value="${raw_val%"${raw_val##*[![:space:]]}"}" ;;
                        esac
                        ;;
                    *)
                        value="${raw_val%"${raw_val##*[![:space:]]}"}"
                        ;;
                esac
                ;;
            \#*)
                value=""
                ;;
            *)
                parsed="${raw_val%%[[:space:]]#*}"
                value="${parsed%"${parsed##*[![:space:]]}"}"
                ;;
        esac
    done < "$env_file"

    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    printf '%s' "$value"
}

_is_env_enabled() {
    # Use case patterns (not ${var,,}) so this works on bash 3.2 (macOS /bin/bash).
    case "${1:-}" in
        [tT][rR][uU][eE]|1|[yY][eE][sS]|[oO][nN]) return 0 ;;
        *) return 1 ;;
    esac
}

maybe_start_gateway() {
    # Check if any messaging platform tokens or WhatsApp were configured
    ENV_FILE="$HERMES_HOME/.env"
    if [ ! -f "$ENV_FILE" ]; then
        return 0
    fi

    HAS_MESSAGING=false
    for VAR in TELEGRAM_BOT_TOKEN DISCORD_BOT_TOKEN SLACK_BOT_TOKEN SLACK_APP_TOKEN DINGTALK_CLIENT_ID DINGTALK_CLIENT_SECRET FEISHU_APP_ID FEISHU_APP_SECRET WECOM_BOT_ID WECOM_SECRET; do
        VAL="$(_read_env_value "$ENV_FILE" "$VAR")"
        if [ -n "$VAL" ] && [ "$VAL" != "your-token-here" ]; then
            HAS_MESSAGING=true
            break
        fi
    done

    WHATSAPP_VAL="$(_read_env_value "$ENV_FILE" "WHATSAPP_ENABLED")"
    if _is_env_enabled "$WHATSAPP_VAL"; then
        HAS_MESSAGING=true
    fi

    if [ "$HAS_MESSAGING" = false ]; then
        return 0
    fi

    echo ""
    log_info "Messaging platform token detected!"
    log_info "The gateway needs to be running for Hermes to send/receive messages."

    # If WhatsApp is enabled and no session exists yet, run foreground first for QR scan
    WHATSAPP_SESSION="$HERMES_HOME/whatsapp/session/creds.json"
    if _is_env_enabled "$WHATSAPP_VAL" && [ ! -f "$WHATSAPP_SESSION" ]; then
        if [ "$IS_INTERACTIVE" = true ]; then
            echo ""
            log_info "WhatsApp is enabled but not yet paired."
            log_info "Running 'hermes whatsapp' to pair via QR code..."
            echo ""
            if prompt_yes_no "Pair WhatsApp now?" "yes"; then
                HERMES_CMD="$(get_hermes_command_path)"
                "$HERMES_CMD" whatsapp || true
            fi
        else
            log_info "WhatsApp pairing skipped (non-interactive). Run $HERMES_CLI_HINT whatsapp to pair."
        fi
    fi

    if ! can_use_tty; then
        log_info "Gateway setup skipped (no terminal available). Run $HERMES_CLI_HINT gateway install later."
        return 0
    fi

    echo ""
    local should_install_gateway=false
    if [ "$DISTRO" = "termux" ]; then
        if prompt_yes_no "Would you like to start the gateway in the background?" "yes"; then
            should_install_gateway=true
        fi
    else
        if prompt_yes_no "Would you like to install the gateway as a background service?" "yes"; then
            should_install_gateway=true
        fi
    fi

    if [ "$should_install_gateway" = true ]; then
        # kill -0 also succeeds for an unreaped zombie, so a launcher that
        # exited immediately (missing or unusable entry point) would still
        # look alive.
        # Existing gateway harnesses keep a short PATH. Prefer PATH tools, then
        # the absolute locations those harnesses still allow, and do not abort
        # when sleep, ps, or tr are absent.
        gateway_pause() {
            if command -v sleep >/dev/null 2>&1; then
                sleep 2
            elif [ -x /bin/sleep ]; then
                /bin/sleep 2
            elif [ -x /usr/bin/sleep ]; then
                /usr/bin/sleep 2
            fi
        }
        gateway_process_is_live() {
            local pid="$1" stat_line="" state="" ps_bin=""
            kill -0 "$pid" 2>/dev/null || return 1
            if [ -r "/proc/$pid/stat" ]; then
                IFS= read -r stat_line < "/proc/$pid/stat" || return 1
                state="${stat_line##*) }"
                state="${state%% *}"
            else
                if command -v ps >/dev/null 2>&1; then
                    ps_bin="ps"
                elif [ -x /bin/ps ]; then
                    ps_bin="/bin/ps"
                elif [ -x /usr/bin/ps ]; then
                    ps_bin="/usr/bin/ps"
                else
                    return 0
                fi
                state="$("$ps_bin" -o stat= -p "$pid" 2>/dev/null || true)"
                state="${state//[[:space:]]/}"
                [ -n "$state" ] || return 1
            fi
            case "$state" in
                Z*) return 1 ;;
            esac
            return 0
        }
        gateway_systemd_user_available() {
            command -v systemctl >/dev/null 2>&1 || return 1
            systemctl --user show-environment </dev/null >/dev/null 2>&1
        }

        HERMES_CMD="$(get_hermes_command_path)"

        if [ "$DISTRO" != "termux" ] && gateway_systemd_user_available; then
            log_info "Installing systemd service..."
            if "$HERMES_CMD" gateway install 2>/dev/null; then
                log_success "Gateway service installed"
                if "$HERMES_CMD" gateway start 2>/dev/null; then
                    log_success "Gateway started! Your bot is now online."
                else
                    log_warn "Service installed but failed to start. Try: $HERMES_CLI_HINT gateway start"
                fi
            else
                log_warn "Systemd install failed. You can start manually: $HERMES_CLI_HINT gateway"
            fi
        else
            if [ "$DISTRO" = "termux" ]; then
                log_info "Termux detected — starting gateway in best-effort background mode..."
            elif command -v systemctl >/dev/null 2>&1; then
                log_info "systemd user session not available — starting gateway in background..."
            else
                log_info "systemd not available — starting gateway in background..."
            fi
            nohup "$HERMES_CMD" gateway > "$HERMES_HOME/logs/gateway.log" 2>&1 &
            GATEWAY_PID=$!
            gateway_pause
            if ! gateway_process_is_live "$GATEWAY_PID"; then
                log_warn "Gateway did not start (PID $GATEWAY_PID). Check ${HERMES_HOME%/}/logs/gateway.log"
                log_info "Start it later with: $HERMES_CLI_HINT gateway"
                return 0
            fi
            log_success "Gateway started (PID $GATEWAY_PID). Logs: ${HERMES_HOME%/}/logs/gateway.log"
            log_info "To stop: kill $GATEWAY_PID"
            log_info "To restart later: $HERMES_CLI_HINT gateway"
            if [ "$DISTRO" = "termux" ]; then
                log_warn "Android may stop background processes when Termux is suspended or the system reclaims resources."
            fi
        fi
    else
        log_info "Skipped. Start the gateway later with: $HERMES_CLI_HINT gateway"
    fi
}

find_tokenless_adapter_dir() {
    local candidates=(
        "${ANOLISA_TOKENLESS_ADAPTER_DIR:-}"
        "/usr/share/anolisa/adapters/tokenless"
        "$HOME/.local/share/anolisa/adapters/tokenless"
    )
    # Source tree layout relative to this script, following symlink chains.
    local script_dir source="${SCRIPT_PATH-${BASH_SOURCE[0]:-$0}}" dir target hops=0 read_source
    local original="$source"
    while [ -L "$source" ]; do
        [ "$hops" -lt 40 ] || break
        dir="$(CDPATH= cd -P -- "$(dirname -- "$source")" && pwd)" || break
        read_source="$source"
        [[ "$read_source" == -* ]] && read_source="./$read_source"
        target="$(readlink "$read_source" 2>/dev/null)" || break
        case "$target" in
            /*) source="$target" ;;
            *) source="$dir/$target" ;;
        esac
        hops=$((hops + 1))
    done
    if [ -n "$original" ]; then
        script_dir="$(CDPATH= cd -P -- "$(dirname -- "$source")" && pwd)" ||
            script_dir="$(CDPATH= cd -P -- "$(dirname -- "$original")" && pwd)"
        candidates+=("$script_dir/../../../../tokenless/adapters/tokenless")
    fi

    local first_incomplete=""
    for candidate in "${candidates[@]}"; do
        [ -n "$candidate" ] || continue
        [ -d "$candidate" ] && [ -f "$candidate/manifest.json" ] || continue
        if [ -f "$candidate/hermes/scripts/install.sh" ]; then
            printf '%s\n' "$candidate"
            return 0
        fi
        [ -n "$first_incomplete" ] || first_incomplete="$candidate"
    done
    if [ -n "$first_incomplete" ]; then
        printf '%s\n' "$first_incomplete"
        return 0
    fi
    return 1
}

install_tokenless_plugin() {
    if [ "$SKIP_TOKENLESS" = true ]; then
        log_info "Skipping tokenless plugin (--skip-tokenless)"
        return 0
    fi

    log_info "Installing tokenless Hermes plugin..."

    local adapter_dir
    adapter_dir="$(find_tokenless_adapter_dir)" || {
        log_warn "tokenless adapter not found — skipping tokenless plugin installation."
        log_info "Install tokenless first, then run: make -C src/tokenless hermes-install"
        return 0
    }

    local install_script="$adapter_dir/hermes/scripts/install.sh"
    if [ ! -f "$install_script" ]; then
        log_warn "tokenless install script not found: $install_script"
        return 0
    fi

    log_info "tokenless adapter: $adapter_dir"
    if ANOLISA_ADAPTER_DIR="$adapter_dir" \
       ANOLISA_COMPONENT="tokenless" \
       ANOLISA_TARGET="hermes" \
       HERMES_HOME="$HERMES_HOME" \
       bash "$install_script"; then
        log_success "tokenless Hermes plugin installed"
    else
        log_warn "tokenless plugin installation failed (non-fatal)"
        log_info "You can install it later with:"
        log_info "  ANOLISA_ADAPTER_DIR=$adapter_dir bash $install_script"
    fi
}

print_success() {
    echo ""
    printf '%s\n' "${GREEN}${BOLD}"
    echo "┌─────────────────────────────────────────────────────────┐"
    echo "│              ✓ Installation Complete!                   │"
    echo "└─────────────────────────────────────────────────────────┘"
    printf '%s\n' "${NC}"
    echo ""

    local home_label="${HERMES_HOME%/}" code_label="${INSTALL_DIR%/}"
    if [[ "$home_label" == "${HOME%/}/.hermes" ]]; then
        home_label='~/.hermes'
    fi
    if [[ "$code_label" == "${HOME%/}/.hermes/hermes-agent" ]]; then
        code_label='~/.hermes/hermes-agent'
    fi
    printf '%s\n' "${CYAN}${BOLD}📁 Your files:${NC}"
    echo ""
    printf '%s\n' "   ${YELLOW}Config:${NC}    $home_label/config.yaml"
    printf '%s\n' "   ${YELLOW}API Keys:${NC}  $home_label/.env"
    printf '%s\n' "   ${YELLOW}Data:${NC}      $home_label/cron/, sessions/, logs/"
    printf '%s\n' "   ${YELLOW}Code:${NC}      $code_label/"
    echo ""

    printf '%s\n' "${CYAN}─────────────────────────────────────────────────────────${NC}"
    echo ""
    printf '%s\n' "${CYAN}${BOLD}🚀 Commands:${NC}"
    echo ""
    printf '%s\n' "   ${GREEN}${HERMES_CLI_HINT}${NC}              Start chatting"
    printf '%s\n' "   ${GREEN}${HERMES_CLI_HINT} setup${NC}        Configure API keys & settings"
    printf '%s\n' "   ${GREEN}${HERMES_CLI_HINT} config${NC}       View/edit configuration"
    printf '%s\n' "   ${GREEN}${HERMES_CLI_HINT} config edit${NC}  Open config in editor"
    printf '%s\n' "   ${GREEN}${HERMES_CLI_HINT} gateway install${NC} Install gateway service (messaging + cron)"
    printf '%s\n' "   ${GREEN}${HERMES_CLI_HINT} update${NC}       Update to latest version"
    echo ""

    printf '%s\n' "${CYAN}─────────────────────────────────────────────────────────${NC}"
    echo ""
    if [ "$DISTRO" = "termux" ]; then
        printf '%s\n' "${YELLOW}⚡ 'hermes' was linked into $(get_command_link_display_dir), which is already on PATH in Termux.${NC}"
        echo ""
    elif [ "${#HERMES_PATH_CONFIGS[@]}" -gt 0 ]; then
        printf '%s\n' "${YELLOW}⚡ Reload your shell to use 'hermes' command:${NC}"
        echo ""
        local reload_config reload_home="$HOME" reload_prefix reload_value reload_rest reload_quoted reload_display
        while [ "$reload_home" != "/" ] && [ "${reload_home%/}" != "$reload_home" ]; do
            reload_home="${reload_home%/}"
        done
        [ "$reload_home" = "/" ] && reload_home=""
        for reload_config in "${HERMES_PATH_CONFIGS[@]}"; do
            if [ -n "$reload_home" ] && [ "${reload_config#"$reload_home"/}" != "$reload_config" ]; then
                reload_prefix="~/"
                reload_value="${reload_config#"$reload_home"/}"
            else
                reload_prefix=""
                reload_value="$reload_config"
            fi
            case "$reload_value" in
                ""|*[!A-Za-z0-9_./+-]*)
                    reload_rest="$reload_value"
                    reload_quoted=""
                    while [[ "$reload_rest" == *"'"* ]]; do
                        reload_quoted+="${reload_rest%%"'"*}'\\''"
                        reload_rest="${reload_rest#*"'"}"
                    done
                    reload_quoted+="$reload_rest"
                    reload_display="${reload_prefix}'$reload_quoted'"
                    ;;
                *)
                    reload_display="${reload_prefix}${reload_value}"
                    ;;
            esac
            printf '   source %s\n' "$reload_display"
        done
        echo ""
    elif [ "$HERMES_PATH_ON_PATH" = true ]; then
        printf '%s\n' "${YELLOW}⚡ ~/.local/bin is already on PATH; 'hermes' is ready to use.${NC}"
        echo ""
    else
        printf '%s\n' "${YELLOW}⚡ Add ~/.local/bin to PATH, then reload your shell to use 'hermes'.${NC}"
        echo ""
    fi

    # Show Node.js warning if auto-install failed
    if [ "$HAS_NODE" = false ]; then
        printf '%s\n' "${YELLOW}"
        echo "Note: Node.js could not be installed automatically."
        echo "Browser tools need Node.js. Install manually:"
        if [ "$DISTRO" = "termux" ]; then
            echo "  pkg install nodejs"
        else
            echo "  https://nodejs.org/en/download/"
        fi
        printf '%s\n' "${NC}"
    fi

    # Show ripgrep note if not installed
    if [ "$HAS_RIPGREP" = false ]; then
        printf '%s\n' "${YELLOW}"
        echo "Note: ripgrep (rg) was not found. File search will use"
        echo "grep as a fallback. For faster search in large codebases,"
        case "$DISTRO" in
            termux)
                echo "install ripgrep: pkg install ripgrep" ;;
            macos)
                echo "install ripgrep: brew install ripgrep" ;;
            ubuntu|debian|raspbian|linuxmint|pop|elementary|zorin|kali|parrot|neon|devuan|mx|deepin)
                echo "install ripgrep: sudo apt install ripgrep" ;;
            fedora|rhel|centos|rocky|almalinux|alma|alinux|anolis|amzn|ol|oracle|scientific|cloudlinux)
                echo "install ripgrep: sudo dnf install ripgrep" ;;
            arch|manjaro|endeavouros|garuda|artix|arcolinux)
                echo "install ripgrep: sudo pacman -S ripgrep" ;;
            *)
                echo "install ripgrep: sudo apt install ripgrep (or brew install ripgrep)" ;;
        esac
        printf '%s\n' "${NC}"
    fi
}

# ============================================================================
# Main
# ============================================================================

main() {
    print_banner

    detect_os
    install_uv
    check_python
    check_git
    check_node
    install_system_packages

    clone_repo
    setup_venv
    install_deps
    install_node_deps
    setup_path
    copy_config_templates
    run_setup_wizard
    maybe_start_gateway
    install_tokenless_plugin

    print_success
}

main
