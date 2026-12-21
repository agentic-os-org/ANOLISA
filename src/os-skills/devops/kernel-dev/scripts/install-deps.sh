#!/bin/bash
# install-deps.sh - Install kernel development dependencies automatically
# Usage: sudo ./install-deps.sh

set -e

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo "========================================"
echo "  Installing Kernel Development Dependencies"
echo "========================================"
echo ""

# Detect architecture and kernel version
ARCH=$(uname -m)
KERNEL_VER=$(uname -r)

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
if ! grep -qi 'alinux\|alnx' /etc/os-release 2>/dev/null; then
    echo -e "${YELLOW}Warning: Not an Alinux4 system. Proceeding anyway...${NC}"
fi

# Install common dependencies
echo "Installing common dependencies..."
yum install -y \
    gcc gcc-c++ make binutils \
    flex bison \
    libelf-devel openssl-devel ncurses-devel \
    pahole perl python3 python3-devel \
    git ccache dwarves wget curl kmod

echo -e "${GREEN}✓ Common dependencies installed${NC}"
echo ""

# Install kernel-devel and kernel-headers
echo "Installing kernel development packages..."
yum install -y "kernel-devel-$KERNEL_VER" "kernel-headers-$KERNEL_VER"

echo -e "${GREEN}✓ Kernel development packages installed${NC}"
echo ""

# Verify installation
echo "Verifying installation..."
BUILD_DIR="/lib/modules/$KERNEL_VER/build"
build_dir_ready=1
if [ -d "$BUILD_DIR" ] && [ -f "$BUILD_DIR/Makefile" ]; then
    echo -e "${GREEN}✓ Kernel build directory verified${NC}"
elif [ -L "$BUILD_DIR" ] && [ ! -e "$BUILD_DIR" ]; then
    echo -e "${YELLOW}⚠ Kernel build directory symlink is broken: $BUILD_DIR${NC}"
    build_dir_ready=0
elif [ -d "$BUILD_DIR" ]; then
    echo -e "${YELLOW}⚠ Kernel build directory is missing Kbuild Makefile: $BUILD_DIR${NC}"
    build_dir_ready=0
elif [ -e "$BUILD_DIR" ]; then
    echo -e "${YELLOW}⚠ Kernel build path is not a directory: $BUILD_DIR${NC}"
    build_dir_ready=0
else
    echo -e "${YELLOW}⚠ Kernel build directory not found: $BUILD_DIR${NC}"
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
    echo "The kernel build directory was not found:"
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
