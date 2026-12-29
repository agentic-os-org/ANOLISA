#!/bin/bash
# verify-env.sh - Comprehensive kernel development environment verification
# Usage: ./verify-env.sh

# Don't use set -e as grep may return non-zero

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

OS_RELEASE_FILE="${OS_RELEASE_FILE:-/etc/os-release}"
case "$OS_RELEASE_FILE" in
    "~") [ -n "${HOME:-}" ] && OS_RELEASE_FILE="$HOME" ;;
    "~/"*) [ -n "${HOME:-}" ] && OS_RELEASE_FILE="$HOME/${OS_RELEASE_FILE:2}" ;;
esac
KERNEL_HEADERS_DIR="${KERNEL_HEADERS_DIR:-/usr/include/linux}"

usage() {
    printf '%s\n' \
        'Usage: ./verify-env.sh [-h|--help]' \
        '' \
        'Verify Alinux4, Debian, or Ubuntu kernel development prerequisites, headers,' \
        'tool versions, and compile a temporary test kernel module.'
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

# shellcheck source-path=SCRIPTDIR source=packages.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/packages.sh"

PASS=0
FAIL=0
WARN=0

check_pass() {
    printf '  %b✓%b %s\n' "$GREEN" "$NC" "$1"
    ((PASS++))
}

check_fail() {
    printf '  %b✗%b %s\n' "$RED" "$NC" "$1"
    ((FAIL++))
}

check_warn() {
    printf '  %b⚠%b %s\n' "$YELLOW" "$NC" "$1"
    ((WARN++))
}

fail_build_dir() {
    BUILD_DIR_VALID=0
    check_fail "$1"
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
    printf '    Compilation log (last %s lines):\n' "$(( ${#lines[@]} - start ))"
    for (( i = start; i < ${#lines[@]}; i++ )); do
        printf '      %s\n' "${lines[$i]}"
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
printf '%bStep 1: System Information%b\n' "$BLUE" "$NC"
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
    KERNEL_VER="${KERNEL_VER%$'\r'}"
    is_valid_kernel_ver "$KERNEL_VER" && KERNEL_VER_VALID=1
fi
printf '  Architecture: %s\n' "${ARCH:-unknown}"
printf '  Kernel:       %s\n' "${KERNEL_VER:-unknown}"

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
    OS_NAME=$(read_alinux_os_name "$OS_RELEASE_FILE")
    check_pass "OS: $OS_NAME"
else
    check_warn "Not Alinux4 system (may still work)"
fi
echo ""

PKG_MGR=""
DEB_ARCH=""
if PKG_MGR=$(detect_package_query_manager); then
    if [ "$PKG_MGR" = apt-get ]; then
        DEB_ARCH=$(detect_debian_architecture) || DEB_ARCH=""
    fi
    set_package_lists
fi

# Step 2: Required Packages
printf '%bStep 2: Required Packages%b\n' "$BLUE" "$NC"
if [ -z "$PKG_MGR" ]; then
    check_fail "rpm command not found (cannot verify installed packages; install dpkg-query or rpm)"
elif [ "$PKG_MGR" = apt-get ] && [ -z "$DEB_ARCH" ]; then
    check_fail "cannot determine native Debian package architecture (dpkg --print-architecture failed)"
elif [ "$PKG_MGR" = apt-get ]; then
    for pkg in "${COMMON_PACKAGES[@]}"; do
        if is_dpkg_package_installed "$pkg" "$DEB_ARCH"; then
            check_pass "$pkg"
        else
            check_fail "$pkg (missing)"
        fi
    done
else
    for pkg in "${COMMON_PACKAGES[@]}"; do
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
printf '%bStep 3: Kernel Development Packages%b\n' "$BLUE" "$NC"
if [ "$KERNEL_VER_VALID" -ne 1 ]; then
    if [ "$PKG_MGR" = apt-get ]; then
        check_fail "linux-headers (running kernel version unavailable)"
    else
        check_fail "kernel-devel (running kernel version unavailable)"
        check_fail "kernel-headers (running kernel version unavailable)"
    fi
elif [ -z "$PKG_MGR" ]; then
    check_fail "rpm command not found (cannot verify kernel development packages for $KERNEL_VER)"
elif [ "$PKG_MGR" = apt-get ] && [ -z "$DEB_ARCH" ]; then
    check_fail "cannot determine native Debian package architecture (cannot verify ${KERNEL_PACKAGES[*]})"
elif [ "$PKG_MGR" = apt-get ]; then
    for pkg in "${KERNEL_PACKAGES[@]}"; do
        if is_dpkg_package_installed "$pkg" "$DEB_ARCH"; then
            check_pass "$pkg"
        else
            check_fail "$pkg (missing)"
        fi
    done
else
    for pkg in "${KERNEL_PACKAGES[@]}"; do
        if rpm -q "$pkg" &>/dev/null; then
            check_pass "$pkg"
        else
            check_fail "$pkg"
        fi
    done
fi
echo ""

# Step 4: Kernel Build Directory
printf '%bStep 4: Kernel Build Directory%b\n' "$BLUE" "$NC"
BUILD_DIR="/lib/modules/$KERNEL_VER/build"
if [ -n "${KERNEL_BUILD_DIR:-}" ]; then
    BUILD_DIR="$KERNEL_BUILD_DIR"
    case "$BUILD_DIR" in
        "~") [ -n "${HOME:-}" ] && BUILD_DIR="$HOME" ;;
        "~/"*) [ -n "${HOME:-}" ] && BUILD_DIR="$HOME/${BUILD_DIR:2}" ;;
    esac
fi
ABS_BUILD_DIR="$BUILD_DIR"
BUILD_DIR_VALID=1
if [ "$KERNEL_VER_VALID" -ne 1 ]; then
    fail_build_dir "Build directory unavailable (running kernel version invalid)"
elif contains_control_char "$BUILD_DIR"; then
    fail_build_dir "Build directory path must not contain newlines or control characters"
elif [ -d "$BUILD_DIR" ]; then
    REAL_PATH=$(readlink -f -- "$BUILD_DIR" 2>/dev/null || printf '%s\n' "$BUILD_DIR")
    if contains_control_char "$REAL_PATH"; then
        fail_build_dir "Build directory path must not contain newlines or control characters"
    elif [ ! -r "$BUILD_DIR" ] || [ ! -x "$BUILD_DIR" ]; then
        fail_build_dir "Build directory is not accessible: $REAL_PATH"
    else
        cd_target="$BUILD_DIR"
        case "$cd_target" in
            /*) ;;
            *) cd_target="./$cd_target" ;;
        esac
        if resolved_build_dir=$(CDPATH= cd -- "$cd_target" 2>/dev/null && pwd); then
            ABS_BUILD_DIR="$resolved_build_dir"
        fi
        check_pass "Build directory exists: $REAL_PATH"
        
        # Check Makefile
        if [ -f "$BUILD_DIR/Makefile" ] && [ -r "$BUILD_DIR/Makefile" ]; then
            check_pass "Kbuild Makefile exists"
        elif [ -L "$BUILD_DIR/Makefile" ] && [ ! -e "$BUILD_DIR/Makefile" ]; then
            fail_build_dir "Kbuild Makefile symlink is broken"
        elif [ -f "$BUILD_DIR/Makefile" ]; then
            fail_build_dir "Kbuild Makefile is not readable"
        else
            fail_build_dir "Kbuild Makefile missing"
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
    fail_build_dir "Build directory symlink is broken: $BUILD_DIR"
elif [ -e "$BUILD_DIR" ]; then
    fail_build_dir "Build directory is not a directory: $BUILD_DIR"
else
    fail_build_dir "Build directory not found: $BUILD_DIR"
fi
if [ "$KERNEL_VER_VALID" -eq 1 ] && [ "$BUILD_DIR_VALID" -eq 1 ]; then
    case "$ABS_BUILD_DIR" in
        /*) ;;
        *) ABS_BUILD_DIR="${PWD%/}/$ABS_BUILD_DIR" ;;
    esac
fi
echo ""

# Step 5: Compiler
printf '%bStep 5: Compiler%b\n' "$BLUE" "$NC"
if command -v gcc &>/dev/null; then
    if ! GCC_VERSION=$(version_line gcc); then
        check_fail "gcc --version failed"
    elif gcc_meets_minimum "$GCC_VERSION"; then
        check_pass "GCC: $GCC_VERSION"
    else
        check_fail "GCC >= 10.0 required: $GCC_VERSION"
    fi
    
    # Check GCC plugin support (optional); gcc prints literal "plugin" when absent.
    if PLUGIN_DIR=$(LC_ALL=C gcc -print-file-name=plugin 2>/dev/null); then
        PLUGIN_DIR="${PLUGIN_DIR%%$'\n'*}"
        PLUGIN_DIR="${PLUGIN_DIR%$'\r'}"
        # A runtime-only GCC can ship libcc1plugin.so without the headers
        # included by the kernel's scripts/gcc-plugins/gcc-common.h.
        if [[ "$PLUGIN_DIR" != /* || ! -d "$PLUGIN_DIR" ]]; then
            check_warn "GCC plugins not found (optional)"
        elif [[ -f "$PLUGIN_DIR/include/gcc-plugin.h" && -r "$PLUGIN_DIR/include/gcc-plugin.h" &&
                -f "$PLUGIN_DIR/include/plugin-version.h" && -r "$PLUGIN_DIR/include/plugin-version.h" ]]; then
            check_pass "GCC plugin headers available"
        else
            check_warn "GCC plugin headers not found (optional)"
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
printf '%bStep 6: Build Tools%b\n' "$BLUE" "$NC"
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
printf '%bStep 7: Kernel Headers%b\n' "$BLUE" "$NC"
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
printf '%bStep 8: Test Compilation%b\n' "$BLUE" "$NC"
if [ "$KERNEL_VER_VALID" -ne 1 ]; then
    check_fail "Skipping test compilation (running kernel version unavailable)"
elif [ "$BUILD_DIR_VALID" -ne 1 ]; then
    check_fail "Skipping test compilation (build directory path invalid)"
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
        make_running() {
            [[ "$(jobs -pr)" == "$make_pid" || "$(jobs -ps)" == "$make_pid" ]]
        }

        stop_make() {
            local tick
            trap '' TERM INT HUP
            if [ -n "$make_pid" ]; then
                kill "$make_pid" 2>/dev/null || true
                # Give make time to stop its jobs, but bound cleanup if it ignores TERM.
                for ((tick = 0; tick < 10; tick++)); do
                    make_running || break
                    sleep 0.1 || break
                done
                if make_running; then
                    kill -KILL "$make_pid" 2>/dev/null || true
                fi
                wait "$make_pid" 2>/dev/null || true
            fi
            exit "$1"
        }

        make_pid=""
        trap 'stop_make 143' TERM
        trap 'stop_make 130' INT
        trap 'stop_make 129' HUP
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

        # Pass build and module paths via environment rather than interpolating
        # into Makefile syntax; escape '$' in M= so sub-make keeps it literal.
        export KERNEL_DIR="$ABS_BUILD_DIR"
        export MODULE_DIR="${PWD//\$/\$\$}"
        cat > Makefile << 'EOF' || exit 1
obj-m += test_module.o
all:
	$(MAKE) -C "$$KERNEL_DIR" M="$$MODULE_DIR" modules 2>&1
clean:
	$(MAKE) -C "$$KERNEL_DIR" M="$$MODULE_DIR" clean
EOF

        # The make function runs a subshell. Apply its environment cleanup
        # here so the PID we signal and wait for belongs to make itself.
        (
            clear_make_env
            exec make -s
        ) > "build.log" 2>&1 &
        make_pid=$!
        wait "$make_pid" || exit 2
        make_pid=""
        [ -f "test_module.ko" ] || exit 3
        [ -s "test_module.ko" ] || exit 3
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
printf '  %bPassed:%b   %s\n' "$GREEN" "$NC" "$PASS"
printf '  %bFailed:%b   %s\n' "$RED" "$NC" "$FAIL"
printf '  %bWarnings:%b %s\n' "$YELLOW" "$NC" "$WARN"
echo ""

if [ $FAIL -eq 0 ]; then
    printf '%b✓ Environment is ready for kernel development!%b\n' "$GREEN" "$NC"
    echo ""
    echo "Next steps:"
    echo "  cd examples/hello_module && make"
    exit 0
else
    printf '%b✗ Environment has issues. Please fix the failed checks.%b\n' "$RED" "$NC"
    echo ""
    echo "To fix automatically:"
    echo "  sudo ./scripts/install-deps.sh"
    exit 1
fi
