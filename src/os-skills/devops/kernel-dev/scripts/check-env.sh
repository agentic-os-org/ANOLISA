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

OS_RELEASE_FILE="${OS_RELEASE_FILE:-/etc/os-release}"

echo "========================================"
echo "  Kernel Development Environment Check"
echo "========================================"
echo ""

# shellcheck source-path=SCRIPTDIR source=packages.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/packages.sh"

is_valid_host_arch() {
    local value="$1"
    local LC_ALL=C
    [[ "$value" =~ ^[A-Za-z0-9._-]+$ ]]
}

is_valid_kernel_release() {
    local value="$1"
    local LC_ALL=C
    if declare -F is_valid_kernel_ver >/dev/null 2>&1; then
        is_valid_kernel_ver "$value"
        return
    fi
    [ -n "$value" ] || return 1
    case "$value" in
        .|..|-*) return 1 ;;
    esac
    [[ "$value" =~ ^[A-Za-z0-9._+-]+$ ]]
}

# Detect architecture
if ! ARCH=$(LC_ALL=C uname -m 2>/dev/null && printf '.'); then
    echo "Error: failed to detect host architecture (uname -m failed)." >&2
    exit 1
fi
ARCH="${ARCH%.}"
case "$ARCH" in
    *$'\n') ARCH="${ARCH%$'\n'}" ;;
esac
ARCH="${ARCH%$'\r'}"
if ! is_valid_host_arch "$ARCH"; then
    printf 'Error: invalid host architecture from uname -m: %q\n' "$ARCH" >&2
    exit 1
fi

if ! KERNEL_VER=$(LC_ALL=C uname -r 2>/dev/null && printf '.'); then
    echo "Error: failed to detect running kernel version (uname -r failed)." >&2
    exit 1
fi
KERNEL_VER="${KERNEL_VER%.}"
case "$KERNEL_VER" in
    *$'\n') KERNEL_VER="${KERNEL_VER%$'\n'}" ;;
esac
KERNEL_VER="${KERNEL_VER%$'\r'}"
if ! is_valid_kernel_release "$KERNEL_VER"; then
    printf 'Error: invalid running kernel version from uname -r: %q\n' "$KERNEL_VER" >&2
    exit 1
fi

echo "System Information:"
echo "  Architecture: $ARCH"
echo "  Kernel:       $KERNEL_VER"
echo ""

if ! PKG_MGR=$(detect_package_query_manager); then
    echo "Error: cannot check installed packages. Install dpkg-query or rpm." >&2
    exit 1
fi
if [ "$PKG_MGR" = apt-get ]; then
    if ! DEB_ARCH=$(detect_debian_architecture); then
        echo "Error: cannot determine native Debian package architecture." >&2
        exit 1
    fi
fi
set_package_lists

echo "Operating System:"
if [ "$PKG_MGR" = apt-get ]; then
    echo "  Debian package system"
elif is_alinux_os_release "$OS_RELEASE_FILE"; then
    OS_NAME=$(read_alinux_os_name "$OS_RELEASE_FILE")
    printf '  %b %s\n' "${GREEN}✓${NC}" "$OS_NAME"
else
    echo -e "  ${YELLOW}⚠${NC} Warning: Not Alinux4 system (may still work)"
fi
echo ""

MISSING=()
check_package() {
    local pkg="$1" version
    if [ "$PKG_MGR" = apt-get ]; then
        if is_dpkg_package_installed "$pkg" "$DEB_ARCH"; then
            printf '  %b %s\n' "${GREEN}✓${NC}" "$pkg"
            return 0
        fi
    elif version=$(rpm -q "$pkg" --qf '%{VERSION}\n' 2>/dev/null) &&
        [[ "$version" =~ [^[:space:]] ]]; then
        printf '  %b %s (%s)\n' "${GREEN}✓${NC}" "$pkg" "${version%%$'\n'*}"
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
if [ -n "${KERNEL_BUILD_DIR:-}" ]; then
    BUILD_DIR="$KERNEL_BUILD_DIR"
    case "$BUILD_DIR" in
        "~") [ -n "${HOME:-}" ] && BUILD_DIR="$HOME" ;;
        "~/"*) [ -n "${HOME:-}" ] && BUILD_DIR="$HOME/${BUILD_DIR:2}" ;;
    esac
fi
BUILD_DIR_MISSING=false
BUILD_DIR_INVALID=false
if contains_control_char "$BUILD_DIR"; then
    printf '  %b✗%b Kernel build directory path must not contain newlines or control characters\n' "$RED" "$NC"
    BUILD_DIR_MISSING=true
    BUILD_DIR_INVALID=true
elif [ -d "$BUILD_DIR" ] && [ -r "$BUILD_DIR" ] && [ -x "$BUILD_DIR" ] && [ -f "$BUILD_DIR/Makefile" ] && [ -r "$BUILD_DIR/Makefile" ]; then
    REAL_PATH=$(readlink -f -- "$BUILD_DIR" 2>/dev/null || printf '%s\n' "$BUILD_DIR")
    if contains_control_char "$REAL_PATH"; then
        printf '  %b✗%b Kernel build directory path must not contain newlines or control characters\n' "$RED" "$NC"
        BUILD_DIR_MISSING=true
        BUILD_DIR_INVALID=true
    else
        printf '  %b✓%b %s -> %s\n' "$GREEN" "$NC" "$BUILD_DIR" "$REAL_PATH"
    fi
else
    if [ -d "$BUILD_DIR" ] && { [ ! -r "$BUILD_DIR" ] || [ ! -x "$BUILD_DIR" ]; }; then
        printf '  %b✗%b %s (not accessible)\n' "$RED" "$NC" "$BUILD_DIR"
    elif [ -d "$BUILD_DIR" ] && [ -L "$BUILD_DIR/Makefile" ] && [ ! -e "$BUILD_DIR/Makefile" ]; then
        printf '  %b✗%b %s (broken Makefile symlink)\n' "$RED" "$NC" "$BUILD_DIR"
    elif [ -d "$BUILD_DIR" ] && [ -f "$BUILD_DIR/Makefile" ] && [ ! -r "$BUILD_DIR/Makefile" ]; then
        printf '  %b✗%b %s (Makefile is not readable)\n' "$RED" "$NC" "$BUILD_DIR"
    elif [ -d "$BUILD_DIR" ]; then
        printf '  %b✗%b %s (incomplete: missing Makefile)\n' "$RED" "$NC" "$BUILD_DIR"
    elif [ -L "$BUILD_DIR" ]; then
        printf '  %b✗%b %s (broken or non-directory link)\n' "$RED" "$NC" "$BUILD_DIR"
    elif [ -e "$BUILD_DIR" ]; then
        printf '  %b✗%b %s (not a directory)\n' "$RED" "$NC" "$BUILD_DIR"
    else
        printf '  %b✗%b %s (not found)\n' "$RED" "$NC" "$BUILD_DIR"
    fi
    # Keep the build directory out of the package manager arguments.
    BUILD_DIR_MISSING=true
fi
echo ""

# Check GCC version compatibility
echo "Compiler Information:"
GCC_ERROR=""
if command -v gcc &>/dev/null; then
    if ! GCC_VERSION=$(version_line gcc); then
        GCC_ERROR="gcc --version failed"
    elif ! gcc_meets_minimum "$GCC_VERSION"; then
        GCC_ERROR="GCC >= 10.0 required: $GCC_VERSION"
    else
        printf '  %b %s\n' "${GREEN}✓${NC}" "$GCC_VERSION"
    fi
else
    GCC_ERROR="gcc not found"
fi
if [ -n "$GCC_ERROR" ]; then
    printf '  %b✗%b %s\n' "$RED" "$NC" "$GCC_ERROR"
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
    if [ "$BUILD_DIR_MISSING" = true ] && [ "$BUILD_DIR_INVALID" = false ] && ! contains_package "$DEVEL_PKG" "${MISSING[@]}"; then
        echo "  sudo $PKG_MGR install -y $DEVEL_PKG"
    fi
}

# Summary
echo "========================================"
echo "  Summary"
echo "========================================"
if [ ${#MISSING[@]} -eq 0 ] && [ "$BUILD_DIR_MISSING" = false ] && [ -z "$GCC_ERROR" ]; then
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
        if [ "$BUILD_DIR_INVALID" = true ]; then
            echo "    - the kernel build directory path (contains control characters)"
        else
            echo "    - the build directory $BUILD_DIR (created by installing $DEVEL_PKG)"
        fi
    fi
    if [ -n "$GCC_ERROR" ]; then
        echo "    - $GCC_ERROR"
        echo "      Check which gcc is selected on PATH."
    fi
    if [ ${#MISSING[@]} -gt 0 ] || { [ "$BUILD_DIR_MISSING" = true ] && [ "$BUILD_DIR_INVALID" = false ]; }; then
        echo ""
        echo -e "${YELLOW}To install missing packages, run:${NC}"
        echo ""
        print_install_hint
    fi
    exit 1
fi
