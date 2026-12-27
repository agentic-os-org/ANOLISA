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

echo -e "${BLUE}Step 1: System Detection${NC}"
echo "  Architecture: $ARCH"
echo "  Kernel:       $KERNEL_VER"
echo ""

# Validate architecture
case "$ARCH" in
    x86_64)
        echo -e "  ${GREEN}✓${NC} x86_64 architecture supported"
        ;;
    aarch64)
        echo -e "  ${GREEN}✓${NC} aarch64 architecture supported"
        ;;
    *)
        echo -e "  ${RED}✗${NC} Unsupported architecture: $ARCH"
        echo "  Supported: x86_64, aarch64"
        exit 1
        ;;
esac
echo ""

# Check OS
echo -e "${BLUE}Step 2: OS Verification${NC}"
if is_alinux_os_release "$OS_RELEASE_FILE"; then
    OS_NAME=$(read_alinux_os_name "$OS_RELEASE_FILE")
    printf '  %b %s\n' "${GREEN}✓${NC}" "$OS_NAME"
else
    echo -e "  ${YELLOW}⚠${NC} Warning: Not Alinux4 system"
    echo "  This script is optimized for Alinux4, but may work on other distributions."
    if ! read -p "  Continue? [y/N] " -n 1 -r; then
        echo "" >&2
        echo -e "  ${RED}✗${NC} Aborted: non-interactive input or EOF." >&2
        exit 1
    fi
    echo
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        exit 1
    fi
fi
echo ""

# Check root privileges
echo -e "${BLUE}Step 3: Privilege Check${NC}"
if [ "$EUID" -ne 0 ]; then 
    echo -e "  ${YELLOW}⚠${NC} Root privileges required for package installation"
    echo "  Please enter your sudo password when prompted."
    SUDO_CMD="sudo"
else
    echo -e "  ${GREEN}✓${NC} Running as root"
    SUDO_CMD=""
fi
echo ""

# Install dependencies
echo -e "${BLUE}Step 4: Installing Dependencies${NC}"
if ! PKG_MGR=$(detect_package_manager); then
    exit 1
fi
set_package_lists
if [ "$PKG_MGR" = apt-get ]; then
    echo "  Updating package index..."
    update_package_index > /dev/null 2>&1 || {
        echo -e "  ${RED}✗${NC} Failed to update package index" >&2
        exit 1
    }
    echo -e "  ${GREEN}✓${NC} Package index updated"
fi
echo "  Installing common packages..."
install_packages "${COMMON_PACKAGES[@]}" > /dev/null 2>&1 || {
    echo -e "  ${RED}✗${NC} Failed to install common packages" >&2
    exit 1
}
echo -e "  ${GREEN}✓${NC} Common packages installed"
echo ""

# Install kernel development packages
echo "  Installing kernel development packages..."
install_packages "${KERNEL_PACKAGES[@]}" > /dev/null 2>&1 || {
    if [ "$PKG_MGR" = apt-get ]; then
        echo -e "  ${RED}✗${NC} Failed to install kernel development packages (${KERNEL_PACKAGES[*]})" >&2
    else
        echo -e "  ${RED}✗${NC} Failed to install kernel-devel packages" >&2
    fi
    echo "  Please check if your kernel version is available in the repository." >&2
    exit 1
}
echo -e "  ${GREEN}✓${NC} Kernel development packages installed"
echo ""

# Verify installation
echo -e "${BLUE}Step 5: Verification${NC}"
BUILD_DIR="/lib/modules/$KERNEL_VER/build"
if [ -n "${KERNEL_BUILD_DIR:-}" ]; then
    BUILD_DIR="$KERNEL_BUILD_DIR"
fi
if [[ "$BUILD_DIR" == *$'\n'* ]]; then
    printf '  %b✗%b Kernel build directory path must not contain newlines\n' "$RED" "$NC" >&2
    exit 1
fi
if [ -d "$BUILD_DIR" ] && [ -r "$BUILD_DIR" ] && [ -x "$BUILD_DIR" ] \
   && [ -f "$BUILD_DIR/Makefile" ] && [ -r "$BUILD_DIR/Makefile" ]; then
    REAL_PATH=$(readlink -f -- "$BUILD_DIR" 2>/dev/null || printf '%s\n' "$BUILD_DIR")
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
        echo -e "  ${RED}✗${NC} gcc --version failed" >&2
        echo "  The compiler binary is present but could not be executed." >&2
        echo "  Reinstall gcc ($(reinstall_package_command gcc)) and re-run this script." >&2
        exit 1
    fi
    if ! gcc_meets_minimum "$GCC_VERSION"; then
        echo "  GCC >= 10.0 required: $GCC_VERSION" >&2
        echo "  Select a supported gcc on PATH and re-run this script." >&2
        exit 1
    fi
    echo -e "  ${GREEN}✓${NC} Compiler: $GCC_VERSION"
else
    echo -e "  ${RED}✗${NC} gcc not found"
    echo "  The compiler packages above may have failed to install."
    echo "  Install gcc manually ($PKG_MGR install -y gcc) and re-run this script."
    exit 1
fi

if command -v make &>/dev/null; then
    make_banner='^(GNU )?Make[[:space:]]+([0-9]+)(\.[0-9]+)*([[:space:]]|$)'
    if ! MAKE_VERSION=$(version_line make); then
        echo -e "  ${RED}✗${NC} make --version failed" >&2
        echo "  The make binary is present but could not be executed." >&2
        echo "  Reinstall make ($(reinstall_package_command make)) and re-run this script." >&2
        exit 1
    fi
    if ! [[ $MAKE_VERSION =~ $make_banner ]] || [ "${BASH_REMATCH[2]}" -lt 4 ]; then
        echo "  Make >= 4.0 required: $MAKE_VERSION" >&2
        echo "  Select a supported make on PATH and re-run this script." >&2
        exit 1
    fi
    echo -e "  ${GREEN}✓${NC} Make: $MAKE_VERSION"
else
    echo -e "  ${RED}✗${NC} make not found"
    echo "  The package installation above may have failed to install make."
    echo "  Install make manually ($PKG_MGR install -y make) and re-run this script."
    exit 1
fi

if command -v kmod &>/dev/null; then
    if ! KMOD_VERSION=$(version_line kmod --combined); then
        echo -e "  ${RED}✗${NC} kmod --version failed" >&2
        echo "  The kmod binary is present but could not be executed." >&2
        echo "  Reinstall kmod ($(reinstall_package_command kmod)) and re-run this script." >&2
        exit 1
    fi
    echo -e "  ${GREEN}✓${NC} Kmod: $KMOD_VERSION"
else
    echo -e "  ${RED}✗${NC} kmod not found"
    echo "  The package installation above may have failed to install kmod."
    echo "  Install kmod manually ($PKG_MGR install -y kmod) and re-run this script."
    exit 1
fi
echo ""

# Summary
echo "========================================"
echo -e "  ${GREEN}Setup Complete!${NC}"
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
