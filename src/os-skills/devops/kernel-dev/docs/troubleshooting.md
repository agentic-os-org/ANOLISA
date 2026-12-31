# Kernel Build Troubleshooting Guide

## Common Issues and Solutions

### Issue 1: Missing Header Files (Upstream Build)

**Error:**
```
fatal error: tools/be_byteshift.h: No such file or directory
```

**Cause:** Upstream kernel source may have missing generated headers or incompatible tooling.

**Solution:**
```bash
# Clean and regenerate headers
cd /root/upstream-kernel/linux-*
make clean
make mrproper

# Regenerate configuration
make defconfig

# Retry build
make -j8 bzImage
```

**Alternative:** Use a different kernel version or the SRPM method which includes all necessary patches.

### Issue 2: SRPM Build Fails with Dependency Errors

**Error:**
```
error: Failed build dependencies:
  perl(Data::Dumper) is needed by kernel-6.6.102-5.2.alnx4.x86_64
```

**Solution:**
```bash
# Install missing Perl modules
sudo yum install -y perl-Data-Dumper

# Or install all recommended dependencies
sudo yum install -y \
  gcc gcc-c++ make binutils \
  flex bison elfutils-libelf-devel openssl-devel ncurses-devel \
  bc dwarves perl perl-devel python3 python3-devel \
  git wget curl kmod \
  rpm-build rpmdevtools yum-utils asciidoc
```

### Issue 3: Out of Memory During Compilation

**Symptoms:**
- Build suddenly stops
- OOM killer messages in dmesg
- System becomes unresponsive

**Solution:**
```bash
# Check available memory
free -h

# Reduce parallel jobs
make -j2  # Instead of -j8

# Or add swap space
sudo fallocate -l 8G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile

# Verify swap is active
swapon --show
```

### Issue 4: GCC Version Mismatch Warning

**Warning:**
```
warning: compiler 'gcc-12.3' differs from the one used to build the kernel 'gcc-11.4'
```

**Solution:** This is usually harmless. If you want to match the kernel's GCC version:

```bash
# Check which GCC version built the current kernel
cat /proc/version

# Check your current GCC version
gcc --version

# If needed, install the matching version
sudo yum install gcc-11.4.0
```

### Issue 5: Disk Space Exhausted

**Error:**
```
No space left on device
```

**Solution:**
```bash
# Check disk usage
df -h /root
du -sh /root/rpmbuild /root/upstream-kernel

# Clean up old builds
rm -rf /root/rpmbuild/BUILDROOT/*
rm -rf /root/upstream-kernel/linux-*/

# Or expand disk if using cloud instance
```

**Minimum Requirements:**
- SRPM method: 20GB free space
- Upstream method: 15GB free space

### Issue 6: Build Hangs or Freezes

**Symptoms:**
- Build progress stops
- CPU usage drops to 0%
- No new log entries

**Solution:**
```bash
# Find stuck processes
ps aux | grep -E "make|cc1"

# Kill stuck build
pkill -9 make
pkill -9 cc1

# Clean and restart
cd /root/upstream-kernel/linux-*
make clean

# Check for system issues
dmesg | tail -50
top -n 1
```

### Issue 7: Module Signature Verification Failed

**Error:**
```
keyring is not available
module verification failed: signature/verification failed
```

**Solution:**
```bash
# For development, disable Secure Boot module signature validation
# (this does not disable module loading)
sudo mokutil --disable-validation
sudo reboot

# Or disable Secure Boot in BIOS/UEFI

# For production, properly sign modules
# See docs/module-signing.md
```

### Issue 8: GRUB2 Not Updated

**Problem:** New kernel installed but not showing in boot menu.

**Solution:**
```bash
# Manually update GRUB2
sudo grub2-mkconfig -o /boot/grub2/grub.cfg

# Verify kernel files exist
ls -lh /boot/vmlinuz-*
ls -lh /boot/initramfs-*

# Check GRUB2 configuration
grep -i "6.12" /boot/grub2/grub.cfg
```

### Issue 9: BTF Generation Skipped

**Warning:**
```
Skipping BTF generation due to unavailability of vmlinux
```

**Solution:** This is informational, not an error. BTF (BPF Type Format) is optional.

To enable BTF:
```bash
# Enable BTF in kernel config
cd /root/upstream-kernel/linux-*
scripts/config --enable DEBUG_INFO_BTF
make olddefconfig

# Install pahole (already included in dependencies)
sudo yum install dwarves
```

### Issue 10: Build Time Too Long

**Problem:** Compilation takes more than 3 hours.

**Solutions:**

1. **Enable ccache (optional; not available in Alinux4 repositories — only `ccache-swig` exists, which installs `/usr/bin/ccache-swig`, not `/usr/bin/ccache`; use only if installed separately):**
```bash
make CC="ccache gcc" -j"$(nproc)" bzImage
make CC="ccache gcc" -j"$(nproc)" modules
```

2. **Use more parallel jobs:**
```bash
# Use all CPU cores
make -j$(nproc)
```

3. **Use tinyconfig for testing:**
```bash
make tinyconfig
make -j8 bzImage
```

4. **Build only what you need:**
```bash
# Build specific subsystem only
make M=drivers/net -j8
```

### Issue 11: Missing Distribution Certificate Keys (Upstream Current Config)

**Error:**
```
make[1]: *** No rule to make target 'debian/canonical-certs.pem', needed by 'certs/x509_certificate_list'.  Stop.
```

**Cause:** `/boot/config-$(uname -r)` from a distribution kernel often points `CONFIG_SYSTEM_TRUSTED_KEYS` or `CONFIG_SYSTEM_REVOCATION_KEYS` to vendor PEM files that do not exist in an upstream kernel.org source tree.

**Solution:** Clear the missing certificate paths before `make olddefconfig` (or use `./scripts/build-kernel.sh upstream <version> <jobs> current`, which clears missing paths automatically):
```bash
scripts/config --set-str SYSTEM_TRUSTED_KEYS ""
scripts/config --set-str SYSTEM_REVOCATION_KEYS ""
make olddefconfig
```

### Issue 12: `menuconfig` Fails or Garbles Terminal Output

**Error:**
```
menuconfig requires an interactive terminal (TTY on stdin and stdout); use defconfig, tinyconfig, or current for non-interactive builds
```

**Cause:** Linux Kconfig's `make menuconfig` (`mconf`/ncurses) requires a real interactive terminal on both stdin and stdout. Piping stdout through `tee` or running without a TTY breaks ncurses screen sizing and dumps raw escape codes into the build log.

**Solution:** Run `build-kernel.sh upstream <version> <jobs> menuconfig` directly in an interactive terminal (for SSH, allocate a PTY with `ssh -t`) without piping stdout. For CI or non-interactive scripts, use a non-interactive config target instead:
```bash
sudo ./scripts/build-kernel.sh upstream 6.12.9 4 defconfig
# or: tinyconfig / current
```

### Issue 13: check-env Reports a Failed uname Probe

**Error:**
```
Error: failed to detect host architecture (uname -m failed).
```
```
Error: invalid host architecture from uname -m: ...
```
```
Error: failed to detect running kernel version (uname -r failed).
```
```
Error: invalid running kernel version from uname -r: ...
```

**Cause:** `uname` is missing, exits non-zero, or returns an empty, multi-line, whitespace, or control-character value (for example a wrapper script with extra output). `check-env.sh` validates both probes before querying packages or printing `All dependencies are installed!`.

**Solution:** Make sure the real `uname` binary is available on `PATH` and returns one valid line for `uname -m` and `uname -r`:
```bash
uname -m
uname -r
```

See [references/check-env-probes.md](../references/check-env-probes.md) for the accepted formats and diagnostics.

## Performance Comparison

| Method | Time (8 cores) | Time (4 cores) | Disk Usage |
|--------|---------------|----------------|------------|
| SRPM (full) | 1-3 hours | 2-5 hours | ~25GB |
| Upstream (defconfig) | 30-60 min | 1-2 hours | ~15GB |
| Upstream (tinyconfig) | 15-30 min | 30-60 min | ~5GB |

## Getting Help

```bash
# Check build logs
tail -100 /root/kernel-build.log
tail -100 /tmp/kernel-rpmbuild.log
tail -100 /tmp/upstream-kernel-build.log

# Use the status command
./scripts/build-kernel.sh status

# Check system resources
free -h
df -h
top -n 1

# Verify dependencies
./scripts/verify-env.sh
```

When testing kernel modules with `./scripts/test-module.sh <module_name>`, Step 6 (`tail -n 10`) and Step 10 (`tail -n 5`) filter `dmesg` by bounded module token (including its underscore-normalized kernel name) before truncation so unrelated kernel log bursts do not hide module logs or match similarly named modules. Step 5 resolves `DEVICE_NAME`/`PROC_NAME` from the example Makefile or C source, so `char_device` checks `/dev/chardev` and `proc_module` checks `/proc/hello_proc`; when an example declares an entry that is missing, the script exits 1 instead of reporting "No device or proc entry". The `Invalid module name` and `Module file not found` diagnostics print the rejected name and path literally, so backslash sequences such as `\c`, `\n` or `\033[31m` in an argument or directory name are not interpreted as terminal escapes.

## Quick Recovery

If build fails and you're not sure what went wrong:

```bash
# 1. Clean everything
cd /root/upstream-kernel/linux-*
make mrproper
make clean

# 2. Reinstall dependencies
sudo yum reinstall gcc gcc-c++ make kernel-devel-$(uname -r)

# 3. Try SRPM method instead (more reliable)
./scripts/build-kernel.sh srpm 6.6.102-5.2.alnx4.x86_64

# 4. Or use a known-good kernel version
./scripts/build-kernel.sh upstream 6.6.102 8 defconfig
```
