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

# Detect the package manager used for read-only package status queries.
# Prefer dpkg-query when apt-get is present or rpm is absent so Debian/Ubuntu
# hosts with rpm installed still query the dpkg database.
detect_package_query_manager() {
    if command -v dpkg-query &>/dev/null &&
        { command -v apt-get &>/dev/null || ! command -v rpm &>/dev/null; }; then
        echo apt-get
    elif command -v rpm &>/dev/null; then
        if command -v dnf &>/dev/null; then
            echo dnf
        else
            echo yum
        fi
    else
        return 1
    fi
}

# Print the native Debian package architecture from dpkg.
detect_debian_architecture() {
    local arch
    if ! arch=$(dpkg --print-architecture 2>/dev/null) || [ -z "$arch" ]; then
        return 1
    fi
    printf '%s\n' "$arch"
}

# Check whether a Debian package is fully installed for the native architecture
# or architecture-independent ("all").
# A hold changes the requested action, not the installed state.
# Multi-Arch packages can return one status row per architecture.
is_dpkg_package_installed() {
    local pkg="$1" deb_arch="$2" status arch flag state
    status=$(dpkg-query -W -f='${Architecture} ${db:Status-Eflag} ${db:Status-Status}\n' "$pkg" 2>/dev/null) || return 1
    while read -r arch flag state; do
        if [[ ( "$arch" = "$deb_arch" || "$arch" = all ) && "$flag $state" = "ok installed" ]]; then
            return 0
        fi
    done <<< "$status"
    return 1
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

# Print the package manager command to reinstall one or more packages.
reinstall_package_command() {
    if [ "$PKG_MGR" = apt-get ]; then
        printf 'apt-get install --reinstall -y %s\n' "$*"
    else
        printf '%s reinstall -y %s\n' "$PKG_MGR" "$*"
    fi
}

# Parse an exact uppercase key from an os-release file using last-assignment
# precedence, stripping optional outer single/double quotes and rejecting empty
# or whitespace-only values.
read_os_release_field() {
    local file="${1:-}" key="${2:-}" line trimmed value="" found=0
    [ -n "$file" ] && [ -n "$key" ] && [ -f "$file" ] && [ -r "$file" ] || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        trimmed="${line#"${line%%[![:space:]]*}"}"
        case "$trimmed" in
            ""|\#*) continue ;;
            "${key}="*)
                # Prefix removal is case-sensitive even with nocasematch.
                value="${trimmed#*=}"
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
    [ "$found" -eq 1 ] || return 1
    case "${value//[[:space:]]/}" in
        "") return 1 ;;
    esac
    printf '%s\n' "$value"
}

# Only os-release identity fields decide the host OS; comments or metadata
# fields such as VERSION or HOME_URL must not misclassify non-Alinux hosts,
# and later assignments to the same identity key override earlier ones.
is_alinux_os_release() {
    local file="${1:-}" line trimmed key value
    local id="" id_like="" name="" pretty_name="" variant="" variant_id="" cpe_name=""
    [ -n "$file" ] && [ -f "$file" ] && [ -r "$file" ] || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        trimmed="${line#"${line%%[![:space:]]*}"}"
        case "$trimmed" in
            ""|\#*) continue ;;
        esac
        key="${trimmed%%=*}"
        [ "$key" != "$trimmed" ] || continue
        value="${trimmed#*=}"
        case "$key" in
            ID) id="$value" ;;
            ID_LIKE) id_like="$value" ;;
            NAME) name="$value" ;;
            PRETTY_NAME) pretty_name="$value" ;;
            VARIANT) variant="$value" ;;
            VARIANT_ID) variant_id="$value" ;;
            CPE_NAME) cpe_name="$value" ;;
        esac
    done < "$file"
    for value in "$id" "$id_like" "$name" "$pretty_name" "$variant" "$variant_id" "$cpe_name"; do
        case "$value" in
            *[Aa][Ll][Ii][Nn][Uu][Xx]*|*[Aa][Ll][Nn][Xx]*) return 0 ;;
        esac
    done
    return 1
}

# Resolve the display name for an Alinux host from os-release:
# PRETTY_NAME -> NAME -> Alinux4.
read_alinux_os_name() {
    local file="${1:-}"
    read_os_release_field "$file" "PRETTY_NAME" \
        || read_os_release_field "$file" "NAME" \
        || printf '%s\n' "Alinux4"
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
