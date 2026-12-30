#!/bin/bash
# install-deps.sh - Install kernel development dependencies automatically
# Usage: sudo ./install-deps.sh

set -eo pipefail

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

OS_RELEASE_FILE="${OS_RELEASE_FILE:-/etc/os-release}"

usage() {
    printf '%s\n' \
        'Usage: sudo ./install-deps.sh [-h|--help]' \
        '' \
        'Install kernel development dependencies with apt-get, dnf or yum.' \
        'Verify the Kbuild directory for the running kernel.'
}

while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --) shift; [ $# -eq 0 ] && break
            echo "Error: unexpected argument: $1" >&2; usage >&2; exit 2 ;;
        -*) echo "Error: unknown option: $1" >&2; usage >&2; exit 2 ;;
        *)  echo "Error: unexpected argument: $1" >&2; usage >&2; exit 2 ;;
    esac
done

script_dir=$(dirname -- "${BASH_SOURCE[0]}")
# shellcheck source-path=SCRIPTDIR source=packages.sh
source "$script_dir/packages.sh"

echo "========================================"
echo "  Installing Kernel Development Dependencies"
echo "========================================"
echo ""

require_supported_arch() {
    if [[ ! "$1" =~ ^[A-Za-z0-9._-]+$ ]]; then
        echo "Error: invalid host architecture from uname -m: '$1'" >&2
        return 1
    fi
    case "$1" in
        x86_64|aarch64) return 0 ;;
        *)
            printf 'Unsupported architecture: %s\nSupported: x86_64, aarch64\n' "$1" >&2
            return 1
            ;;
    esac
}

resolve_build_dir() {
    if [ -n "${KERNEL_BUILD_DIR:-}" ]; then
        BUILD_DIR="$KERNEL_BUILD_DIR"
        if [ -n "${HOME:-}" ]; then
            case "$BUILD_DIR" in
                "~") BUILD_DIR="$HOME" ;;
                "~/"*) BUILD_DIR="$HOME/${BUILD_DIR:2}" ;;
            esac
        fi
    else
        BUILD_DIR="/lib/modules/$KERNEL_VER/build"
    fi
}

usable_build_dir() {
    [ -d "$1" ] && [ -r "$1" ] && [ -x "$1" ] &&
        [ -f "$1/Makefile" ] && [ -r "$1/Makefile" ]
}

print_incomplete_summary() {
    echo "========================================"
    echo "  Installation Incomplete"
    echo "========================================"
    echo ""
    printf '%s:\n' "$build_dir_issue"
    if [ "$build_dir_control" -eq 0 ]; then
        printf '  %s\n' "$BUILD_DIR"
    fi
    echo ""
    echo "Install the matching kernel packages (${KERNEL_PACKAGES[*]}),"
    printf 'then run %q to verify the environment.\n' "$script_dir/check-env.sh"
}

# Detect architecture and kernel version
if ! ARCH=$(LC_ALL=C uname -m 2>/dev/null); then
    echo "Error: failed to detect host architecture (uname -m failed)." >&2
    exit 1
fi
ARCH="${ARCH%$'\r'}"
require_supported_arch "$ARCH" || exit 1

if ! KERNEL_VER=$(LC_ALL=C uname -r 2>/dev/null); then
    echo "Error: failed to detect running kernel version (uname -r failed)." >&2
    exit 1
fi
KERNEL_VER="${KERNEL_VER%$'\r'}"
if ! is_valid_kernel_ver "$KERNEL_VER"; then
    echo "Error: invalid running kernel version from uname -r: '$KERNEL_VER'" >&2
    exit 1
fi

echo "System Information:"
echo "  Architecture: $ARCH"
echo "  Kernel:       $KERNEL_VER"
echo ""

# Check if running as root
if [ "$EUID" -ne 0 ]; then 
    echo -e "${YELLOW}Please run as root (use sudo)${NC}"
    exit 1
fi

SUDO_CMD=""
PKG_MGR=$(detect_package_manager) || exit 1
set_package_lists
if [ "$PKG_MGR" != apt-get ] && ! is_alinux_os_release "$OS_RELEASE_FILE"; then
    echo -e "${YELLOW}Warning: Not an Alinux4 system. Proceeding anyway...${NC}"
fi

# Reject a control-character build directory path before the package manager
# runs; setup.sh validates the same override before prompting or installing.
resolve_build_dir
build_dir_control=0
if contains_control_char "$BUILD_DIR"; then
    build_dir_issue="Kernel build directory path must not contain newlines or control characters"
    printf '  %b⚠%b %s\n' "$YELLOW" "$NC" "$build_dir_issue"
    build_dir_control=1
    echo ""
    print_incomplete_summary
    exit 1
fi

update_package_index || exit $?
echo "Installing common dependencies..."
rc=0
install_packages "${COMMON_PACKAGES[@]}" || rc=$?
if [ "$rc" -ne 0 ]; then
    echo "Error: failed to install common dependencies via $PKG_MGR." >&2
    exit "$rc"
fi

echo -e "${GREEN}✓ Common dependencies installed${NC}"
echo ""

echo "Installing kernel development packages..."
rc=0
install_packages "${KERNEL_PACKAGES[@]}" || rc=$?
if [ "$rc" -ne 0 ]; then
    echo "Error: failed to install kernel development packages (${KERNEL_PACKAGES[*]}) via $PKG_MGR." >&2
    exit "$rc"
fi

echo -e "${GREEN}✓ Kernel development packages installed${NC}"
echo ""

# Verify installation
echo "Verifying installation..."
build_dir_ready=1
build_dir_issue=""
if [ -n "${KERNEL_BUILD_DIR:-}" ]; then
    printf '  Using KERNEL_BUILD_DIR override: %s\n' "$BUILD_DIR"
fi
if usable_build_dir "$BUILD_DIR"; then
    printf '  %b✓%b Kernel build directory verified\n' "$GREEN" "$NC"
elif [ -L "$BUILD_DIR" ] && [ ! -e "$BUILD_DIR" ]; then
    build_dir_issue="Kernel build directory symlink is broken"
    printf '  %b⚠%b %s: %s\n' "$YELLOW" "$NC" "$build_dir_issue" "$BUILD_DIR"
    build_dir_ready=0
elif [ -d "$BUILD_DIR" ] && { [ ! -r "$BUILD_DIR" ] || [ ! -x "$BUILD_DIR" ]; }; then
    build_dir_issue="Kernel build directory is not accessible"
    printf '  %b⚠%b %s: %s\n' "$YELLOW" "$NC" "$build_dir_issue" "$BUILD_DIR"
    build_dir_ready=0
elif [ -d "$BUILD_DIR" ] && [ -L "$BUILD_DIR/Makefile" ] && [ ! -e "$BUILD_DIR/Makefile" ]; then
    build_dir_issue="Kernel build directory has a broken Kbuild Makefile symlink"
    printf '  %b⚠%b %s: %s\n' "$YELLOW" "$NC" "$build_dir_issue" "$BUILD_DIR"
    build_dir_ready=0
elif [ -d "$BUILD_DIR" ] && [ -f "$BUILD_DIR/Makefile" ] && [ ! -r "$BUILD_DIR/Makefile" ]; then
    build_dir_issue="Kernel build directory Kbuild Makefile is not readable"
    printf '  %b⚠%b %s: %s\n' "$YELLOW" "$NC" "$build_dir_issue" "$BUILD_DIR"
    build_dir_ready=0
elif [ -d "$BUILD_DIR" ]; then
    build_dir_issue="Kernel build directory is missing Kbuild Makefile"
    printf '  %b⚠%b %s: %s\n' "$YELLOW" "$NC" "$build_dir_issue" "$BUILD_DIR"
    build_dir_ready=0
elif [ -e "$BUILD_DIR" ]; then
    build_dir_issue="Kernel build path is not a directory"
    printf '  %b⚠%b %s: %s\n' "$YELLOW" "$NC" "$build_dir_issue" "$BUILD_DIR"
    build_dir_ready=0
else
    build_dir_issue="Kernel build directory not found"
    printf '  %b⚠%b %s: %s\n' "$YELLOW" "$NC" "$build_dir_issue" "$BUILD_DIR"
    build_dir_ready=0
fi

echo ""
if [ "$build_dir_ready" -ne 1 ]; then
    # Package installation can succeed while the build
    # directory is still absent (no matching package, a custom kernel, or a
    # container without /lib/modules). Claiming completion here sends the user
    # to a build that cannot work, so fail the way check-env/setup/verify-env do.
    print_incomplete_summary
    exit 1
fi
echo "========================================"
echo "  Installation Complete!"
echo "========================================"
echo ""
echo "You can now compile kernel modules."
printf 'Run %q to verify the environment.\n' "$script_dir/check-env.sh"
