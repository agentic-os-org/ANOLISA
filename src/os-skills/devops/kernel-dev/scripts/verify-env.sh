#!/bin/bash
# verify-env.sh - Comprehensive kernel development environment verification
# Usage: ./verify-env.sh

# Don't use set -e as grep may return non-zero

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

OS_RELEASE_FILE="/etc/os-release"
KERNEL_HEADERS_DIR="/usr/include/linux"

usage() {
    printf '%s\n' \
        'Usage: ./verify-env.sh [-h|--help]' \
        '' \
        'Verify Alinux4 kernel development prerequisites, headers, tool versions,' \
        'and compile a temporary test kernel module.'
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

# Keep caller make flags such as -n, -t or -e out of the probe build.
# MAKE_TERMOUT/MAKE_TERMERR are cleared so probe output stays local.
clear_make_environment() {
    unset MAKEFLAGS MFLAGS GNUMAKEFLAGS MAKEFILES MAKEOVERRIDES MAKELEVEL MAKE
    unset MAKE_TERMOUT MAKE_TERMERR
}

is_valid_kernel_ver() {
    local ver="$1"
    [ -n "$ver" ] || return 1
    case "$ver" in
        .|..|-*) return 1 ;;
    esac
    [[ "$ver" =~ ^[A-Za-z0-9._+-]+$ ]]
}

is_alinux_os_release() {
    local file="$1" line trimmed key
    [ -f "$file" ] && [ -r "$file" ] || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        trimmed="${line#"${line%%[![:space:]]*}"}"
        case "$trimmed" in
            ""|\#*) continue ;;
        esac
        key="${trimmed%%=*}"
        [ "$key" != "$trimmed" ] || continue
        # Only the identity fields decide what the host is: a mirror URL or a
        # VERSION such as "22.04 (alinux-derived)" must not make an Ubuntu
        # host look like Alinux4.
        case "$key" in
            ID|ID_LIKE|NAME|PRETTY_NAME|VARIANT|VARIANT_ID|CPE_NAME) ;;
            *) continue ;;
        esac
        case "${trimmed#*=}" in
            *[Aa][Ll][Ii][Nn][Uu][Xx]*|*[Aa][Ll][Nn][Xx]*) return 0 ;;
        esac
    done < "$file"
    return 1
}

read_os_release_field() {
    local file="$1" key="$2" line trimmed value="" found=0
    [ -f "$file" ] && [ -r "$file" ] || return 1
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
                found=1
                ;;
        esac
    done < "$file"
    [ "$found" -eq 1 ] && [[ "$value" =~ [^[:space:]] ]] || return 1
    printf '%s\n' "$value"
}

query_rpm_version() {
    local output first_line
    output=$(LC_ALL=C rpm -q --qf '%{VERSION}\n' "$1" 2>/dev/null) || return 1
    first_line="${output%%$'\n'*}"
    first_line="${first_line%$'\r'}"
    [[ "$first_line" =~ [^[:space:]] ]] || return 2
    printf '%s\n' "$first_line"
}

print_log_excerpt() {
    local log_file="$1" max_lines="${2:-5}" lines=() line start=0 i
    [ -r "$log_file" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        [[ "$line" =~ [^[:space:]] ]] && lines+=("$line")
    done < "$log_file"
    [ "${#lines[@]}" -gt 0 ] || return 0
    [ "${#lines[@]}" -gt "$max_lines" ] && start=$(( ${#lines[@]} - max_lines ))
    echo "    Compilation log (last $(( ${#lines[@]} - start )) lines):"
    for (( i = start; i < ${#lines[@]}; i++ )); do
        echo "      ${lines[$i]}"
    done
}

TEST_DIR=""
COMPILE_PID=""
cleanup_test_dir() {
    if [ -n "$COMPILE_PID" ]; then
        kill "$COMPILE_PID" 2>/dev/null || true
        wait "$COMPILE_PID" 2>/dev/null || true
        COMPILE_PID=""
    fi
    if [ -n "$TEST_DIR" ] && [ -d "$TEST_DIR" ]; then
        rm -rf -- "$TEST_DIR"
        TEST_DIR=""
    fi
}
trap cleanup_test_dir EXIT
trap 'cleanup_test_dir; exit 130' INT
trap 'cleanup_test_dir; exit 143' TERM
trap 'cleanup_test_dir; exit 129' HUP

echo "========================================"
echo "  Kernel Development Environment Verification"
echo "========================================"
echo ""

# Step 1: System Information
echo -e "${BLUE}Step 1: System Information${NC}"
ARCH=""
ARCH_OK=0
if ARCH=$(LC_ALL=C uname -m 2>/dev/null); then
    ARCH="${ARCH%%$'\n'*}"
    ARCH="${ARCH%$'\r'}"
    [[ "$ARCH" =~ [^[:space:]] ]] && ARCH_OK=1
fi
KERNEL_VER=""
KERNEL_VER_VALID=0
if KERNEL_VER=$(LC_ALL=C uname -r 2>/dev/null); then
    KERNEL_VER="${KERNEL_VER%%$'\n'*}"
    KERNEL_VER="${KERNEL_VER%$'\r'}"
    is_valid_kernel_ver "$KERNEL_VER" && KERNEL_VER_VALID=1
fi
echo "  Architecture: ${ARCH:-unknown}"
echo "  Kernel:       ${KERNEL_VER:-unknown}"

if [ "$ARCH_OK" -ne 1 ]; then
    check_fail "Failed to detect host architecture (uname -m failed)"
else
    case "$ARCH" in
        x86_64|aarch64) check_pass "Architecture supported ($ARCH)" ;;
        *) check_fail "Unsupported architecture ($ARCH)" ;;
    esac
fi

if [ "$KERNEL_VER_VALID" -ne 1 ]; then
    check_fail "Failed to detect valid running kernel version (uname -r)"
fi

if is_alinux_os_release "$OS_RELEASE_FILE"; then
    OS_NAME=$(read_os_release_field "$OS_RELEASE_FILE" "PRETTY_NAME" \
        || read_os_release_field "$OS_RELEASE_FILE" "NAME" \
        || echo "Alinux4")
    check_pass "OS: $OS_NAME"
else
    check_warn "Not Alinux4 system (may still work)"
fi
echo ""

# Step 2: Required Packages
echo -e "${BLUE}Step 2: Required Packages${NC}"
PACKAGES=("gcc" "gcc-c++" "make" "binutils" "flex" "bison" "libelf-devel" "openssl-devel" "ncurses-devel" "pahole" "perl" "python3" "kmod")
RPM_AVAILABLE=0
command -v rpm &>/dev/null && RPM_AVAILABLE=1

if [ "$RPM_AVAILABLE" -ne 1 ]; then
    check_fail "rpm command not found (cannot verify installed RPM packages)"
else
    for pkg in "${PACKAGES[@]}"; do
        rc=0
        VERSION=$(query_rpm_version "$pkg") || rc=$?
        if [ "$rc" -eq 0 ]; then
            check_pass "$pkg ($VERSION)"
        elif [ "$rc" -eq 2 ]; then
            check_fail "$pkg (rpm query returned empty version)"
        else
            check_fail "$pkg (missing)"
        fi
    done
fi
echo ""

# Step 3: Kernel Development Packages
echo -e "${BLUE}Step 3: Kernel Development Packages${NC}"
if [ "$KERNEL_VER_VALID" -ne 1 ]; then
    check_fail "kernel-devel (running kernel version unavailable)"
    check_fail "kernel-headers (running kernel version unavailable)"
elif [ "$RPM_AVAILABLE" -ne 1 ]; then
    check_fail "rpm command not found (cannot verify kernel-devel-$KERNEL_VER or kernel-headers-$KERNEL_VER)"
else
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
fi
echo ""

# Step 4: Kernel Build Directory
echo -e "${BLUE}Step 4: Kernel Build Directory${NC}"
BUILD_DIR="/lib/modules/$KERNEL_VER/build"
if [ "$KERNEL_VER_VALID" -ne 1 ]; then
    check_fail "Build directory unavailable (running kernel version invalid)"
elif [ -d "$BUILD_DIR" ]; then
    REAL_PATH=$(readlink -f "$BUILD_DIR" 2>/dev/null || echo "$BUILD_DIR")
    if [ ! -r "$BUILD_DIR" ] || [ ! -x "$BUILD_DIR" ]; then
        check_fail "Build directory is not accessible: $REAL_PATH"
    else
        check_pass "Build directory exists: $REAL_PATH"
        
        # Check Makefile
        if [ -f "$BUILD_DIR/Makefile" ] && [ -r "$BUILD_DIR/Makefile" ]; then
            check_pass "Kbuild Makefile exists"
        elif [ -L "$BUILD_DIR/Makefile" ] && [ ! -e "$BUILD_DIR/Makefile" ]; then
            check_fail "Kbuild Makefile symlink is broken"
        elif [ -f "$BUILD_DIR/Makefile" ]; then
            check_fail "Kbuild Makefile is not readable"
        else
            check_fail "Kbuild Makefile missing"
        fi
        
        # Check Module.symvers
        if [ -f "$BUILD_DIR/Module.symvers" ] && [ -r "$BUILD_DIR/Module.symvers" ]; then
            check_pass "Module.symvers exists"
        elif [ -f "$BUILD_DIR/Module.symvers" ]; then
            check_warn "Module.symvers is not readable (may affect some modules)"
        else
            check_warn "Module.symvers missing (may affect some modules)"
        fi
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
    local output first_line
    if [ "${2:-}" = "--combined" ]; then
        output=$(LC_ALL=C "$1" --version 2>&1) || return 1
    else
        output=$(LC_ALL=C "$1" --version 2>/dev/null) || return 1
    fi
    first_line="${output%%$'\n'*}"
    first_line="${first_line%$'\r'}"
    [[ "$first_line" =~ [^[:space:]] ]] || return 1
    printf '%s\n' "$first_line"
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
    
    # Check GCC plugin support (optional); gcc prints literal "plugin" when absent.
    if PLUGIN_DIR=$(LC_ALL=C gcc -print-file-name=plugin 2>/dev/null); then
        PLUGIN_DIR="${PLUGIN_DIR%%$'\n'*}"
        PLUGIN_DIR="${PLUGIN_DIR%$'\r'}"
        if [ -n "$PLUGIN_DIR" ] && [ "$PLUGIN_DIR" != "plugin" ] && [[ "$PLUGIN_DIR" = /* ]] && [ -d "$PLUGIN_DIR" ]; then
            check_pass "GCC plugins available"
        else
            check_warn "GCC plugins not found (optional)"
        fi
    else
        check_warn "GCC plugins probe failed (optional)"
    fi
else
    check_fail "GCC not found"
fi

if command -v cc &>/dev/null; then
    if LC_ALL=C cc --version &>/dev/null; then
        check_pass "CC linker available"
    else
        check_warn "CC linker probe failed"
    fi
else
    check_warn "CC linker not found"
fi
echo ""

# Step 6: Build Tools
echo -e "${BLUE}Step 6: Build Tools${NC}"
if command -v make &>/dev/null; then
    make_banner='^(GNU )?Make[[:space:]]+([0-9]+)(\.[0-9]+)*([[:space:]]|$)'
    if ! MAKE_VERSION=$(clear_make_environment; version_line make); then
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
    if KMOD_VERSION=$(version_line kmod --combined); then
        check_pass "Kmod: $KMOD_VERSION"
    else
        check_fail "kmod --version failed"
    fi
else
    check_fail "Kmod not found"
fi

if command -v git &>/dev/null; then
    if GIT_VERSION=$(version_line git); then
        check_pass "$GIT_VERSION"
    else
        check_warn "git --version failed (optional)"
    fi
else
    check_warn "Git not found (optional)"
fi

if command -v ccache &>/dev/null; then
    if CCACHE_VERSION=$(version_line ccache); then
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
HEADER_COUNT=0
if [ -d "$KERNEL_HEADERS_DIR" ] && [ -r "$KERNEL_HEADERS_DIR" ] && [ -x "$KERNEL_HEADERS_DIR" ]; then
    shopt -s nullglob
    for hdr in "$KERNEL_HEADERS_DIR"/*.h; do
        [ -f "$hdr" ] && [ -r "$hdr" ] && ((HEADER_COUNT++))
    done
    shopt -u nullglob
fi
if [ "$HEADER_COUNT" -gt 0 ]; then
    check_pass "Kernel headers installed ($HEADER_COUNT files)"
else
    check_fail "Kernel headers not found"
fi

if [ -f "$KERNEL_HEADERS_DIR/version.h" ] && [ -r "$KERNEL_HEADERS_DIR/version.h" ]; then
    check_pass "version.h exists"
elif [ -f "$KERNEL_HEADERS_DIR/version.h" ]; then
    check_warn "version.h is not readable"
else
    check_warn "version.h missing"
fi
echo ""

# Step 8: Test Compilation
echo -e "${BLUE}Step 8: Test Compilation${NC}"
if [ "$KERNEL_VER_VALID" -ne 1 ]; then
    check_fail "Skipping test compilation (running kernel version unavailable)"
elif ! TEST_DIR=$(mktemp -d 2>/dev/null) || [ -z "$TEST_DIR" ] || [ ! -d "$TEST_DIR" ]; then
    TEST_DIR=""
    check_fail "Cannot create temporary compilation directory"
else
    if ABS_TEST_DIR=$(CDPATH= cd -- "$TEST_DIR" 2>/dev/null && pwd); then
        TEST_DIR="$ABS_TEST_DIR"
    fi
    BUILD_LOG="$TEST_DIR/build.log"
    # Keep the caller's directory intact, including when cd or fixture writes fail.
    (
        make_pid=""
        trap '[ -n "$make_pid" ] && kill "$make_pid" 2>/dev/null || true; exit 143' TERM
        trap '[ -n "$make_pid" ] && kill "$make_pid" 2>/dev/null || true; exit 130' INT
        trap '[ -n "$make_pid" ] && kill "$make_pid" 2>/dev/null || true; exit 129' HUP
        clear_make_environment
        export TMPDIR="$TEST_DIR"
        CDPATH= cd -- "$TEST_DIR" || exit 1
        cat > test_module.c << 'EOF' || exit 1
#include <linux/init.h>
#include <linux/module.h>
MODULE_LICENSE("GPL");
static int __init test_init(void) { return 0; }
static void __exit test_exit(void) {}
module_init(test_init);
module_exit(test_exit);
EOF

        {
            printf 'obj-m += test_module.o\n'
            printf 'KERNEL_DIR := %s\n' "$BUILD_DIR"
            cat << 'EOF'
all:
	$(MAKE) -C "$(KERNEL_DIR)" M="$(CURDIR)" modules 2>&1
clean:
	$(MAKE) -C "$(KERNEL_DIR)" M="$(CURDIR)" clean
EOF
        } > Makefile || exit 1

        make -s > "build.log" 2>&1 &
        make_pid=$!
        wait "$make_pid" || exit 2
        make_pid=""
        [ -f "test_module.ko" ] || exit 3
        [ -r "test_module.ko" ] || exit 4
    ) &
    COMPILE_PID=$!
    wait "$COMPILE_PID"
    compile_rc=$?
    COMPILE_PID=""
    if [ "$compile_rc" -eq 0 ]; then
        check_pass "Test module compiled successfully"
    else
        case "$compile_rc" in
            2)
                check_fail "Test module compilation failed"
                [ -s "$BUILD_LOG" ] && print_log_excerpt "$BUILD_LOG" 5
                ;;
            3) check_fail "Test module compilation produced no output" ;;
            4) check_fail "Test module compilation produced unreadable output" ;;
            *) check_fail "Cannot prepare temporary compilation directory" ;;
        esac
    fi
    cleanup_test_dir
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
