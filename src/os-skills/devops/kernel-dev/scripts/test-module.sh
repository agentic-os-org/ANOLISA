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

# Parse arguments
MODULE_NAME="${1:?Usage: $0 <module_name> [module_params...]}"
if [[ ! "$MODULE_NAME" =~ ^[A-Za-z0-9_][A-Za-z0-9_-]*$ ]]; then
    printf '%b✗ Invalid module name: %s%b\n' "$RED" "$MODULE_NAME" "$NC" >&2
    exit 1
fi
# Kbuild normalizes dashes in loaded names, but the .ko filename keeps them.
KERNEL_MODULE_NAME="${MODULE_NAME//-/_}"
shift
# Keep the parameters as separate arguments. Joining them into a string and
# re-expanding it would word-split values containing spaces and glob-expand
# values containing *, ? or [] against the current directory.
MODULE_PARAMS=("$@")

# Set once insmod succeeds and cleared once the module is known to be gone, so
# an EXIT trap can unload it when a later step fails or the script is
# interrupted. Without it a failed device check or a bare rmmod error leaves
# the module loaded and the next run trips over it at step 2.
MODULE_LOADED=0

cleanup_module() {
    local rc=$?
    if [ "$MODULE_LOADED" -eq 1 ]; then
        echo -e "${YELLOW}⚠${NC} Test aborted with the module loaded — attempting rmmod..." >&2
        if rmmod "$MODULE_NAME"; then
            echo -e "${YELLOW}⚠${NC} Module was unloaded by the cleanup handler" >&2
        else
            echo -e "${RED}✗${NC} Module '$MODULE_NAME' is STILL LOADED. Inspect:" >&2
            echo "      lsmod | grep '^${KERNEL_MODULE_NAME}' ; dmesg | tail -20" >&2
        fi
    fi
    exit "$rc"
}
trap cleanup_module EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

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
    matches="$(dmesg 2>/dev/null | grep -i -E -- "(^|[^[:alnum:]_-])${token_re}([^[:alnum:]_-]|$)" | tail -n "$tail_lines" || true)"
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
MODULE_DIR=""
for dir in "$BASE_DIR/examples/$MODULE_NAME" "$BASE_DIR/examples/hello_module" "$BASE_DIR/examples/param_module" "$BASE_DIR/examples/proc_module" "$BASE_DIR/examples/char_device" "$SCRIPT_DIR"; do
    if [ -f "$dir/${MODULE_NAME}.ko" ]; then
        MODULE_FILE="$dir/${MODULE_NAME}.ko"
        MODULE_DIR="$dir"
        break
    fi
done

if [ -z "$MODULE_FILE" ]; then
    MODULE_FILE="${SCRIPT_DIR}/${MODULE_NAME}.ko"
    MODULE_DIR="$SCRIPT_DIR"
fi

# The examples create /dev/chardev and /proc/hello_proc, not entries named
# after the module, so resolve DEVICE_NAME/PROC_NAME from the example's
# Makefile or C source before checking the filesystem.
resolve_entry_name() {
    local kind="$1" dir="$2" name="" line trimmed
    if [ -n "$dir" ] && [ -f "$dir/Makefile" ]; then
        while IFS= read -r line || [ -n "$line" ]; do
            line="${line%$'\r'}"
            trimmed="${line#"${line%%[![:space:]]*}"}"
            if [[ "$trimmed" =~ ^${kind}_NAME[[:space:]]*:=[[:space:]]*([^[:space:]]+) ]]; then
                name="${BASH_REMATCH[1]}"
                break
            fi
        done < "$dir/Makefile"
    fi
    if [ -z "$name" ] && [ -n "$dir" ] && [ -f "$dir/${MODULE_NAME}.c" ]; then
        while IFS= read -r line || [ -n "$line" ]; do
            line="${line%$'\r'}"
            trimmed="${line#"${line%%[![:space:]]*}"}"
            if [[ "$trimmed" =~ ^#define[[:space:]]+${kind}_NAME[[:space:]]+\"([^\"]*)\" ]]; then
                name="${BASH_REMATCH[1]}"
                break
            fi
        done < "$dir/${MODULE_NAME}.c"
    fi
    if [ -n "$name" ]; then
        printf '%s\n' "$name"
        return 0
    fi
    printf '%s\n' "$MODULE_NAME"
    return 1
}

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
    printf '%b✗ Module file not found: %s%b\n' "$RED" "$MODULE_FILE" "$NC"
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
        echo -e "${RED}✗${NC} Failed to query loaded modules (lsmod exited with status $lsmod_rc)" >&2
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
        echo -e "${RED}✗${NC} Failed to unload existing module: $MODULE_NAME" >&2
        exit 1
    fi
    sleep 1
    query_lsmod
    if is_module_loaded; then
        echo -e "${RED}✗${NC} Module is still loaded after unload attempt: $MODULE_NAME" >&2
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
MODULE_LOADED=1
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
    # lsmod does not list the module, so the cleanup trap must not claim it is
    # still loaded or try to unload it again.
    MODULE_LOADED=0
    exit 1
fi
echo ""

# Check for device or proc entries (if applicable)
echo -e "${BLUE}Step 5: Check Device/Proc Entries${NC}"
DEVICE_DECLARED=1
DEVICE_NAME=$(resolve_entry_name DEVICE "$MODULE_DIR") || DEVICE_DECLARED=0
PROC_DECLARED=1
PROC_NAME=$(resolve_entry_name PROC "$MODULE_DIR") || PROC_DECLARED=0
DEVICE_FILE="/dev/${DEVICE_NAME}"
PROC_FILE="/proc/${PROC_NAME}"

if [ "$DEVICE_DECLARED" -eq 1 ]; then
    if [ -c "$DEVICE_FILE" ]; then
        echo -e "${GREEN}✓${NC} Character device found: $DEVICE_FILE"
        ls -l "$DEVICE_FILE"
    else
        echo -e "${RED}✗${NC} Expected device entry not found: $DEVICE_FILE"
        exit 1
    fi
fi
if [ "$PROC_DECLARED" -eq 1 ]; then
    if [ -f "$PROC_FILE" ]; then
        echo -e "${GREEN}✓${NC} Proc entry found: $PROC_FILE"
        ls -l "$PROC_FILE"
    else
        echo -e "${RED}✗${NC} Expected proc entry not found: $PROC_FILE"
        exit 1
    fi
fi
if [ "$DEVICE_DECLARED" -eq 0 ] && [ "$PROC_DECLARED" -eq 0 ]; then
    if [ -c "$DEVICE_FILE" ]; then
        echo -e "${GREEN}✓${NC} Character device found: $DEVICE_FILE"
        ls -l "$DEVICE_FILE"
    elif [ -f "$PROC_FILE" ]; then
        echo -e "${GREEN}✓${NC} Proc entry found: $PROC_FILE"
        ls -l "$PROC_FILE"
    else
        echo -e "${YELLOW}ℹ${NC} No device or proc entry (this may be normal)"
    fi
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
if ! rmmod "$MODULE_NAME"; then
    # Keep MODULE_LOADED set so the EXIT trap reports the still-loaded state
    # instead of a bare set -e abort with no diagnosis.
    echo -e "${RED}✗${NC} rmmod failed — module remains loaded." >&2
    echo "  A buggy module exit path usually causes this; check dmesg for output from ${KERNEL_MODULE_NAME}_exit." >&2
    exit 1
fi
MODULE_LOADED=0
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
echo -e "${GREEN}✓${NC} All tests passed for $MODULE_NAME"
