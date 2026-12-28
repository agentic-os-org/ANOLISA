#!/bin/bash
# setup.sh - Automatic kernel development environment setup
# Usage: ./setup.sh

set -e

if (( $# > 0 )); then
    if (( $# == 1 )) && [[ $1 == -h || $1 == --help ]]; then
        printf 'Usage: %s [-h|--help]\n' "${0##*/}"
        exit 0
    fi
    printf 'Error: expected no arguments or a single help flag.\n' >&2
    printf 'Usage: %s [-h|--help]\n' "${0##*/}" >&2
    exit 2
fi

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

print_step() {
    printf '%b%s%b\n' "$BLUE" "$1" "$NC"
}

print_status() {
    local color=$1 symbol=$2 message=$3
    if [ -n "$symbol" ]; then
        printf '  %b%s%b %s\n' "$color" "$symbol" "$NC" "$message"
    else
        printf '  %b%s%b\n' "$color" "$message" "$NC"
    fi
}

print_error() {
    print_status "$RED" "✗" "$1" >&2
}

fail_build_dir() {
    printf '  %b✗%b %s\n' "$RED" "$NC" "$1" >&2
    exit 1
}

resolve_build_dir() {
    local dir="$1" resolved target
    if command -v readlink &>/dev/null; then
        if resolved=$(readlink -f -- "$dir" 2>/dev/null && printf x); then
            resolved="${resolved%x}"
            resolved="${resolved%$'\n'}"
            if [[ "$resolved" == /* ]]; then
                printf '%s' "$resolved"
                return 0
            fi
        fi
    fi
    target="$dir"
    case "$target" in
        /*) ;;
        *) target="./$target" ;;
    esac
    if resolved=$(CDPATH= cd -P -- "$target" 2>/dev/null && pwd && printf x); then
        resolved="${resolved%x}"
        resolved="${resolved%$'\n'}"
        if [[ "$resolved" == /* ]]; then
            printf '%s' "$resolved"
            return 0
        fi
    fi
    return 1
}

check_build_dir_target() {
    local dir="$1" resolved physical target
    if ! resolved=$(resolve_build_dir "$dir" && printf x); then
        fail_build_dir "Cannot resolve kernel build directory: $dir"
    fi
    resolved="${resolved%x}"
    if contains_control_char "$resolved"; then
        fail_build_dir "Kernel build directory path must not contain newlines or control characters"
    fi
    target="$dir"
    case "$target" in
        /*) ;;
        *) target="./$target" ;;
    esac
    if physical=$(CDPATH= cd -P -- "$target" 2>/dev/null && printf '%s' "$PWD" && printf x); then
        physical="${physical%x}"
        if contains_control_char "$physical"; then
            fail_build_dir "Kernel build directory path must not contain newlines or control characters"
        fi
        resolved="$physical"
    fi
    printf '%s' "$resolved"
}

OS_RELEASE_FILE="${OS_RELEASE_FILE:-/etc/os-release}"

# Detect architecture
ARCH=$(uname -m)

# shellcheck source-path=SCRIPTDIR source=packages.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/packages.sh"
KERNEL_VER=$(require_kernel_release)

echo "========================================"
echo "  Kernel Development Environment Setup"
echo "========================================"
echo ""

print_step "Step 1: System Detection"
echo "  Architecture: $ARCH"
echo "  Kernel:       $KERNEL_VER"
echo ""

# Validate architecture
case "$ARCH" in
    x86_64)
        print_status "$GREEN" "✓" "x86_64 architecture supported"
        ;;
    aarch64)
        print_status "$GREEN" "✓" "aarch64 architecture supported"
        ;;
    *)
        print_status "$RED" "✗" "Unsupported architecture: $ARCH"
        echo "  Supported: x86_64, aarch64"
        exit 1
        ;;
esac
echo ""

# Check OS
print_step "Step 2: OS Verification"
if is_alinux_os_release "$OS_RELEASE_FILE"; then
    OS_NAME=$(read_alinux_os_name "$OS_RELEASE_FILE")
    printf '  %b %s\n' "${GREEN}✓${NC}" "$OS_NAME"
else
    print_status "$YELLOW" "⚠" "Warning: Not Alinux4 system"
    echo "  This script is optimized for Alinux4, but may work on other distributions."
    if ! read -p "  Continue? [y/N] " -n 1 -r; then
        echo "" >&2
        print_error "Aborted: non-interactive input or EOF."
        exit 1
    fi
    echo
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        exit 1
    fi
fi
echo ""

# Check root privileges
print_step "Step 3: Privilege Check"
if [ "$EUID" -ne 0 ]; then 
    print_status "$YELLOW" "⚠" "Root privileges required for package installation"
    echo "  Please enter your sudo password when prompted."
    SUDO_CMD="sudo"
else
    print_status "$GREEN" "✓" "Running as root"
    SUDO_CMD=""
fi
echo ""

# Install dependencies
print_step "Step 4: Installing Dependencies"
if ! PKG_MGR=$(detect_package_manager); then
    exit 1
fi
set_package_lists
if [ "$PKG_MGR" = apt-get ]; then
    echo "  Updating package index..."
    update_package_index > /dev/null 2>&1 || {
        print_error "Failed to update package index"
        exit 1
    }
    print_status "$GREEN" "✓" "Package index updated"
fi
echo "  Installing common packages..."
install_packages "${COMMON_PACKAGES[@]}" > /dev/null 2>&1 || {
    print_error "Failed to install common packages"
    exit 1
}
print_status "$GREEN" "✓" "Common packages installed"
echo ""

# Install kernel development packages
echo "  Installing kernel development packages..."
install_packages "${KERNEL_PACKAGES[@]}" > /dev/null 2>&1 || {
    if [ "$PKG_MGR" = apt-get ]; then
        print_error "Failed to install kernel development packages (${KERNEL_PACKAGES[*]})"
    else
        print_error "Failed to install kernel-devel packages"
    fi
    echo "  Please check if your kernel version is available in the repository." >&2
    exit 1
}
print_status "$GREEN" "✓" "Kernel development packages installed"
echo ""

# Verify installation
print_step "Step 5: Verification"
BUILD_DIR="/lib/modules/$KERNEL_VER/build"
if [ -n "${KERNEL_BUILD_DIR:-}" ]; then
    BUILD_DIR="$KERNEL_BUILD_DIR"
fi
if contains_control_char "$BUILD_DIR"; then
    printf '  %b✗%b Kernel build directory path must not contain newlines or control characters\n' "$RED" "$NC" >&2
    exit 1
fi
if [ -d "$BUILD_DIR" ] && [ -r "$BUILD_DIR" ] && [ -x "$BUILD_DIR" ] \
   && [ -f "$BUILD_DIR/Makefile" ] && [ -r "$BUILD_DIR/Makefile" ]; then
    if ! REAL_PATH=$(check_build_dir_target "$BUILD_DIR" && printf x); then
        exit 1
    fi
    REAL_PATH="${REAL_PATH%x}"
    printf '  %b✓%b Kernel build directory: %s\n' "$GREEN" "$NC" "$REAL_PATH"
elif [ -L "$BUILD_DIR" ] && [ ! -e "$BUILD_DIR" ]; then
    printf '  %b✗%b Kernel build directory symlink is broken: %s\n' "$RED" "$NC" "$BUILD_DIR" >&2
    exit 1
elif [ -d "$BUILD_DIR" ] && { [ ! -r "$BUILD_DIR" ] || [ ! -x "$BUILD_DIR" ]; }; then
    printf '  %b✗%b Kernel build directory is not accessible: %s\n' "$RED" "$NC" "$BUILD_DIR" >&2
    exit 1
elif [ -d "$BUILD_DIR" ] && [ -L "$BUILD_DIR/Makefile" ] && [ ! -e "$BUILD_DIR/Makefile" ]; then
    printf '  %b✗%b Kernel build Makefile symlink is broken: %s/Makefile\n' "$RED" "$NC" "$BUILD_DIR" >&2
    exit 1
elif [ -d "$BUILD_DIR" ] && [ -f "$BUILD_DIR/Makefile" ] && [ ! -r "$BUILD_DIR/Makefile" ]; then
    printf '  %b✗%b Kernel build Makefile is not readable: %s/Makefile\n' "$RED" "$NC" "$BUILD_DIR" >&2
    exit 1
elif [ -d "$BUILD_DIR" ]; then
    printf '  %b✗%b Kernel build directory is incomplete (missing Makefile): %s\n' "$RED" "$NC" "$BUILD_DIR" >&2
    exit 1
elif [ -e "$BUILD_DIR" ]; then
    printf '  %b✗%b Kernel build directory is not a directory: %s\n' "$RED" "$NC" "$BUILD_DIR" >&2
    exit 1
else
    printf '  %b✗%b Kernel build directory not found: %s\n' "$RED" "$NC" "$BUILD_DIR" >&2
    exit 1
fi

if command -v gcc &>/dev/null; then
    if ! GCC_VERSION=$(version_line gcc); then
        print_error "gcc --version failed"
        echo "  The compiler binary is present but could not be executed." >&2
        echo "  Reinstall gcc ($(reinstall_package_command gcc)) and re-run this script." >&2
        exit 1
    fi
    if ! gcc_meets_minimum "$GCC_VERSION"; then
        echo "  GCC >= 10.0 required: $GCC_VERSION" >&2
        echo "  Select a supported gcc on PATH and re-run this script." >&2
        exit 1
    fi
    print_status "$GREEN" "✓" "Compiler: $GCC_VERSION"
else
    print_status "$RED" "✗" "gcc not found"
    echo "  The compiler packages above may have failed to install."
    echo "  Install gcc manually ($PKG_MGR install -y gcc) and re-run this script."
    exit 1
fi

if command -v make &>/dev/null; then
    make_banner='^(GNU )?Make[[:space:]]+([0-9]+)(\.[0-9]+)*([[:space:]]|$)'
    if ! MAKE_VERSION=$(version_line make); then
        print_error "make --version failed"
        echo "  The make binary is present but could not be executed." >&2
        echo "  Reinstall make ($(reinstall_package_command make)) and re-run this script." >&2
        exit 1
    fi
    if ! [[ $MAKE_VERSION =~ $make_banner ]] || [ "${BASH_REMATCH[2]}" -lt 4 ]; then
        echo "  Make >= 4.0 required: $MAKE_VERSION" >&2
        echo "  Select a supported make on PATH and re-run this script." >&2
        exit 1
    fi
    print_status "$GREEN" "✓" "Make: $MAKE_VERSION"
else
    print_status "$RED" "✗" "make not found"
    echo "  The package installation above may have failed to install make."
    echo "  Install make manually ($PKG_MGR install -y make) and re-run this script."
    exit 1
fi

if command -v kmod &>/dev/null; then
    if ! KMOD_VERSION=$(version_line kmod --combined); then
        print_error "kmod --version failed"
        echo "  The kmod binary is present but could not be executed." >&2
        echo "  Reinstall kmod ($(reinstall_package_command kmod)) and re-run this script." >&2
        exit 1
    fi
    print_status "$GREEN" "✓" "Kmod: $KMOD_VERSION"
else
    print_status "$RED" "✗" "kmod not found"
    echo "  The package installation above may have failed to install kmod."
    echo "  Install kmod manually ($PKG_MGR install -y kmod) and re-run this script."
    exit 1
fi
echo ""

# Summary
echo "========================================"
print_status "$GREEN" "" "Setup Complete!"
echo "========================================"
echo ""
echo "Your kernel development environment is ready."
echo ""
echo "Quick Start:"
echo "  cd examples/hello_module"
echo "  make"
echo "  sudo make install"
echo "  make log"
echo "  sudo make unload"
echo ""
echo "For more examples, see: examples/README.md"
