#!/bin/bash
# test-module.sh - Automated kernel module testing script
# Usage: ./test-module.sh <module_name> [module_params...]
# Example: ./test-module.sh hello_module
#          ./test-module.sh param_module greeting="Welcome" repeat_count=3
#          ./test-module.sh param_module 'greeting=Hello World' 'pattern=*'

set -e

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

# Print colored diagnostics without interpreting backslash escapes in values.
print_colored() {
    printf '%b%s%b\n' "$1" "$2" "$NC"
}

print_status() {
    printf '%b%s%b %s\n' "$1" "$2" "$NC" "$3"
}

# Parse arguments
MODULE_NAME="${1:?Usage: $0 <module_name> [module_params...]}"
if [[ ! "$MODULE_NAME" =~ ^[A-Za-z0-9_][A-Za-z0-9_-]*$ ]]; then
    print_colored "$RED" "✗ Invalid module name: $MODULE_NAME" >&2
    exit 1
fi
# Kbuild normalizes dashes in loaded names, but the .ko filename keeps them.
KERNEL_MODULE_NAME="${MODULE_NAME//-/_}"
shift
# Keep the parameters as separate arguments. Joining them into a string and
# re-expanding it would word-split values containing spaces and glob-expand
# values containing *, ? or [] against the current directory.
MODULE_PARAMS=("$@")

# Filter dmesg by bounded module token before tail so unrelated kernel log
# bursts do not hide module diagnostics or match similarly named modules.
print_recent_dmesg() {
    local tail_lines="$1"
    local token_re matches
    if [ "$KERNEL_MODULE_NAME" != "$MODULE_NAME" ]; then
        token_re="(${MODULE_NAME}|${KERNEL_MODULE_NAME})"
    else
        token_re="$MODULE_NAME"
    fi
    matches="$(dmesg | grep -i -E -- "(^|[^[:alnum:]_-])${token_re}([^[:alnum:]_-]|$)" | tail -n "$tail_lines" || true)"
    if [ -n "$matches" ]; then
        printf '%s\n' "$matches"
    else
        echo "No logs found"
    fi
}

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BASE_DIR="$(dirname "$SCRIPT_DIR")"

# Search for module file in examples directories
MODULE_FILE=""
for dir in "$BASE_DIR/examples/$MODULE_NAME" "$BASE_DIR/examples/hello_module" "$BASE_DIR/examples/param_module" "$BASE_DIR/examples/proc_module" "$BASE_DIR/examples/char_device" "$SCRIPT_DIR"; do
    if [ -f "$dir/${MODULE_NAME}.ko" ]; then
        MODULE_FILE="$dir/${MODULE_NAME}.ko"
        break
    fi
done

if [ -z "$MODULE_FILE" ]; then
    MODULE_FILE="${SCRIPT_DIR}/${MODULE_NAME}.ko"
fi

echo "========================================"
echo "  Kernel Module Test Suite"
echo "========================================"
echo ""
echo "Module: $MODULE_NAME"
echo "Path:   $MODULE_FILE"
if [ "${#MODULE_PARAMS[@]}" -gt 0 ]; then
    echo "Params: ${MODULE_PARAMS[*]}"
fi
echo ""

# Check if module file exists
if [ ! -f "$MODULE_FILE" ]; then
    print_colored "$RED" "✗ Module file not found: $MODULE_FILE"
    echo "Please compile the module first: make"
    exit 1
fi
echo -e "${GREEN}✓${NC} Module file found"

# Check if running as root
if [ "$EUID" -ne 0 ]; then 
    echo -e "${YELLOW}⚠${NC} This script requires root privileges"
    echo "Please run with sudo: sudo $0 $MODULE_NAME"
    exit 1
fi

# Get module info
echo ""
echo -e "${BLUE}Step 1: Module Information${NC}"
modinfo "$MODULE_FILE"
echo ""

# Match the exact module name in lsmod output: the first column is the
# module name followed by whitespace, so a longer module whose name starts
# with this one (hello_module2 vs hello_module) must not be confused with it.
LSMOD_OUTPUT=""
query_lsmod() {
    local lsmod_rc=0
    LSMOD_OUTPUT="$(lsmod)" || lsmod_rc=$?
    if [ "$lsmod_rc" -ne 0 ]; then
        print_status "$RED" "✗" "Failed to query loaded modules (lsmod exited with status $lsmod_rc)" >&2
        exit 1
    fi
}

is_module_loaded() {
    grep -q -- "^${KERNEL_MODULE_NAME}[[:space:]]" <<< "$LSMOD_OUTPUT"
}

# Check if module is already loaded
echo -e "${BLUE}Step 2: Check Existing Module${NC}"
query_lsmod
if is_module_loaded; then
    echo -e "${YELLOW}⚠${NC} Module is already loaded, unloading..."
    if ! rmmod "$MODULE_NAME"; then
        print_status "$RED" "✗" "Failed to unload existing module: $MODULE_NAME" >&2
        exit 1
    fi
    sleep 1
    query_lsmod
    if is_module_loaded; then
        print_status "$RED" "✗" "Module is still loaded after unload attempt: $MODULE_NAME" >&2
        exit 1
    fi
fi
echo -e "${GREEN}✓${NC} Module is not loaded"
echo ""

# Load module
echo -e "${BLUE}Step 3: Loading Module${NC}"
if [ "${#MODULE_PARAMS[@]}" -gt 0 ]; then
    echo "Loading with parameters: ${MODULE_PARAMS[*]}"
    insmod "$MODULE_FILE" "${MODULE_PARAMS[@]}"
else
    insmod "$MODULE_FILE"
fi
echo -e "${GREEN}✓${NC} Module loaded"
echo ""

# Verify module is loaded
echo -e "${BLUE}Step 4: Verify Module Loaded${NC}"
query_lsmod
if is_module_loaded; then
    echo -e "${GREEN}✓${NC} Module is loaded"
    grep -- "^${KERNEL_MODULE_NAME}[[:space:]]" <<< "$LSMOD_OUTPUT"
else
    echo -e "${RED}✗${NC} Module failed to load"
    exit 1
fi
echo ""

# Check for device or proc entries (if applicable)
echo -e "${BLUE}Step 5: Check Device/Proc Entries${NC}"
DEVICE_FILE="/dev/${MODULE_NAME}"
PROC_FILE="/proc/${MODULE_NAME}"

if [ -c "$DEVICE_FILE" ]; then
    print_status "$GREEN" "✓" "Character device found: $DEVICE_FILE"
    ls -l "$DEVICE_FILE"
elif [ -f "$PROC_FILE" ]; then
    print_status "$GREEN" "✓" "Proc entry found: $PROC_FILE"
    ls -l "$PROC_FILE"
else
    echo -e "${YELLOW}ℹ${NC} No device or proc entry (this may be normal)"
fi
echo ""

# View kernel logs
echo -e "${BLUE}Step 6: Kernel Logs (dmesg)${NC}"
print_recent_dmesg 10
echo ""

# Test duration
echo -e "${BLUE}Step 7: Test Duration${NC}"
echo "Module will remain loaded for 3 seconds..."
sleep 3
echo ""

# Unload module
echo -e "${BLUE}Step 8: Unloading Module${NC}"
rmmod "$MODULE_NAME"
echo -e "${GREEN}✓${NC} Module unloaded"
echo ""

# Verify module is unloaded
echo -e "${BLUE}Step 9: Verify Module Unloaded${NC}"
query_lsmod
if is_module_loaded; then
    echo -e "${RED}✗${NC} Module failed to unload"
    exit 1
else
    echo -e "${GREEN}✓${NC} Module is unloaded"
fi
echo ""

# Final kernel logs
echo -e "${BLUE}Step 10: Final Kernel Logs${NC}"
print_recent_dmesg 5
echo ""

# Summary
echo "========================================"
echo -e "  ${GREEN}Test Complete!${NC}"
echo "========================================"
echo ""
print_status "$GREEN" "✓" "All tests passed for $MODULE_NAME"
