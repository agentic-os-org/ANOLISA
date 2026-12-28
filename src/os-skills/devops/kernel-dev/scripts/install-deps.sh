#!/bin/bash
# install-deps.sh - Install kernel development dependencies automatically
# Usage: sudo ./install-deps.sh

set -eo pipefail

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

usage() {
    printf '%s\n' \
        'Usage: sudo ./install-deps.sh [-h|--help]' \
        '' \
        'Install kernel development dependencies with apt-get, dnf or yum.' \
        'Verify the Kbuild directory for the running kernel.'
}

validate_path() {
    if contains_control_char "$2"; then
        printf 'Error: %s path must not contain newlines or control characters\n' "$1" >&2
        return 1
    fi
}

resolve_paths() {
    # Command substitution would strip trailing newlines before validation.
    OS_RELEASE_FILE="${OS_RELEASE_FILE:-/etc/os-release}"
    validate_path "OS_RELEASE_FILE" "$OS_RELEASE_FILE"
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

# shellcheck source-path=SCRIPTDIR source=packages.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/packages.sh"

echo "========================================"
echo "  Installing Kernel Development Dependencies"
echo "========================================"
echo ""

# Detect architecture and kernel version
if ! ARCH=$(LC_ALL=C uname -m 2>/dev/null); then
    echo "Error: failed to detect host architecture (uname -m failed)." >&2
    exit 1
fi
ARCH="${ARCH%$'\r'}"
if [[ ! "$ARCH" =~ ^[A-Za-z0-9._-]+$ ]]; then
    printf 'Error: invalid host architecture from uname -m: %q\n' "$ARCH" >&2
    exit 1
fi
if [ "$ARCH" != x86_64 ] && [ "$ARCH" != aarch64 ]; then
    echo "Error: Unsupported architecture: $ARCH" >&2
    echo "  Supported: x86_64, aarch64" >&2
    exit 1
fi

if ! KERNEL_VER=$(LC_ALL=C uname -r 2>/dev/null); then
    echo "Error: failed to detect running kernel version (uname -r failed)." >&2
    exit 1
fi
KERNEL_VER="${KERNEL_VER%%$'\n'*}"
KERNEL_VER="${KERNEL_VER%$'\r'}"
if ! is_valid_kernel_ver "$KERNEL_VER"; then
    echo "Error: invalid running kernel version from uname -r: '$KERNEL_VER'" >&2
    exit 1
fi

# Validate the paths before changing packages. Installation may create the tree.
resolve_paths || exit 1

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
resolve_build_dir() {
    if [ -n "${KERNEL_BUILD_DIR:-}" ]; then
        BUILD_DIR="$KERNEL_BUILD_DIR"
    else
        BUILD_DIR="/lib/modules/$KERNEL_VER/build"
    fi
}
resolve_build_dir

build_dir_ready=1
build_dir_issue=""
build_dir_control=0
if contains_control_char "$BUILD_DIR"; then
    build_dir_issue="Kernel build directory path must not contain newlines or control characters"
    printf '  %b⚠%b %s\n' "$YELLOW" "$NC" "$build_dir_issue"
    build_dir_ready=0
    build_dir_control=1
else
    if [ -n "${KERNEL_BUILD_DIR:-}" ]; then
        printf '  Using KERNEL_BUILD_DIR override: %s\n' "$BUILD_DIR"
    fi
    if [ -d "$BUILD_DIR" ] && [ -r "$BUILD_DIR" ] && [ -x "$BUILD_DIR" ] && [ -f "$BUILD_DIR/Makefile" ] && [ -r "$BUILD_DIR/Makefile" ]; then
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
fi

echo ""
if [ "$build_dir_ready" -ne 1 ]; then
    # Package installation can succeed while the build
    # directory is still absent (no matching package, a custom kernel, or a
    # container without /lib/modules). Claiming completion here sends the user
    # to a build that cannot work, so fail the way check-env/setup/verify-env do.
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
    echo "then run './check-env.sh' to verify the environment."
    exit 1
fi
echo "========================================"
echo "  Installation Complete!"
echo "========================================"
echo ""
echo "You can now compile kernel modules."
echo "Run './check-env.sh' to verify the environment."
