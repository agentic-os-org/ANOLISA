#!/bin/bash
# Shared by the dependency check, module setup and kernel build scripts.

detect_package_manager() {
    if command -v apt-get &>/dev/null && command -v dpkg-query &>/dev/null; then
        echo apt-get
    elif command -v dnf &>/dev/null; then
        echo dnf
    elif command -v yum &>/dev/null; then
        echo yum
    elif command -v apt-get &>/dev/null; then
        echo apt-get
    else
        echo "Error: no supported package manager found (apt-get, dnf or yum)." >&2
        return 1
    fi
}

# Return success when the first argument matches one of the remaining
# package names, so callers can avoid repeating a package in install hints.
contains_package() {
    local needle="$1" pkg
    shift
    for pkg in "$@"; do
        if [ "$pkg" = "$needle" ]; then
            return 0
        fi
    done
    return 1
}

# The module installer also needs Kbuild for the running kernel. A source
# build uses its own tree and can run without matching host headers.
# The calling scripts consume the package arrays.
# shellcheck disable=SC2034
set_package_lists() {
    local python_dev
    if [ "$PKG_MGR" = apt-get ]; then
        PACKAGES=(gcc g++ make binutils flex bison libelf-dev libssl-dev
                  libncurses-dev bc pahole perl python3 kmod)
        python_dev=python3-dev
        KERNEL_PACKAGES=("linux-headers-$KERNEL_VER")
    else
        PACKAGES=(gcc gcc-c++ make binutils flex bison libelf-devel openssl-devel
                  ncurses-devel pahole perl python3 kmod)
        python_dev=python3-devel
        KERNEL_PACKAGES=("kernel-devel-$KERNEL_VER" "kernel-headers-$KERNEL_VER")
    fi
    COMMON_PACKAGES=("${PACKAGES[@]}" "$python_dev" git ccache dwarves wget curl)
}

update_package_index() {
    if [ "$PKG_MGR" = apt-get ]; then
        $SUDO_CMD apt-get update || {
            local rc=$?
            echo "Error: apt-get update failed." >&2
            return "$rc"
        }
    fi
}

install_packages() {
    if [ "$PKG_MGR" = apt-get ]; then
        $SUDO_CMD env DEBIAN_FRONTEND=noninteractive apt-get install -y "$@"
    else
        $SUDO_CMD "$PKG_MGR" install -y "$@"
    fi
}

# Only os-release identity fields decide the host OS; comments or metadata
# fields such as VERSION or HOME_URL must not misclassify non-Alinux hosts.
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

# Accept only a single path-safe release token for package names and
# /lib/modules/<release> lookups.
is_valid_kernel_ver() {
    local ver="$1"
    [ -n "$ver" ] || return 1
    case "$ver" in
        .|..|-*) return 1 ;;
    esac
    [[ "$ver" =~ ^[A-Za-z0-9._+-]+$ ]]
}

# Print the running kernel release, or exit with a diagnostic when uname -r
# cannot be used as a package suffix or path component.
require_kernel_release() {
    local raw ver
    raw=$(uname -r 2>/dev/null)
    ver="${raw%$'\r'}"
    case "$raw" in
        *$'\n'*) ver="" ;;
    esac
    if ! is_valid_kernel_ver "$ver"; then
        echo "Error: invalid running kernel version from uname -r: '$raw'" >&2
        exit 1
    fi
    printf '%s\n' "$ver"
}
