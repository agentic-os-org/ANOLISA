#!/bin/sh
set -eu

# Use the public Aliyun mirror over HTTPS. Keep its metadata for builddep and
# local RPM installation. CI can use dnf --cacheonly makecache to check it.
sed -i -e 's/mirrors\.cloud\.aliyuncs\.com/mirrors.aliyun.com/g' \
    -e 's#http://mirrors\.aliyun\.com/#https://mirrors.aliyun.com/#g' /etc/yum.repos.d/*.repo
sed -i '/^[[:space:]]*metadata_expire[[:space:]]*=/d; /^\[main\]$/a metadata_expire=never' \
    /etc/dnf/dnf.conf
rust_version="${RUST_TOOLCHAIN:-1.93.1}"
dnf --refresh install -y \
    bubblewrap curl findutils git gnupg2 gzip jq make sudo tar xz \
    clang gcc gcc-c++ glibc-static libseccomp-devel llvm openssl-devel pkgconf-pkg-config \
    dnf-plugins-core rpm-build rpmdevtools systemd-rpm-macros \
    loongshield nodejs nodejs-npm python3 python3-pip systemd \
    "cargo-${rust_version}" "rust-${rust_version}"
dnf clean packages
dnf --cacheonly makecache

# Match the source-build job's sudo setup in its disposable root container.
printf '%s\n' '#%PAM-1.0' \
    'auth       sufficient   pam_rootok.so' \
    'account    sufficient   pam_permit.so' \
    'session    sufficient   pam_permit.so' > /etc/pam.d/sudo

# Use PyPI for the pinned versions because the distro's mirror can lag.
python3 -m pip install --no-cache-dir --index-url https://pypi.org/simple/ \
    uv==0.13.10 packaging==26.4

test "$(rpm -q --qf '%{VERSION}' cargo)" = "$rust_version"
cargo --version
test "$(rpm -q --qf '%{VERSION}' rust)" = "$rust_version"
rustc --version
python3.11 -c 'import packaging'
uv --version
rpm -q loongshield systemd bubblewrap nodejs nodejs-npm
node --version
npm --version
rpmbuild --version
sudo -u nobody true
