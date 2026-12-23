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

is_valid_kernel_ver() {
    local ver="$1"
    [ -n "$ver" ] || return 1
    case "$ver" in
        .|..|-*) return 1 ;;
    esac
    [[ "$ver" =~ ^[A-Za-z0-9._+-]+$ ]]
}

# Detect architecture
ARCH=$(uname -m)
KERNEL_VER=$(uname -r)
case "$KERNEL_VER" in
    *$'\n'*) echo "Error: invalid running kernel version from uname -r: '$KERNEL_VER'" >&2; exit 1 ;;
esac
KERNEL_VER="${KERNEL_VER%$'\r'}"
if ! is_valid_kernel_ver "$KERNEL_VER"; then
    echo "Error: invalid running kernel version from uname -r: '$KERNEL_VER'" >&2
    exit 1
fi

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
if LC_ALL=C grep -qiE '^[[:space:]]*(ID|ID_LIKE|NAME|PRETTY_NAME|VARIANT|VARIANT_ID|CPE_NAME)=.*(alinux|alnx)' /etc/os-release 2>/dev/null; then
    OS_NAME=$(grep -im1 '^PRETTY_NAME=' /etc/os-release 2>/dev/null | cut -d'"' -f2 || true)
    OS_NAME="${OS_NAME:-Alinux4}"
    echo -e "  ${GREEN}✓${NC} $OS_NAME"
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
if command -v dnf &>/dev/null; then
    PKG_MGR="dnf"
elif command -v yum &>/dev/null; then
    PKG_MGR="yum"
else
    echo -e "  ${RED}✗${NC} No supported RPM package manager found (dnf or yum)" >&2
    exit 1
fi
echo "  Installing common packages..."
$SUDO_CMD "$PKG_MGR" install -y \
    gcc gcc-c++ make binutils \
    flex bison \
    libelf-devel openssl-devel ncurses-devel \
    pahole perl python3 python3-devel \
    git ccache dwarves wget curl kmod \
    > /dev/null 2>&1 || {
    echo -e "  ${RED}✗${NC} Failed to install common packages" >&2
    exit 1
}
echo -e "  ${GREEN}✓${NC} Common packages installed"
echo ""

# Install kernel-devel
echo "  Installing kernel development packages..."
$SUDO_CMD "$PKG_MGR" install -y "kernel-devel-$KERNEL_VER" "kernel-headers-$KERNEL_VER" \
    > /dev/null 2>&1 || {
    echo -e "  ${RED}✗${NC} Failed to install kernel-devel packages"
    echo "  Please check if your kernel version is available in the repository."
    exit 1
}
echo -e "  ${GREEN}✓${NC} Kernel development packages installed"
echo ""

# Verify installation
echo -e "${BLUE}Step 5: Verification${NC}"
BUILD_DIR="/lib/modules/$KERNEL_VER/build"
if [ -d "$BUILD_DIR" ] && [ -r "$BUILD_DIR" ] && [ -x "$BUILD_DIR" ] \
   && [ -f "$BUILD_DIR/Makefile" ] && [ -r "$BUILD_DIR/Makefile" ]; then
    REAL_PATH=$(readlink -f "$BUILD_DIR" 2>/dev/null || echo "$BUILD_DIR")
    echo -e "  ${GREEN}✓${NC} Kernel build directory: $REAL_PATH"
elif [ -L "$BUILD_DIR" ] && [ ! -e "$BUILD_DIR" ]; then
    echo -e "  ${RED}✗${NC} Kernel build directory symlink is broken: $BUILD_DIR" >&2
    exit 1
elif [ -d "$BUILD_DIR" ] && { [ ! -r "$BUILD_DIR" ] || [ ! -x "$BUILD_DIR" ]; }; then
    echo -e "  ${RED}✗${NC} Kernel build directory is not accessible: $BUILD_DIR" >&2
    exit 1
elif [ -d "$BUILD_DIR" ] && [ -L "$BUILD_DIR/Makefile" ] && [ ! -e "$BUILD_DIR/Makefile" ]; then
    echo -e "  ${RED}✗${NC} Kernel build Makefile symlink is broken: $BUILD_DIR/Makefile" >&2
    exit 1
elif [ -d "$BUILD_DIR" ] && [ -f "$BUILD_DIR/Makefile" ] && [ ! -r "$BUILD_DIR/Makefile" ]; then
    echo -e "  ${RED}✗${NC} Kernel build Makefile is not readable: $BUILD_DIR/Makefile" >&2
    exit 1
elif [ -d "$BUILD_DIR" ]; then
    echo -e "  ${RED}✗${NC} Kernel build directory is incomplete (missing Makefile): $BUILD_DIR" >&2
    exit 1
elif [ -e "$BUILD_DIR" ]; then
    echo -e "  ${RED}✗${NC} Kernel build directory is not a directory: $BUILD_DIR" >&2
    exit 1
else
    echo -e "  ${RED}✗${NC} Kernel build directory not found: $BUILD_DIR" >&2
    exit 1
fi

if command -v gcc &>/dev/null; then
    GCC_VERSION=""
    if GCC_OUTPUT=$(LC_ALL=C gcc --version 2>&1); then
        GCC_VERSION="${GCC_OUTPUT%%$'\n'*}"
    fi
    if [ -z "${GCC_VERSION//[[:space:]]/}" ]; then
        echo -e "  ${RED}✗${NC} gcc --version failed" >&2
        echo "  The compiler binary is present but could not be executed." >&2
        echo "  Reinstall gcc ($PKG_MGR reinstall -y gcc) and re-run this script." >&2
        exit 1
    fi
    echo -e "  ${GREEN}✓${NC} Compiler: $GCC_VERSION"
else
    echo -e "  ${RED}✗${NC} gcc not found"
    echo "  The compiler packages above may have failed to install."
    echo "  Install gcc manually ($PKG_MGR install -y gcc) and re-run this script."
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
