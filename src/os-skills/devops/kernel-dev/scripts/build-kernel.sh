#!/bin/bash
# build-kernel.sh - Optimized kernel build script for Alinux4
# Supports both SRPM method (Alinux4 official) and Upstream method (kernel.org)
# Usage: ./build-kernel.sh [srpm|upstream] [options]

set -eo pipefail

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'

# shellcheck source-path=SCRIPTDIR source=packages.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/packages.sh"

# Detect default parallel jobs without aborting when nproc is unavailable or invalid.
detect_parallel_jobs() {
    local detected=""
    if command -v nproc &>/dev/null; then
        if ! detected=$(LC_ALL=C nproc 2>/dev/null); then
            detected=""
        fi
        detected="${detected%$'\r'}"
    fi
    if [[ ! "$detected" =~ ^[1-9][0-9]*$ ]] && command -v getconf &>/dev/null; then
        if ! detected=$(LC_ALL=C getconf _NPROCESSORS_ONLN 2>/dev/null); then
            detected=""
        fi
        detected="${detected%$'\r'}"
    fi
    if [[ "$detected" =~ ^[1-9][0-9]*$ ]]; then
        printf '%s\n' "$detected"
    else
        printf '1\n'
    fi
}

# Default options
BUILD_METHOD="${1:-upstream}"
KERNEL_VERSION="${2:-latest}"
PARALLEL_JOBS="${3:-$(detect_parallel_jobs)}"
CONFIG_TYPE="${4:-defconfig}"
OUTPUT_DIR="${OUTPUT_DIR:-/root/rpmbuild}"
WORK_DIR="${WORK_DIR:-/root/upstream-kernel}"
LOG_FILE="${LOG_FILE:-/root/kernel-build.log}"
OS_RELEASE_FILE="${OS_RELEASE_FILE:-/etc/os-release}"
BOOT_CONFIG_DIR="${BOOT_CONFIG_DIR:-/boot}"

# Quoted overrides such as LOG_FILE="~/build.log" reach the script with a
# literal tilde; expand it instead of anchoring a "~" directory under $PWD.
if [[ -n "${HOME:-}" ]]; then
    for _path_var in OUTPUT_DIR WORK_DIR LOG_FILE OS_RELEASE_FILE BOOT_CONFIG_DIR KBUILD_OUTPUT KCONFIG_CONFIG; do
        _path_value="${!_path_var:-}"
        case "$_path_value" in
            "~") printf -v "$_path_var" '%s' "$HOME" ;;
            "~/"*) printf -v "$_path_var" '%s/%s' "$HOME" "${_path_value:2}" ;;
        esac
    done
    unset _path_var _path_value
fi

# Keep path overrides anchored to the caller when builds enter SPECS or
# the source tree. The validated log must be the one tee and status use.
[[ "$OUTPUT_DIR" = /* ]] || OUTPUT_DIR="$PWD/$OUTPUT_DIR"
[[ "$WORK_DIR" = /* ]] || WORK_DIR="$PWD/$WORK_DIR"
[[ "$LOG_FILE" = /* ]] || LOG_FILE="$PWD/$LOG_FILE"
[[ "$BOOT_CONFIG_DIR" = /* ]] || BOOT_CONFIG_DIR="$PWD/$BOOT_CONFIG_DIR"

# Color output functions
info() { printf '%b[INFO]%b %s\n' "$BLUE" "$NC" "$1"; }
success() { printf '%b[✓]%b %s\n' "$GREEN" "$NC" "$1"; }
warn() { printf '%b[⚠]%b %s\n' "$YELLOW" "$NC" "$1"; }
error() { printf '%b[✗]%b %s\n' "$RED" "$NC" "$1"; }
step() { printf '\n%b=== %s ===%b\n' "$CYAN" "$1" "$NC"; }

validate_path_overrides() {
    local name
    for name in OUTPUT_DIR WORK_DIR LOG_FILE BOOT_CONFIG_DIR; do
        if contains_control_char "${!name}"; then
            error "Path override $name must not contain control characters"
            exit 1
        fi
    done
}

# Check root privileges
check_root() {
    if [ "$EUID" -ne 0 ]; then
        warn "Root privileges recommended for full functionality"
        SUDO_CMD="sudo"
    else
        SUDO_CMD=""
    fi
}

# Detect system info
detect_system() {
    ARCH=$(uname -m)
    KERNEL_VER=$(require_kernel_release)
    # Keep the build script's case-insensitive ID lookup local to this read.
    OS_ID=$(
        shopt -s nocasematch
        read_os_release_field "$OS_RELEASE_FILE" ID
    ) || OS_ID=unknown
    
    info "Architecture: $ARCH"
    info "Current Kernel: $KERNEL_VER"
    info "OS: $OS_ID"
    
    case "$ARCH" in
        x86_64)
            KARCH="x86"
            IMAGE_TARGET="bzImage"
            IMAGE_PATH="arch/x86/boot/bzImage"
            ;;
        aarch64)
            KARCH="arm64"
            IMAGE_TARGET="Image"
            IMAGE_PATH="arch/arm64/boot/Image"
            ;;
        *)
            error "Unsupported architecture: $ARCH"
            exit 1
            ;;
    esac
    
    success "System detected: $ARCH ($OS_ID)"
}

# Validate parallel compilation job count
validate_parallel_jobs() {
    local jobs="${1-$PARALLEL_JOBS}"
    if [[ ! "$jobs" =~ ^[1-9][0-9]*$ ]]; then
        error "Invalid parallel jobs: '$jobs' (must be a positive integer)"
        exit 1
    fi
}

# Reject unsupported upstream configuration targets before touching build inputs.
validate_config_type() {
    local config_type="${1-$CONFIG_TYPE}"
    case "$config_type" in
        defconfig|tinyconfig|menuconfig|current) ;;
        *)
            error "Unknown config type: $config_type (expected defconfig|tinyconfig|menuconfig|current)" >&2
            exit 1
            ;;
    esac
}

# Interactive Kconfig UI (mconf/ncurses) requires a controlling TTY on stdin
# and stdout; fail fast before installing packages or fetching kernel sources.
require_interactive_menuconfig() {
    local config_type="${1-$CONFIG_TYPE}"
    if [ "$config_type" = "menuconfig" ] && { [ ! -t 0 ] || [ ! -t 1 ]; }; then
        error "menuconfig requires an interactive terminal (TTY on stdin and stdout); use defconfig, tinyconfig, or current for non-interactive builds" >&2
        exit 1
    fi
}

# Install build dependencies
install_deps() {
    step "Installing Build Dependencies"
    
    local PKG_MGR
    PKG_MGR=$(detect_package_manager) || exit 1
    if [ "$PKG_MGR" = apt-get ] && [ "$BUILD_METHOD" = srpm ]; then
        error "Alinux4 SRPM builds require dnf or yum. Use upstream with apt-get."
        exit 1
    fi
    set_package_lists
    if [ "$PKG_MGR" != apt-get ]; then
        COMMON_PACKAGES+=(rpm-build rpmdevtools yum-utils)
    fi

    info "Installing packages: ${COMMON_PACKAGES[*]}"
    update_package_index || exit $?
    if ! install_packages "${COMMON_PACKAGES[@]}"; then
        error "Failed to install required build dependencies via $PKG_MGR"
        exit 1
    fi

    success "Dependencies installed"
}

# Get latest stable kernel version from kernel.org
get_latest_kernel() {
    local version
    version=$(
        curl -fsSL https://kernel.org/ 2>/dev/null \
            | grep -o 'linux-[0-9.]*\.tar\.xz' \
            | sed -n '1{s/linux-//;s/\.tar\.xz//;p;}'
    ) || version=""

    if [ -z "$version" ]; then
        version="6.12.9"  # Fallback version
        warn "Could not fetch latest version, using fallback: $version" >&2
    else
        success "Latest stable kernel: $version" >&2
    fi

    echo "$version"
}

# Build using SRPM method (Alinux4 official)
validate_log_file() {
    if [ -L "$LOG_FILE" ] || { [ -e "$LOG_FILE" ] && [ ! -f "$LOG_FILE" ]; }; then
        error "Refusing unsafe log file (symlink or non-regular file): $LOG_FILE"
        exit 1
    fi
}

validate_srpm_version() {
    local kernel_ver="$1"
    local release="$kernel_ver"
    case "$release" in
        *.x86_64|*.aarch64) release="${release%.*}" ;;
    esac
    if [[ ! "$kernel_ver" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]] ||
        [[ ! "$release" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]]; then
        error "Invalid kernel version: $kernel_ver"
        exit 1
    fi
}

build_srpm() {
    step "SRPM Method - Alinux4 Official Kernel"
    validate_log_file
    validate_parallel_jobs
    
    local kernel_ver="$KERNEL_VERSION"
    if [ -z "$kernel_ver" ] || [ "$kernel_ver" = "latest" ]; then
        kernel_ver=$(require_kernel_release)
    fi
    validate_srpm_version "$kernel_ver"
    # uname -r includes the binary architecture, but a source RPM normally
    # uses just the version and release. Also accept the old cache spelling.
    local release="$kernel_ver"
    case "$release" in
        *.x86_64|*.aarch64) release="${release%.*}" ;;
    esac
    local package="kernel-$release"
    local srpm="$OUTPUT_DIR/SRPMS/$package.src.rpm"
    
    info "Building kernel: $kernel_ver"
    info "Output directory: $OUTPUT_DIR"
    info "Parallel jobs: $PARALLEL_JOBS"
    
    # Create RPM build directory structure
    mkdir -p "$OUTPUT_DIR"/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS}
    
    if [ ! -f "$srpm" ] && [ -f "$OUTPUT_DIR/SRPMS/kernel-$kernel_ver.src.rpm" ]; then
        srpm="$OUTPUT_DIR/SRPMS/kernel-$kernel_ver.src.rpm"
    fi
    if [ ! -f "$srpm" ]; then
        info "Downloading SRPM for $kernel_ver"
        if ! (cd "$OUTPUT_DIR/SRPMS" && yumdownloader --source "$package" --releasever=4) ||
            [ ! -f "$srpm" ]; then
            error "Failed to download $package.src.rpm"
            exit 1
        fi
    fi

    # A filename alone cannot establish what will replace SPECS/kernel.spec.
    local identity
    if ! identity=$(rpm -qp --queryformat '%{NAME}-%{VERSION}-%{RELEASE}:%{SOURCEPACKAGE}' "$srpm") ||
        [ "$identity" != "$package:1" ]; then
        error "Expected a source RPM for $package, got $srpm"
        exit 1
    fi
    if ! rpm -qpl "$srpm" | grep -Fx 'kernel.spec' >/dev/null; then
        error "Cannot find kernel.spec in $srpm"
        exit 1
    fi
    # A custom _specdir can otherwise leave rpmbuild reading an old spec.
    if ! rpm -ivh --define "_topdir $OUTPUT_DIR" \
        --define "_specdir $OUTPUT_DIR/SPECS" "$srpm"; then
        error "Failed to extract $srpm"
        exit 1
    fi
    
    # Prepare build
    info "Preparing build environment..."
    cd "$OUTPUT_DIR/SPECS"
    rpmbuild -bp kernel.spec --define "_topdir $OUTPUT_DIR" 2>&1 | tee -a "$LOG_FILE"
    
    # Build kernel
    info "Starting kernel compilation (this may take 1-3 hours)..."
    info "Build log: $LOG_FILE"
    
    (
        set -o pipefail
        rpmbuild -bc kernel.spec \
            --define "_topdir $OUTPUT_DIR" \
            --define "_smp_build_ncpus $PARALLEL_JOBS" \
            --define "_smp_mflags -j$PARALLEL_JOBS" \
            --define "with_debug 0" \
            --define "with_doc 0" \
            --define "with_headers 1" \
            --define "with_perf 1" \
            2>&1 | tee -a "$LOG_FILE"
    ) &
    
    local build_pid=$!
    info "Build started in background (PID: $build_pid)"
    info "Monitor progress: tail -f $LOG_FILE"
    
    # Wait for completion
    wait $build_pid
    
    success "SRPM build completed"
    info "RPMs location: $OUTPUT_DIR/RPMS/$ARCH/"
}

validate_upstream_version() {
    local kernel_ver="$1"
    if [[ ! "$kernel_ver" =~ ^[0-9]+\.[0-9]+(\.[0-9]+|-rc[1-9][0-9]*)?$ ]]; then
        error "Invalid kernel version: $kernel_ver"
        exit 1
    fi
}

# Mainline release candidates are published as .tar.gz snapshots on
# git.kernel.org; final and stable releases are .tar.xz archives on cdn.kernel.org.
upstream_archive_name() {
    local kernel_ver="$1"
    case "$kernel_ver" in
        *-rc[1-9]*)
            printf 'linux-%s.tar.gz\n' "$kernel_ver"
            ;;
        *)
            printf 'linux-%s.tar.xz\n' "$kernel_ver"
            ;;
    esac
}

upstream_source_url() {
    local kernel_ver="$1"
    local archive
    archive=$(upstream_archive_name "$kernel_ver")
    case "$kernel_ver" in
        *-rc[1-9]*)
            printf 'https://git.kernel.org/torvalds/t/%s\n' "$archive"
            ;;
        *)
            local major_ver="${kernel_ver%%.*}"
            printf 'https://cdn.kernel.org/pub/linux/kernel/v%s.x/%s\n' "$major_ver" "$archive"
            ;;
    esac
}

usable_upstream_source() {
    [ -d "$1" ] && [ -r "$1" ] && [ -x "$1" ] &&
        [ -f "$1/Makefile" ] && [ -r "$1/Makefile" ]
}

# Only publish completed downloads and extractions. A killed job may leave
# its private staging directory behind, but a retry never reads from it.
prepare_upstream_source() (
    local kernel_ver="$1" download_url="$2"
    local name="linux-$kernel_ver"
    local archive
    archive=$(upstream_archive_name "$kernel_ver")
    cd "$WORK_DIR" || exit 1
    local tarball="$PWD/$archive" src_dir="$PWD/$name"
    local stage backup=""

    if [ -s "$tarball" ] && usable_upstream_source "$src_dir"; then
        success "Source directory exists: $src_dir"
        return 0
    fi

    stage=$(mktemp -d "$PWD/.$name.XXXXXXXX") || exit 1
    cleanup_source_stage() {
        if [ -n "$backup" ] && [ -d "$backup" ]; then
            # Never erase the only remaining copy or replace a concurrent build.
            if [ -e "$src_dir" ] || ! mv -T -- "$backup" "$src_dir"; then
                printf 'Could not restore kernel source. Previous tree kept at %s\n' "$backup" >&2
                return 1
            fi
        fi
        rm -rf -- "$stage"
    }
    trap cleanup_source_stage EXIT
    cd "$stage" || exit 1

    if [ ! -s "$tarball" ]; then
        info "Downloading kernel source..."
        if ! wget -q "$download_url" || [ ! -s "$archive" ]; then
            error "Failed to download kernel $kernel_ver"
            exit 1
        fi
        mv -T -- "$archive" "$tarball" || exit 1
        success "Downloaded: $tarball ($(ls -lh "$tarball" | awk '{print $5}'))"
    else
        success "Source tarball exists: $tarball"
    fi

    if ! usable_upstream_source "$src_dir"; then
        # Keep any local .config in place until the replacement is usable.
        # A bare 'cd unpack' can select another project's tree via CDPATH.
        mkdir unpack && cd ./unpack || exit 1
        info "Extracting source..."
        if ! tar -xf "$tarball" || ! usable_upstream_source "$name"; then
            error "Failed to extract kernel archive: $tarball"
            exit 1
        fi
        if usable_upstream_source "$src_dir"; then
            success "Source directory exists: $src_dir"
            return 0
        fi
        if [ -d "$src_dir" ]; then
            warn "Replacing incomplete source directory: $src_dir"
            backup="$stage/previous"
            mv -T -- "$src_dir" "$backup" || exit 1
        fi
        mv -T -- "$name" "$src_dir" || exit 1
        backup=""
        success "Extracted to: $src_dir"
    fi
)

# Distro configs from /boot/config-* often reference vendor PEM files (such as
# debian/canonical-certs.pem or certs/rhel.pem) absent from upstream tarballs.
# Clear only non-empty paths that do not exist so Kbuild does not fail at certs/.
clear_missing_cert_keys() {
    local config_file="${1:-.config}"
    local key raw value tmp_cfg
    for key in CONFIG_SYSTEM_TRUSTED_KEYS CONFIG_SYSTEM_REVOCATION_KEYS; do
        raw=$(awk -v k="$key" 'index($0, k "=") == 1 { v = substr($0, length(k) + 2) } END { print v }' "$config_file")
        raw="${raw%$'\r'}"
        if [[ "$raw" == \"*\" ]]; then
            value="${raw#\"}"
            value="${value%\"}"
        else
            value="$raw"
        fi
        [ -n "$value" ] || continue
        if [ ! -f "$value" ]; then
            warn "Clearing missing certificate path for $key: $value"
            if [ -f scripts/config ]; then
                bash scripts/config --file "$config_file" --set-str "$key" ""
            else
                tmp_cfg=$(mktemp "${config_file}.tmp.XXXXXX")
                if ! awk -v k="$key" 'index($0, k "=") == 1 { print k "=\"\""; next } { print }' "$config_file" > "$tmp_cfg"; then
                    rm -f -- "$tmp_cfg"
                    return 1
                fi
                mv -f -- "$tmp_cfg" "$config_file"
            fi
        fi
    done
}

# Called from the source tree. Kbuild enters its output directory before
# reading a relative KCONFIG_CONFIG or writing the image.
upstream_output_path() {
    local path="$1" output="${KBUILD_OUTPUT:-$PWD}"
    [[ "$output" = /* ]] || output="$PWD/$output"
    [[ "$path" = /* ]] || path="${output%/}/$path"
    printf '%s\n' "$path"
}

# A missing config is not evidence that the module targets can be skipped.
upstream_modules_disabled() {
    local config
    config=$(upstream_output_path "${KCONFIG_CONFIG:-.config}")
    [[ -f "$config" ]] && grep -Fxq -- '# CONFIG_MODULES is not set' "$config"
}

# Build using Upstream method (kernel.org)
build_upstream() {
    step "Upstream Method - Latest from kernel.org"
    validate_config_type
    require_interactive_menuconfig
    validate_log_file
    validate_parallel_jobs
    
    local kernel_ver
    if [ -z "$KERNEL_VERSION" ] || [ "$KERNEL_VERSION" = "latest" ]; then
        kernel_ver=$(get_latest_kernel)
    else
        kernel_ver="$KERNEL_VERSION"
    fi
    validate_upstream_version "$kernel_ver"
    local download_url
    download_url=$(upstream_source_url "$kernel_ver")
    
    local src_dir="$WORK_DIR/linux-$kernel_ver"
    
    info "Building kernel: $kernel_ver"
    info "Work directory: $WORK_DIR"
    info "Parallel jobs: $PARALLEL_JOBS"
    
    # Create work directory
    mkdir -p "$WORK_DIR"
    prepare_upstream_source "$kernel_ver" "$download_url" || return 1
    
    cd "$src_dir"
    
    # Kbuild sets CC = $(CROSS_COMPILE)gcc in its top-level Makefile, which
    # overrides environment variables. Pass CC on the make command line so
    # ccache wraps kernel configuration, image compilation, and modules.
    local -a make_cc_args=()
    if command -v ccache &>/dev/null; then
        make_cc_args=("CC=ccache ${CROSS_COMPILE:-}gcc")
        success "Ccache enabled for faster compilation (${make_cc_args[0]})"
    fi
    
    # Configure kernel
    info "Configuring kernel ($CONFIG_TYPE)..."
    case "$CONFIG_TYPE" in
        defconfig)
            make ${make_cc_args[@]+"${make_cc_args[@]}"} defconfig 2>&1 | tee -a "$LOG_FILE"
            ;;
        tinyconfig)
            make ${make_cc_args[@]+"${make_cc_args[@]}"} tinyconfig 2>&1 | tee -a "$LOG_FILE"
            ;;
        menuconfig)
            # Keep stdin/stdout attached directly to the TTY so ncurses (mconf)
            # renders interactively without piping control codes into LOG_FILE.
            make ${make_cc_args[@]+"${make_cc_args[@]}"} menuconfig
            ;;
        current)
            local current_config="$BOOT_CONFIG_DIR/config-$KERNEL_VER"
            if [ -f "$current_config" ]; then
                local config
                config=$(upstream_output_path "${KCONFIG_CONFIG:-.config}")
                if [[ -L "$config" || ( -e "$config" && ! -f "$config" ) ]]; then
                    error "Expected a regular kernel config file: $config" >&2
                    return 1
                fi
                mkdir -p -- "$(dirname -- "$config")"
                cp -- "$current_config" "$config"
                clear_missing_cert_keys "$config"
                make ${make_cc_args[@]+"${make_cc_args[@]}"} olddefconfig 2>&1 | tee -a "$LOG_FILE"
            else
                warn "Current config not found, falling back to defconfig"
                make ${make_cc_args[@]+"${make_cc_args[@]}"} defconfig 2>&1 | tee -a "$LOG_FILE"
            fi
            ;;
        *)
            error "Unknown config type: $CONFIG_TYPE (expected defconfig|tinyconfig|menuconfig|current)" >&2
            return 1
            ;;
    esac
    
    success "Kernel configured"
    
    # Build kernel
    info "Starting kernel compilation (estimated: 30-60 minutes)..."
    info "Build log: $LOG_FILE"
    
    (
        set -o pipefail
        make ${make_cc_args[@]+"${make_cc_args[@]}"} -j"$PARALLEL_JOBS" "$IMAGE_TARGET" 2>&1 | tee -a "$LOG_FILE"
    ) &
    local build_pid=$!
    info "Build started in background (PID: $build_pid)"
    info "Monitor progress: tail -f $LOG_FILE"
    
    # Wait for completion
    wait $build_pid
    
    if upstream_modules_disabled; then
        info "Skipping module build (CONFIG_MODULES is disabled)"
    else
        info "Building kernel modules..."
        make ${make_cc_args[@]+"${make_cc_args[@]}"} -j"$PARALLEL_JOBS" modules 2>&1 | tee -a "$LOG_FILE"
        info "See modules.order in the build directory for the module list"
    fi
    
    success "Upstream build completed"
    info "Kernel image: $(upstream_output_path "$IMAGE_PATH")"
}

# Regenerate GRUB configuration with the installed bootloader tool.
update_grub_config() {
    info "Updating GRUB configuration..."
    if command -v grub2-mkconfig &>/dev/null; then
        $SUDO_CMD grub2-mkconfig -o /boot/grub2/grub.cfg 2>&1 | tee -a "$LOG_FILE"
    elif command -v update-grub &>/dev/null; then
        $SUDO_CMD update-grub 2>&1 | tee -a "$LOG_FILE"
    elif command -v grub-mkconfig &>/dev/null; then
        $SUDO_CMD grub-mkconfig -o /boot/grub/grub.cfg 2>&1 | tee -a "$LOG_FILE"
    else
        error "No supported GRUB update command found (grub2-mkconfig, update-grub, or grub-mkconfig)." >&2
        return 1
    fi
}

# Install compiled kernel
install_kernel() {
    step "Installing Kernel"
    
    local method="${1:-}"
    validate_log_file
    
    if [ "$method" = "srpm" ]; then
        local rpm_dir="$OUTPUT_DIR/RPMS/$ARCH"
        local had_nullglob=0
        shopt -q nullglob && had_nullglob=1
        shopt -s nullglob
        local -a rpms=()
        local package
        for package in "$rpm_dir/"kernel-*.rpm; do
            if [ -f "$package" ]; then
                rpms+=("$package")
            fi
        done
        [ "$had_nullglob" -eq 1 ] || shopt -u nullglob
        if [ "${#rpms[@]}" -eq 0 ]; then
            error "No kernel RPM packages found in $rpm_dir/"
            exit 1
        fi
        info "Installing RPM packages..."
        $SUDO_CMD rpm -ivh "${rpms[@]}" 2>&1 | tee -a "$LOG_FILE"
        
        update_grub_config || exit $?
        
        success "SRPM kernel installed"
        
    elif [ "$method" = "upstream" ]; then
        local requested_ver="${2:-latest}"
        local kernel_ver
        if [ -z "$requested_ver" ] || [ "$requested_ver" = "latest" ]; then
            kernel_ver=$(get_latest_kernel)
        else
            kernel_ver="$requested_ver"
        fi
        validate_upstream_version "$kernel_ver"
        local src_dir="$WORK_DIR/linux-$kernel_ver"
        if [ ! -d "$src_dir" ]; then
            error "Kernel source directory not found: $src_dir"
            exit 1
        fi
        
        cd "$src_dir"
        
        # Forward out-of-tree Kbuild variables on the make command line so
        # sudo's default env_reset does not drop them during install.
        local -a make_kbuild_args=()
        if [ -n "${KBUILD_OUTPUT:-}" ]; then
            make_kbuild_args+=("O=$KBUILD_OUTPUT")
        fi
        if [ -n "${KCONFIG_CONFIG:-}" ]; then
            make_kbuild_args+=("KCONFIG_CONFIG=$KCONFIG_CONFIG")
        fi

        # Older Kbuild trees (e.g. Linux 6.1) have a joint error rule.
        # Newer trees still install modules.builtin* without loadable modules.
        if upstream_modules_disabled &&
           grep -Eq '^modules[[:space:]]+modules_install:[[:space:]]*$' Makefile; then
            info "Skipping unsupported modules_install (CONFIG_MODULES is disabled)"
        else
            info "Installing kernel modules..."
            $SUDO_CMD make ${make_kbuild_args[@]+"${make_kbuild_args[@]}"} modules_install 2>&1 | tee -a "$LOG_FILE"
        fi
        
        info "Installing kernel..."
        $SUDO_CMD make ${make_kbuild_args[@]+"${make_kbuild_args[@]}"} install 2>&1 | tee -a "$LOG_FILE"
        
        update_grub_config || exit $?
        
        success "Upstream kernel installed"
    else
        error "Unknown install method: $method"
        usage
        exit 1
    fi
    
    info "Reboot to use new kernel: sudo reboot"
}

# Show build status
show_status() {
    step "Build Status"
    
    info "SRPM Build Log:"
    if [ -f "$LOG_FILE" ]; then
        tail -10 "$LOG_FILE"
    else
        warn "SRPM build log not found"
    fi
    
    echo ""
    info "Upstream Build Log:"
    if [ -f "$LOG_FILE" ]; then
        tail -10 "$LOG_FILE"
    else
        warn "Upstream build log not found"
    fi
    
    echo ""
    info "Running Build Processes:"
    ps aux | grep -E "make.*kernel|rpmbuild" | grep -v grep | awk 'NR <= 5' || warn "No active builds found"
}

# Print usage
usage() {
    cat << EOF
Usage: $0 [method] [version] [jobs] [config]

Methods:
  srpm      - Build from Alinux4 SRPM (official kernel)
  upstream  - Build from kernel.org source (latest stable)
  install   - Install built kernel (srpm or upstream) and update GRUB
  status    - Show current build status

Options:
  method   : srpm | upstream | install | status (default: upstream)
  version  : Kernel version (default: latest)
  jobs     : Parallel compilation jobs, positive integer (default: CPU cores)
  config   : Config type: defconfig|tinyconfig|menuconfig|current (default: defconfig; menuconfig requires a TTY)

Examples:
  $0 upstream latest 8 defconfig          # Build latest upstream kernel (6.12.x+)
  $0 srpm                                 # Build current Alinux4 kernel (auto-detect)
  $0 srpm 6.6.102-5.2.alnx4.x86_64        # Build specific Alinux4 kernel version
  $0 upstream 6.12.9 4 current            # Build 6.12.9 with current config
  $0 upstream 6.13-rc1 4 defconfig        # Build mainline release candidate
  $0 status                               # Show build progress

Output:
  Relative OUTPUT_DIR, WORK_DIR, LOG_FILE and BOOT_CONFIG_DIR paths start at the invocation directory;
  a leading ~/ in those overrides or KBUILD_OUTPUT/KCONFIG_CONFIG expands to $HOME.
  SRPM builds:    $OUTPUT_DIR/RPMS/x86_64/
  Upstream builds: $WORK_DIR/linux-*/arch/*/boot/ by default.
  KBUILD_OUTPUT selects the build directory relative to the kernel source or by absolute path.
  The current preset copies the boot config, when available, over KCONFIG_CONFIG (default .config).
  Relative KCONFIG_CONFIG paths start in the build directory.
  Build logs:     $LOG_FILE

EOF
}

# Main execution
main() {
    case "$BUILD_METHOD" in
        help|--help|-h)
            usage
            exit 0
            ;;
    esac

    validate_path_overrides

    if [ "$BUILD_METHOD" = upstream ]; then
        validate_config_type
        require_interactive_menuconfig
    fi

    echo "========================================"
    echo "  Alinux4 Kernel Build Automation"
    echo "========================================"
    echo ""
    
    check_root
    detect_system
    
    case "$BUILD_METHOD" in
        srpm)
            validate_parallel_jobs
            if [ -n "$KERNEL_VERSION" ] && [ "$KERNEL_VERSION" != "latest" ]; then
                validate_srpm_version "$KERNEL_VERSION"
            fi
            install_deps
            build_srpm
            ;;
        upstream)
            validate_parallel_jobs
            if [ -n "$KERNEL_VERSION" ] && [ "$KERNEL_VERSION" != "latest" ]; then
                validate_upstream_version "$KERNEL_VERSION"
            fi
            install_deps
            build_upstream
            ;;
        install)
            install_kernel "${2:-upstream}" "${3:-latest}"
            ;;
        status)
            show_status
            ;;
        *)
            error "Unknown method: $BUILD_METHOD"
            usage
            exit 1
            ;;
    esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
