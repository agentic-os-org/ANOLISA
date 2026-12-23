#!/bin/bash
# check-env.sh - Check kernel development environment dependencies
# Usage: ./check-env.sh

set -e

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
KERNEL_VER=$(uname -r)

echo "System Information:"
echo "  Architecture: $ARCH"
echo "  Kernel:       $KERNEL_VER"
echo ""

# shellcheck source-path=SCRIPTDIR source=packages.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/packages.sh"
if command -v dpkg-query &>/dev/null &&
    { command -v apt-get &>/dev/null || ! command -v rpm &>/dev/null; }; then
    PKG_MGR=apt-get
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

is_alinux_os_release() {
    local file="/etc/os-release" key line trimmed value
    [ -f "$file" ] && [ -r "$file" ] || return 1
    for key in ID ID_LIKE NAME PRETTY_NAME VARIANT VARIANT_ID CPE_NAME; do
        value=""
        while IFS= read -r line || [ -n "$line" ]; do
            line="${line%$'\r'}"
            trimmed="${line#"${line%%[![:space:]]*}"}"
            case "$trimmed" in
                ""|\#*) continue ;;
                "${key}="*)
                    value="${trimmed#"${key}="}"
                    value="${value%"${value##*[![:space:]]}"}"
                    if [ "${#value}" -ge 2 ]; then
                        case "$value" in
                            \"*\") value="${value#\"}"; value="${value%\"}" ;;
                            \'*\') value="${value#\'}"; value="${value%\'}" ;;
                        esac
                    fi
                    ;;
            esac
        done < "$file"
        case "$value" in
            *[Aa][Ll][Ii][Nn][Uu][Xx]*|*[Aa][Ll][Nn][Xx]*) return 0 ;;
        esac
    done
    return 1
}

echo "Operating System:"
if [ "$PKG_MGR" = apt-get ]; then
    echo "  Debian package system"
elif is_alinux_os_release; then
    OS_NAME=$(grep -im1 '^PRETTY_NAME=' /etc/os-release 2>/dev/null | cut -d'"' -f2 || true)
    OS_NAME="${OS_NAME:-Alinux4}"
    echo -e "  ${GREEN}✓${NC} $OS_NAME"
else
    echo -e "  ${YELLOW}⚠${NC} Warning: Not Alinux4 system (may still work)"
fi
echo ""

MISSING=()
check_package() {
    local pkg="$1" status version
    if [ "$PKG_MGR" = apt-get ]; then
        # A hold changes the requested action, not the installed state.
        if status=$(dpkg-query -W -f='${db:Status-Eflag} ${db:Status-Status}\n' "$pkg" 2>/dev/null) &&
            [ "$status" = "ok installed" ]; then
            echo -e "  ${GREEN}✓${NC} $pkg"
            return 0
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
for pkg in "${PACKAGES[@]}"; do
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
if command -v gcc &>/dev/null; then
    GCC_VERSION=$(gcc --version | head -1)
    echo -e "  ${GREEN}✓${NC} $GCC_VERSION"
else
    echo -e "  ${RED}✗${NC} gcc not found"
fi
echo ""

# Summary
echo "========================================"
echo "  Summary"
echo "========================================"
if [ ${#MISSING[@]} -eq 0 ] && [ "$BUILD_DIR_MISSING" = false ]; then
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
    echo ""
    echo -e "${YELLOW}To install missing packages, run:${NC}"
    echo ""
    if [ "$ARCH" = "x86_64" ] || [ "$ARCH" = "aarch64" ]; then
        if [ ${#MISSING[@]} -gt 0 ]; then
            echo "  sudo $PKG_MGR install -y ${MISSING[*]}"
        fi
        if [ "$BUILD_DIR_MISSING" = true ]; then
            echo "  sudo $PKG_MGR install -y $DEVEL_PKG"
        fi
    else
        echo "  Please install the missing packages manually."
    fi
    exit 1
fi
