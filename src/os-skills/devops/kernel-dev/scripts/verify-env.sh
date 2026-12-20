#!/bin/bash
# verify-env.sh - Comprehensive kernel development environment verification
# Usage: ./verify-env.sh

# Don't use set -e as grep may return non-zero

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

PASS=0
FAIL=0
WARN=0

check_pass() {
    echo -e "  ${GREEN}✓${NC} $1"
    ((PASS++))
}

check_fail() {
    echo -e "  ${RED}✗${NC} $1"
    ((FAIL++))
}

check_warn() {
    echo -e "  ${YELLOW}⚠${NC} $1"
    ((WARN++))
}

echo "========================================"
echo "  Kernel Development Environment Verification"
echo "========================================"
echo ""

# Step 1: System Information
echo -e "${BLUE}Step 1: System Information${NC}"
ARCH=$(uname -m)
KERNEL_VER=$(uname -r)
echo "  Architecture: $ARCH"
echo "  Kernel:       $KERNEL_VER"

case "$ARCH" in
    x86_64|aarch64) check_pass "Architecture supported ($ARCH)" ;;
    *) check_fail "Unsupported architecture ($ARCH)" ;;
esac

if grep -qi 'alinux\|alnx' /etc/os-release 2>/dev/null; then
    OS_NAME=$(grep -im1 '^PRETTY_NAME=' /etc/os-release 2>/dev/null | cut -d'"' -f2 || true)
    OS_NAME="${OS_NAME:-Alinux4}"
    check_pass "OS: $OS_NAME"
else
    check_warn "Not Alinux4 system (may still work)"
fi
echo ""

# Step 2: Required Packages
echo -e "${BLUE}Step 2: Required Packages${NC}"
PACKAGES=("gcc" "gcc-c++" "make" "binutils" "flex" "bison" "libelf-devel" "openssl-devel" "ncurses-devel" "pahole" "perl" "python3" "kmod")

for pkg in "${PACKAGES[@]}"; do
    if rpm -q "$pkg" &>/dev/null; then
        VERSION=$(rpm -q "$pkg" --qf '%{VERSION}\n' 2>/dev/null | head -1)
        check_pass "$pkg ($VERSION)"
    else
        check_fail "$pkg (missing)"
    fi
done
echo ""

# Step 3: Kernel Development Packages
echo -e "${BLUE}Step 3: Kernel Development Packages${NC}"
DEVEL_PKG="kernel-devel-$KERNEL_VER"
HEADERS_PKG="kernel-headers-$KERNEL_VER"

if rpm -q "$DEVEL_PKG" &>/dev/null; then
    check_pass "$DEVEL_PKG"
else
    check_fail "$DEVEL_PKG"
fi

if rpm -q "$HEADERS_PKG" &>/dev/null; then
    check_pass "$HEADERS_PKG"
else
    check_fail "$HEADERS_PKG"
fi
echo ""

# Step 4: Kernel Build Directory
echo -e "${BLUE}Step 4: Kernel Build Directory${NC}"
BUILD_DIR="/lib/modules/$KERNEL_VER/build"
if [ -d "$BUILD_DIR" ]; then
    REAL_PATH=$(readlink -f "$BUILD_DIR" 2>/dev/null || echo "$BUILD_DIR")
    check_pass "Build directory exists: $REAL_PATH"
    
    # Check Makefile
    if [ -f "$BUILD_DIR/Makefile" ]; then
        check_pass "Kbuild Makefile exists"
    else
        check_fail "Kbuild Makefile missing"
    fi
    
    # Check Module.symvers
    if [ -f "$BUILD_DIR/Module.symvers" ]; then
        check_pass "Module.symvers exists"
    else
        check_warn "Module.symvers missing (may affect some modules)"
    fi
elif [ -L "$BUILD_DIR" ] && [ ! -e "$BUILD_DIR" ]; then
    check_fail "Build directory symlink is broken: $BUILD_DIR"
elif [ -e "$BUILD_DIR" ]; then
    check_fail "Build directory is not a directory: $BUILD_DIR"
else
    check_fail "Build directory not found: $BUILD_DIR"
fi
echo ""

# Keep the probe's exit status; piping through head would mask failures.
version_line() {
    local output
    output=$(LC_ALL=C "$1" --version) || return 1
    printf '%s\n' "${output%%$'\n'*}"
}

# Step 5: Compiler
echo -e "${BLUE}Step 5: Compiler${NC}"
if command -v gcc &>/dev/null; then
    # Ignore distribution versions in e.g. gcc (Ubuntu 9.5.0-1~22.04) 9.5.0.
    gcc_banner='^([^[:space:]]+-)?gcc(-[0-9.]+)?[[:space:]]+(\([^)]*\)[[:space:]]+)?([0-9]+)(\.[0-9]+)*([[:space:]]|$)'
    if ! GCC_VERSION=$(version_line gcc); then
        check_fail "gcc --version failed"
    elif [[ $GCC_VERSION =~ $gcc_banner ]] && [ "${BASH_REMATCH[4]}" -ge 10 ]; then
        check_pass "GCC: $GCC_VERSION"
    else
        check_fail "GCC >= 10.0 required: $GCC_VERSION"
    fi
    
    # Check GCC plugin support (optional)
    if [ -d "$(gcc -print-file-name=plugin)" ]; then
        check_pass "GCC plugins available"
    else
        check_warn "GCC plugins not found (optional)"
    fi
else
    check_fail "GCC not found"
fi

if command -v cc &>/dev/null; then
    check_pass "CC linker available"
else
    check_warn "CC linker not found"
fi
echo ""

# Step 6: Build Tools
echo -e "${BLUE}Step 6: Build Tools${NC}"
if command -v make &>/dev/null; then
    make_banner='^(GNU )?Make[[:space:]]+([0-9]+)(\.[0-9]+)*([[:space:]]|$)'
    if ! MAKE_VERSION=$(version_line make); then
        check_fail "make --version failed"
    elif [[ $MAKE_VERSION =~ $make_banner ]] && [ "${BASH_REMATCH[2]}" -ge 4 ]; then
        check_pass "Make: $MAKE_VERSION"
    else
        check_fail "Make >= 4.0 required: $MAKE_VERSION"
    fi
else
    check_fail "Make not found"
fi

if command -v kmod &>/dev/null; then
    if KMOD_VERSION=$(LC_ALL=C kmod --version 2>&1) && [[ -n $KMOD_VERSION ]]; then
        check_pass "Kmod: ${KMOD_VERSION%%$'\n'*}"
    else
        check_fail "kmod --version failed"
    fi
else
    check_fail "Kmod not found"
fi

if command -v git &>/dev/null; then
    if GIT_VERSION=$(version_line git) && [[ -n $GIT_VERSION ]]; then
        check_pass "$GIT_VERSION"
    else
        check_warn "git --version failed (optional)"
    fi
else
    check_warn "Git not found (optional)"
fi

if command -v ccache &>/dev/null; then
    if CCACHE_VERSION=$(version_line ccache) && [[ -n $CCACHE_VERSION ]]; then
        check_pass "$CCACHE_VERSION"
    else
        check_warn "ccache --version failed (optional)"
    fi
else
    check_warn "Ccache not found (optional, for faster builds)"
fi
echo ""

# Step 7: Kernel Headers
echo -e "${BLUE}Step 7: Kernel Headers${NC}"
HEADER_COUNT=$(ls /usr/include/linux/*.h 2>/dev/null | wc -l)
if [ "$HEADER_COUNT" -gt 0 ]; then
    check_pass "Kernel headers installed ($HEADER_COUNT files)"
else
    check_fail "Kernel headers not found"
fi

if [ -f "/usr/include/linux/version.h" ]; then
    check_pass "version.h exists"
else
    check_warn "version.h missing"
fi
echo ""

# Step 8: Test Compilation
echo -e "${BLUE}Step 8: Test Compilation${NC}"
if ! TEST_DIR=$(mktemp -d) || [ -z "$TEST_DIR" ] || [ ! -d "$TEST_DIR" ]; then
    check_fail "Cannot create temporary compilation directory"
else
    # Keep the caller's directory intact, including when cd or fixture writes fail.
    if (
        cd "$TEST_DIR" || exit 1
        cat > test_module.c << 'EOF' || exit 1
#include <linux/init.h>
#include <linux/module.h>
MODULE_LICENSE("GPL");
static int __init test_init(void) { return 0; }
static void __exit test_exit(void) {}
module_init(test_init);
module_exit(test_exit);
EOF

        cat > Makefile << 'EOF' || exit 1
obj-m += test_module.o
KERNEL_DIR := /lib/modules/$(shell uname -r)/build
PWD := $(shell pwd)
all:
	make -C $(KERNEL_DIR) M=$(PWD) modules 2>&1
clean:
	make -C $(KERNEL_DIR) M=$(PWD) clean
EOF

        make -s > /dev/null 2>&1 || exit 2
        [ -f "test_module.ko" ] || exit 3
    ); then
        check_pass "Test module compiled successfully"
    else
        case $? in
            2) check_fail "Test module compilation failed" ;;
            3) check_fail "Test module compilation produced no output" ;;
            *) check_fail "Cannot prepare temporary compilation directory" ;;
        esac
    fi
    rm -rf -- "$TEST_DIR"
fi
echo ""

# Summary
echo "========================================"
echo "  Summary"
echo "========================================"
echo -e "  ${GREEN}Passed:${NC}   $PASS"
echo -e "  ${RED}Failed:${NC}   $FAIL"
echo -e "  ${YELLOW}Warnings:${NC} $WARN"
echo ""

if [ $FAIL -eq 0 ]; then
    echo -e "${GREEN}✓ Environment is ready for kernel development!${NC}"
    echo ""
    echo "Next steps:"
    echo "  cd examples/hello_module && make"
    exit 0
else
    echo -e "${RED}✗ Environment has issues. Please fix the failed checks.${NC}"
    echo ""
    echo "To fix automatically:"
    echo "  sudo ./scripts/install-deps.sh"
    exit 1
fi
