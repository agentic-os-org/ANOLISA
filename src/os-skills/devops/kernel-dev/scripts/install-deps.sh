#!/bin/bash
# install-deps.sh - Install kernel development dependencies automatically
# Usage: sudo ./install-deps.sh

set -eo pipefail

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

OS_RELEASE_FILE="/etc/os-release"

usage() {
    printf '%s\n' \
        'Usage: sudo ./install-deps.sh [-h|--help]' \
        '' \
        'Install Alinux4 kernel development dependencies and verify that the' \
        'running kernel Kbuild directory is ready.'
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

is_valid_kernel_ver() {
    local ver="$1"
    [ -n "$ver" ] || return 1
    case "$ver" in
        .|..|-*) return 1 ;;
    esac
    [[ "$ver" =~ ^[A-Za-z0-9._+-]+$ ]]
}

is_alinux_os_release() {
    local file="$1" line trimmed
    [ -f "$file" ] && [ -r "$file" ] || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        trimmed="${line#"${line%%[![:space:]]*}"}"
        case "$trimmed" in
            ""|\#*) continue ;;
            *[Aa][Ll][Ii][Nn][Uu][Xx]*|*[Aa][Ll][Nn][Xx]*) return 0 ;;
        esac
    done < "$file"
    return 1
}

echo "========================================"
echo "  Installing Kernel Development Dependencies"
echo "========================================"
echo ""

# Detect architecture and kernel version
if ! ARCH=$(LC_ALL=C uname -m 2>/dev/null); then
    echo "Error: failed to detect host architecture (uname -m failed)." >&2
    exit 1
fi
ARCH="${ARCH%%$'\n'*}"
ARCH="${ARCH%$'\r'}"
if [[ ! "$ARCH" =~ ^[A-Za-z0-9._-]+$ ]]; then
    echo "Error: invalid host architecture from uname -m: '$ARCH'" >&2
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

echo "System Information:"
echo "  Architecture: $ARCH"
echo "  Kernel:       $KERNEL_VER"
echo ""

# Check if running as root
if [ "$EUID" -ne 0 ]; then 
    echo -e "${YELLOW}Please run as root (use sudo)${NC}"
    exit 1
fi

# Check OS compatibility
if ! is_alinux_os_release "$OS_RELEASE_FILE"; then
    echo -e "${YELLOW}Warning: Not an Alinux4 system. Proceeding anyway...${NC}"
fi

# Detect package manager before attempting installation
if command -v yum &>/dev/null; then
    PKG_MGR="yum"
elif command -v dnf &>/dev/null; then
    PKG_MGR="dnf"
else
    echo "Error: neither yum nor dnf package manager was found in PATH." >&2
    exit 1
fi

# Install common dependencies
echo "Installing common dependencies..."
rc=0
"$PKG_MGR" install -y \
    gcc gcc-c++ make binutils \
    flex bison \
    libelf-devel openssl-devel ncurses-devel \
    pahole perl python3 python3-devel \
    git ccache dwarves wget curl kmod || rc=$?
if [ "$rc" -ne 0 ]; then
    echo "Error: failed to install common dependencies via $PKG_MGR." >&2
    exit "$rc"
fi

echo -e "${GREEN}✓ Common dependencies installed${NC}"
echo ""

# Install kernel-devel and kernel-headers
echo "Installing kernel development packages..."
rc=0
"$PKG_MGR" install -y "kernel-devel-$KERNEL_VER" "kernel-headers-$KERNEL_VER" || rc=$?
if [ "$rc" -ne 0 ]; then
    echo "Error: failed to install kernel development packages (kernel-devel-$KERNEL_VER, kernel-headers-$KERNEL_VER) via $PKG_MGR." >&2
    exit "$rc"
fi

echo -e "${GREEN}✓ Kernel development packages installed${NC}"
echo ""

# Verify installation
echo "Verifying installation..."
BUILD_DIR="/lib/modules/$KERNEL_VER/build"
build_dir_ready=1
build_dir_issue=""
if [ -d "$BUILD_DIR" ] && [ -r "$BUILD_DIR" ] && [ -x "$BUILD_DIR" ] && [ -f "$BUILD_DIR/Makefile" ] && [ -r "$BUILD_DIR/Makefile" ]; then
    echo -e "${GREEN}✓ Kernel build directory verified${NC}"
elif [ -L "$BUILD_DIR" ] && [ ! -e "$BUILD_DIR" ]; then
    build_dir_issue="Kernel build directory symlink is broken"
    echo -e "${YELLOW}⚠ ${build_dir_issue}: $BUILD_DIR${NC}"
    build_dir_ready=0
elif [ -d "$BUILD_DIR" ] && { [ ! -r "$BUILD_DIR" ] || [ ! -x "$BUILD_DIR" ]; }; then
    build_dir_issue="Kernel build directory is not accessible"
    echo -e "${YELLOW}⚠ ${build_dir_issue}: $BUILD_DIR${NC}"
    build_dir_ready=0
elif [ -d "$BUILD_DIR" ] && [ -L "$BUILD_DIR/Makefile" ] && [ ! -e "$BUILD_DIR/Makefile" ]; then
    build_dir_issue="Kernel build directory has a broken Kbuild Makefile symlink"
    echo -e "${YELLOW}⚠ ${build_dir_issue}: $BUILD_DIR${NC}"
    build_dir_ready=0
elif [ -d "$BUILD_DIR" ] && [ -f "$BUILD_DIR/Makefile" ] && [ ! -r "$BUILD_DIR/Makefile" ]; then
    build_dir_issue="Kernel build directory Kbuild Makefile is not readable"
    echo -e "${YELLOW}⚠ ${build_dir_issue}: $BUILD_DIR${NC}"
    build_dir_ready=0
elif [ -d "$BUILD_DIR" ]; then
    build_dir_issue="Kernel build directory is missing Kbuild Makefile"
    echo -e "${YELLOW}⚠ ${build_dir_issue}: $BUILD_DIR${NC}"
    build_dir_ready=0
elif [ -e "$BUILD_DIR" ]; then
    build_dir_issue="Kernel build path is not a directory"
    echo -e "${YELLOW}⚠ ${build_dir_issue}: $BUILD_DIR${NC}"
    build_dir_ready=0
else
    build_dir_issue="Kernel build directory not found"
    echo -e "${YELLOW}⚠ ${build_dir_issue}: $BUILD_DIR${NC}"
    build_dir_ready=0
fi

echo ""
if [ "$build_dir_ready" -ne 1 ]; then
    # `yum install kernel-devel-<release>` can succeed while the build
    # directory is still absent (no matching package, a custom kernel, or a
    # container without /lib/modules). Claiming completion here sends the user
    # to a build that cannot work, so fail the way check-env/setup/verify-env do.
    echo "========================================"
    echo "  Installation Incomplete"
    echo "========================================"
    echo ""
    echo "${build_dir_issue}:"
    echo "  $BUILD_DIR"
    echo ""
    echo "Install the kernel-devel package that matches the running kernel,"
    echo "then run './check-env.sh' to verify the environment."
    exit 1
fi
echo "========================================"
echo "  Installation Complete!"
echo "========================================"
echo ""
echo "You can now compile kernel modules."
echo "Run './check-env.sh' to verify the environment."
