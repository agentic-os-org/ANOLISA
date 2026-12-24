#!/bin/bash
# check-env.sh - Check kernel development environment dependencies
# Usage: ./check-env.sh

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
NC='\033[0m' # No Color

echo "========================================"
echo "  Kernel Development Environment Check"
echo "========================================"
echo ""

# Detect architecture
ARCH=$(uname -m)

# shellcheck source-path=SCRIPTDIR source=packages.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/packages.sh"
KERNEL_VER=$(require_kernel_release)

echo "System Information:"
echo "  Architecture: $ARCH"
echo "  Kernel:       $KERNEL_VER"
echo ""

if command -v dpkg-query &>/dev/null &&
    { command -v apt-get &>/dev/null || ! command -v rpm &>/dev/null; }; then
    PKG_MGR=apt-get
    if ! DEB_ARCH=$(dpkg --print-architecture 2>/dev/null) || [ -z "$DEB_ARCH" ]; then
        echo "Error: cannot determine native Debian package architecture." >&2
        exit 1
    fi
elif command -v rpm &>/dev/null; then
    PKG_MGR=yum
    if command -v dnf &>/dev/null; then
        PKG_MGR=dnf
    fi
else
    echo "Error: cannot check installed packages. Install dpkg-query or rpm." >&2
    exit 1
fi
set_package_lists

echo "Operating System:"
if [ "$PKG_MGR" = apt-get ]; then
    echo "  Debian package system"
elif is_alinux_os_release /etc/os-release; then
    OS_NAME=$(grep -im1 '^PRETTY_NAME=' /etc/os-release 2>/dev/null | cut -d'"' -f2 || true)
    OS_NAME="${OS_NAME:-Alinux4}"
    echo -e "  ${GREEN}✓${NC} $OS_NAME"
else
    echo -e "  ${YELLOW}⚠${NC} Warning: Not Alinux4 system (may still work)"
fi
echo ""

MISSING=()
check_package() {
    local pkg="$1" status version arch flag state
    if [ "$PKG_MGR" = apt-get ]; then
        # A hold changes the requested action, not the installed state.
        # Multi-Arch packages can return one status row per architecture.
        if status=$(dpkg-query -W -f='${Architecture} ${db:Status-Eflag} ${db:Status-Status}\n' "$pkg" 2>/dev/null); then
            while read -r arch flag state; do
                if [[ ( "$arch" = "$DEB_ARCH" || "$arch" = all ) && "$flag $state" = "ok installed" ]]; then
                    echo -e "  ${GREEN}✓${NC} $pkg"
                    return 0
                fi
            done <<< "$status"
        fi
    elif version=$(rpm -q "$pkg" --qf '%{VERSION}\n' 2>/dev/null) &&
        [[ "$version" =~ [^[:space:]] ]]; then
        echo -e "  ${GREEN}✓${NC} $pkg (${version%%$'\n'*})"
        return 0
    fi
    echo -e "  ${RED}✗${NC} $pkg (missing)"
    MISSING+=("$pkg")
}

echo "Required Packages:"
for pkg in "${COMMON_PACKAGES[@]}"; do
    check_package "$pkg"
done
echo ""

echo "Kernel Development Packages:"
DEVEL_PKG="${KERNEL_PACKAGES[0]}"
for pkg in "${KERNEL_PACKAGES[@]}"; do
    check_package "$pkg"
done
echo ""

# Check kernel build directory
echo "Kernel Build Directory:"
BUILD_DIR="/lib/modules/$KERNEL_VER/build"
BUILD_DIR_MISSING=false
if [ -d "$BUILD_DIR" ] && [ -r "$BUILD_DIR" ] && [ -x "$BUILD_DIR" ] && [ -f "$BUILD_DIR/Makefile" ] && [ -r "$BUILD_DIR/Makefile" ]; then
    REAL_PATH=$(readlink -f "$BUILD_DIR" 2>/dev/null || echo "$BUILD_DIR")
    echo -e "  ${GREEN}✓${NC} $BUILD_DIR -> $REAL_PATH"
else
    if [ -d "$BUILD_DIR" ] && { [ ! -r "$BUILD_DIR" ] || [ ! -x "$BUILD_DIR" ]; }; then
        echo -e "  ${RED}✗${NC} $BUILD_DIR (not accessible)"
    elif [ -d "$BUILD_DIR" ] && [ -L "$BUILD_DIR/Makefile" ] && [ ! -e "$BUILD_DIR/Makefile" ]; then
        echo -e "  ${RED}✗${NC} $BUILD_DIR (broken Makefile symlink)"
    elif [ -d "$BUILD_DIR" ] && [ -f "$BUILD_DIR/Makefile" ] && [ ! -r "$BUILD_DIR/Makefile" ]; then
        echo -e "  ${RED}✗${NC} $BUILD_DIR (Makefile is not readable)"
    elif [ -d "$BUILD_DIR" ]; then
        echo -e "  ${RED}✗${NC} $BUILD_DIR (incomplete: missing Makefile)"
    elif [ -L "$BUILD_DIR" ]; then
        echo -e "  ${RED}✗${NC} $BUILD_DIR (broken or non-directory link)"
    elif [ -e "$BUILD_DIR" ]; then
        echo -e "  ${RED}✗${NC} $BUILD_DIR (not a directory)"
    else
        echo -e "  ${RED}✗${NC} $BUILD_DIR (not found)"
    fi
    # Keep the build directory out of the package manager arguments.
    BUILD_DIR_MISSING=true
fi
echo ""

# Check GCC version compatibility
echo "Compiler Information:"
GCC_PROBE_FAILED=false
if command -v gcc &>/dev/null; then
    if ! GCC_OUTPUT=$(LC_ALL=C gcc --version 2>&1); then
        GCC_PROBE_FAILED=true
        echo -e "  ${RED}✗${NC} gcc --version failed"
    else
        GCC_VERSION="${GCC_OUTPUT%%$'\n'*}"
        GCC_VERSION="${GCC_VERSION%$'\r'}"
        if [[ "$GCC_VERSION" =~ [^[:space:]] ]]; then
            echo -e "  ${GREEN}✓${NC} $GCC_VERSION"
        else
            GCC_PROBE_FAILED=true
            echo -e "  ${RED}✗${NC} gcc --version failed (empty version output)"
        fi
    fi
else
    echo -e "  ${RED}✗${NC} gcc not found"
fi
echo ""

print_install_hint() {
    if [ "$ARCH" != "x86_64" ] && [ "$ARCH" != "aarch64" ]; then
        echo "  Please install the missing packages manually."
        return 0
    fi
    if [ ${#MISSING[@]} -gt 0 ]; then
        echo "  sudo $PKG_MGR install -y ${MISSING[*]}"
    fi
    if [ "$BUILD_DIR_MISSING" = true ] && ! contains_package "$DEVEL_PKG" "${MISSING[@]}"; then
        echo "  sudo $PKG_MGR install -y $DEVEL_PKG"
    fi
}

# Summary
echo "========================================"
echo "  Summary"
echo "========================================"
if [ ${#MISSING[@]} -eq 0 ] && [ "$BUILD_DIR_MISSING" = false ] && [ "$GCC_PROBE_FAILED" = false ]; then
    echo -e "${GREEN}✓ All dependencies are installed!${NC}"
    echo ""
    echo "You can now compile kernel modules."
    exit 0
else
    echo -e "${RED}✗ Missing dependencies:${NC}"
    for pkg in "${MISSING[@]}"; do
        echo "    - $pkg"
    done
    if [ "$BUILD_DIR_MISSING" = true ]; then
        echo "    - the build directory $BUILD_DIR (created by installing $DEVEL_PKG)"
    fi
    if [ "$GCC_PROBE_FAILED" = true ]; then
        echo "    - gcc --version failed (the compiler binary is present but could not report a version)"
    fi
    echo ""
    echo -e "${YELLOW}To install missing packages, run:${NC}"
    echo ""
    print_install_hint
    exit 1
fi
