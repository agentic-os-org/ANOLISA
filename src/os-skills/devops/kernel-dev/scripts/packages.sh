#!/bin/bash
# Shared by the dependency check, module setup and kernel build scripts.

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

gcc_meets_minimum() {
    # Ignore distribution versions including nested vendor parens, e.g.
    # arm-none-eabi-gcc (Arm GNU Toolchain 12.3.Rel1 (Build arm-12.35)) 12.3.1.
    local banner="$1"
    while [[ $banner =~ ^(.*)\([^()]*\)(.*)$ ]]; do
        banner="${BASH_REMATCH[1]}${BASH_REMATCH[2]}"
    done
    local gcc_banner='^([^[:space:]]+-)?gcc(-[0-9.]+)?[[:space:]]+([0-9]+)(\.[0-9]+)*([[:space:]]|$)'
    [[ $banner =~ $gcc_banner ]] && [ "${BASH_REMATCH[3]}" -ge 10 ]
}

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

# Check whether a single Debian package is fully installed for the native
# architecture or architecture-independent ("all").
# A hold changes the requested action, not the installed state.
# Multi-Arch packages can return one status row per architecture.
_is_single_dpkg_package_installed() {
    local pkg="$1" deb_arch="$2" status arch flag state
    status=$(dpkg-query -W -f='${Architecture} ${db:Status-Eflag} ${db:Status-Status}\n' "$pkg" 2>/dev/null) || return 1
    while read -r arch flag state; do
        if [[ ( "$arch" = "$deb_arch" || "$arch" = all ) && "$flag $state" = "ok installed" ]]; then
            return 0
        fi
    done <<< "$status"
    return 1
}

# Check whether a required Debian dependency is satisfied.
# Ubuntu 20.04/22.04 and Debian 11 provide pahole inside dwarves, while
# Debian 12+ and Ubuntu 23.04+ split the binaries into pahole with dwarves
# as a transitional package; accept either when verifying dwarves.
is_dpkg_package_installed() {
    local pkg="$1" deb_arch="$2"
    if _is_single_dpkg_package_installed "$pkg" "$deb_arch"; then
        return 0
    fi
    if [ "$pkg" = dwarves ] && _is_single_dpkg_package_installed pahole "$deb_arch"; then
        return 0
    fi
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
# Ubuntu 20.04/22.04 and Debian 11 only provide dwarves (not standalone pahole),
# while Debian 12+ and Ubuntu 23.04+ keep dwarves as a transitional package for
# pahole. The calling scripts consume the package arrays.
# shellcheck disable=SC2034
set_apt_package_lists() {
    PACKAGES=(gcc g++ make binutils flex bison libelf-dev libssl-dev
              libncurses-dev bc dwarves perl python3 kmod)
    KERNEL_PACKAGES=("linux-headers-$KERNEL_VER")
    COMMON_PACKAGES=("${PACKAGES[@]}" python3-dev git ccache wget curl)
}

# Alinux4 provides elfutils-libelf-devel and dwarves (which provides pahole),
# but not libelf-devel or ccache; keep the RPM list installable from base repos.
# shellcheck disable=SC2034
set_rpm_package_lists() {
    PACKAGES=(gcc gcc-c++ make binutils flex bison elfutils-libelf-devel openssl-devel
              ncurses-devel bc dwarves perl python3 kmod)
    KERNEL_PACKAGES=("kernel-devel-$KERNEL_VER" "kernel-headers-$KERNEL_VER")
    COMMON_PACKAGES=("${PACKAGES[@]}" python3-devel git wget curl)
}

# shellcheck disable=SC2034
set_package_lists() {
    if [ "$PKG_MGR" = apt-get ]; then
        set_apt_package_lists
    else
        set_rpm_package_lists
    fi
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

# Trim leading and trailing whitespace from an os-release value.
trim_os_release_value() {
    local value="$1"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    printf '%s' "$value"
}

# Tabs separate the IDs in ID_LIKE, so they stay legal whitespace; every
# other control character and invalid UTF-8 is rejected.
os_release_value_has_control_char() {
    local value="${1:-}"
    contains_control_char "${value//$'\t'/}"
}

# Strip optional outer quotes from an os-release value. Malformed pairs
# (unclosed quotes, unmatched stray quotes, same-type quotes left over after
# the outer pair is removed) and values carrying control characters or
# invalid UTF-8 are rejected so callers can fall back.
parse_os_release_value() {
    local value
    value="$(trim_os_release_value "${1:-}")"
    os_release_value_has_control_char "$value" && return 1
    case "$value" in
        \"*)
            value="${value#\"}"
            case "$value" in
                *\") value="${value%\"}" ;;
                *) return 1 ;;
            esac
            case "$value" in
                *\"*) return 1 ;;
            esac
            ;;
        \'*)
            value="${value#\'}"
            case "$value" in
                *\') value="${value%\'}" ;;
                *) return 1 ;;
            esac
            case "$value" in
                *\'*) return 1 ;;
            esac
            ;;
        *[\"\']*)
            return 1
            ;;
    esac
    printf '%s' "$value"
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
                if ! value="$(parse_os_release_value "${trimmed#*=}")"; then
                    value=""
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

# A marker can carry a numeric release (Alinux4, alnx4.0). Only fields
# containing multiple words or components supply a boundary expression.
is_alinux_marker() {
    local value="$1" boundary="${2:-}"
    local marker='([Aa][Ll][Ii][Nn][Uu][Xx]|[Aa][Ll][Nn][Xx])'
    local version='([0-9]+([.][0-9]+)*)?'
    local pattern="^${marker}${version}$"
    if [ -n "$boundary" ]; then
        pattern="(^|$boundary)${marker}${version}($boundary|$)"
    fi
    [[ $value =~ $pattern ]]
}

# Strip optional padding and outer quotes from an identity field value.
# Malformed quotes and control characters yield an empty value so the field
# cannot act as an identity marker.
normalize_alinux_identity_value() {
    parse_os_release_value "${1:-}" || true
}

# Strong identity fields use their own delimiters. Display names match a
# whole word bounded by any non-alphanumeric character.
is_alinux_identity_value() {
    local key="$1" value="$2"
    case "$key" in
        ID|VARIANT_ID) is_alinux_marker "$value" ;;
        ID_LIKE) is_alinux_marker "$value" '[[:space:]]' ;;
        CPE_NAME) is_alinux_marker "$value" ':' ;;
        NAME|PRETTY_NAME|VARIANT) is_alinux_marker "$value" '[^[:alnum:]_]' ;;
        *) return 1 ;;
    esac
}

# Keep the last assignment to each identity field, including empty values.
# Indexed arrays work on Bash 3.2 and keep input out of array subscripts.
# Explicit strong identity fields take precedence over display names, so a
# conflicting display name cannot skip the setup confirmation.
is_alinux_os_release() {
    local LC_ALL=C file="${1:-}" line trimmed key i value strong=0
    local -a fields=(ID ID_LIKE NAME PRETTY_NAME VARIANT VARIANT_ID CPE_NAME)
    local -a values=()
    [ -n "$file" ] && [ -f "$file" ] && [ -r "$file" ] || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        trimmed="${line#"${line%%[![:space:]]*}"}"
        case "$trimmed" in
            ""|\#*) continue ;;
        esac
        key="${trimmed%%=*}"
        [ "$key" != "$trimmed" ] || continue
        for i in "${!fields[@]}"; do
            # Single brackets keep key comparison exact even with nocasematch.
            if [ "$key" = "${fields[i]}" ]; then
                values[i]="${trimmed#*=}"
                break
            fi
        done
    done < "$file"
    for i in "${!fields[@]}"; do
        case "${fields[i]}" in
            ID|ID_LIKE|VARIANT_ID|CPE_NAME) ;;
            *) continue ;;
        esac
        value="$(normalize_alinux_identity_value "${values[i]:-}")"
        [ -n "$value" ] || continue
        strong=1
        is_alinux_identity_value "${fields[i]}" "$value" && return 0
    done
    (( strong )) && return 1
    for i in "${!fields[@]}"; do
        case "${fields[i]}" in
            NAME|PRETTY_NAME|VARIANT) ;;
            *) continue ;;
        esac
        value="$(normalize_alinux_identity_value "${values[i]:-}")"
        [ -n "$value" ] || continue
        is_alinux_identity_value "${fields[i]}" "$value" && return 0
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

# Reject C0 controls, DEL, UTF-8 C1 controls, raw 0x80-0x9F bytes, and invalid
# UTF-8 while allowing valid multibyte paths. Checked byte-wise in the C locale.
contains_control_char() {
    local value="$1"
    local LC_ALL=C
    local i=0 len=${#value} byte need=0 lo=0 hi=0 code

    if [[ "$value" == *[$'\x01'-$'\x1f'$'\x7f']* ]]; then
        return 0
    fi
    if [[ "$value" == *$'\xc2'[$'\x80'-$'\x9f']* ]]; then
        return 0
    fi
    # Raw single-byte 0x80-0x9F and invalid UTF-8 are control bytes,
    # while continuation bytes of valid multibyte characters are not.
    while [ "$i" -lt "$len" ]; do
        byte="${value:i:1}"
        if [ "$need" -gt 0 ]; then
            case "$byte" in
                [$'\x80'-$'\xbf']) ;;
                *) return 0 ;;
            esac
            if [ "$lo" -gt 0 ] || [ "$hi" -gt 0 ]; then
                code=$(printf '%d' "'$byte")
                if [ "$code" -lt "$lo" ] || [ "$code" -gt "$hi" ]; then
                    return 0
                fi
                lo=0
                hi=0
            fi
            need=$((need - 1))
        else
            case "$byte" in
                [$'\x20'-$'\x7e']) ;;
                [$'\x80'-$'\xbf']) return 0 ;;
                [$'\xc2'-$'\xdf']) need=1 ;;
                $'\xe0') need=2; lo=160; hi=191 ;;
                [$'\xe1'-$'\xec'$'\xee'-$'\xef']) need=2 ;;
                $'\xed') need=2; lo=128; hi=159 ;;
                $'\xf0') need=3; lo=144; hi=191 ;;
                [$'\xf1'-$'\xf3']) need=3 ;;
                $'\xf4') need=3; lo=128; hi=143 ;;
                *) return 0 ;;
            esac
        fi
        i=$((i + 1))
    done
    if [ "$need" -eq 0 ]; then
        return 1
    fi
    return 0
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

# Clear make variables that let a caller turn child builds into dry runs or
# redirect them to another makefile. Call inside a subshell to keep the
# caller's environment unchanged.
clear_make_env() {
    unset MAKEFLAGS GNUMAKEFLAGS MFLAGS MAKEFILES MAKEOVERRIDES MAKELEVEL MAKE
}

# Run a command with a clean make environment while preserving PATH and TMPDIR.
run_with_clean_make_env() {
    (
        clear_make_env
        "$@"
    )
}

# Wrap make/rpmbuild so verify-env.sh and build-kernel.sh use the clean
# environment for their internal builds without changing the caller's shell.
if ! declare -F make >/dev/null 2>&1 && type -P make >/dev/null 2>&1; then
    make() {
        run_with_clean_make_env command make "$@"
    }
fi

if ! declare -F rpmbuild >/dev/null 2>&1 && type -P rpmbuild >/dev/null 2>&1; then
    rpmbuild() {
        run_with_clean_make_env command rpmbuild "$@"
    }
fi

if ! declare -F sudo >/dev/null 2>&1 && type -P sudo >/dev/null 2>&1; then
    sudo() {
        run_with_clean_make_env command sudo "$@"
    }
fi

# Quoted overrides such as KERNEL_BUILD_DIR="~/kbuild" or
# OS_RELEASE_FILE="~/os-release" reach the scripts with a literal tilde.
# Expand a leading ~ or ~/ to $HOME like build-kernel.sh does for its path
# overrides, keeping the rest of the value byte-for-byte so the control
# character checks still see it.
if [[ -n "${HOME:-}" ]]; then
    if [ -n "${OS_RELEASE_FILE:-}" ]; then
        case "$OS_RELEASE_FILE" in
            "~") OS_RELEASE_FILE="$HOME" ;;
            "~/"*) OS_RELEASE_FILE="$HOME/${OS_RELEASE_FILE:2}" ;;
        esac
    fi
    if [ -n "${KERNEL_BUILD_DIR:-}" ]; then
        case "$KERNEL_BUILD_DIR" in
            "~") KERNEL_BUILD_DIR="$HOME" ;;
            "~/"*) KERNEL_BUILD_DIR="$HOME/${KERNEL_BUILD_DIR:2}" ;;
        esac
    fi
fi
