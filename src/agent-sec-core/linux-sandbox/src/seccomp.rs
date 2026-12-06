//! In-process Linux sandbox primitives: `no_new_privs` and seccomp.
//!
//! Filesystem restrictions are enforced by bubblewrap in `linux_run_main`.
use std::collections::BTreeMap;

use crate::error::Result;
use crate::error::SandboxError;
use crate::policy::NetworkSandboxPolicy;

use seccompiler::BpfProgram;
use seccompiler::SeccompAction;
use seccompiler::SeccompCmpArgLen;
use seccompiler::SeccompCmpOp;
use seccompiler::SeccompCondition;
use seccompiler::SeccompFilter;
use seccompiler::SeccompRule;
use seccompiler::TargetArch;
use seccompiler::apply_filter;

/// Apply sandbox policies inside this thread so only the child inherits
/// them, not the entire CLI process.
///
/// This function is responsible for:
/// - enabling `PR_SET_NO_NEW_PRIVS` when restrictions apply, and
/// - installing the network seccomp filter when network access is disabled.
///
/// Filesystem restrictions are intentionally handled by bubblewrap.
pub(crate) fn apply_sandbox_policy_to_current_thread(
    network_sandbox_policy: NetworkSandboxPolicy,
    allow_network_for_proxy: bool,
    proxy_routed_network: bool,
) -> Result<()> {
    let network_seccomp_mode = network_seccomp_mode(
        network_sandbox_policy,
        allow_network_for_proxy,
        proxy_routed_network,
    );

    // `PR_SET_NO_NEW_PRIVS` is required for seccomp.
    if network_seccomp_mode.is_some() {
        set_no_new_privs()?;
    }

    if let Some(mode) = network_seccomp_mode {
        install_network_seccomp_filter_on_current_thread(mode)?;
    }

    Ok(())
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum NetworkSeccompMode {
    Restricted,
    ProxyRouted,
}

fn should_install_network_seccomp(
    network_sandbox_policy: NetworkSandboxPolicy,
    allow_network_for_proxy: bool,
) -> bool {
    // Managed-network sessions should remain fail-closed even for policies that
    // would normally grant full network access (for example, DangerFullAccess).
    !network_sandbox_policy.is_enabled() || allow_network_for_proxy
}

fn network_seccomp_mode(
    network_sandbox_policy: NetworkSandboxPolicy,
    allow_network_for_proxy: bool,
    proxy_routed_network: bool,
) -> Option<NetworkSeccompMode> {
    if !should_install_network_seccomp(network_sandbox_policy, allow_network_for_proxy) {
        None
    } else if proxy_routed_network {
        Some(NetworkSeccompMode::ProxyRouted)
    } else {
        Some(NetworkSeccompMode::Restricted)
    }
}

/// Enable `PR_SET_NO_NEW_PRIVS` so seccomp can be applied safely.
fn set_no_new_privs() -> Result<()> {
    let result = unsafe { libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) };
    if result != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(())
}

fn build_network_seccomp_rules(
    mode: NetworkSeccompMode,
) -> std::result::Result<BTreeMap<i64, Vec<SeccompRule>>, SandboxError> {
    fn deny_syscall(rules: &mut BTreeMap<i64, Vec<SeccompRule>>, nr: i64) {
        rules.insert(nr, vec![]); // empty rule vec = unconditional match
    }

    // Build rule map.
    let mut rules: BTreeMap<i64, Vec<SeccompRule>> = BTreeMap::new();

    deny_syscall(&mut rules, libc::SYS_ptrace);
    deny_syscall(&mut rules, libc::SYS_process_vm_readv);
    deny_syscall(&mut rules, libc::SYS_process_vm_writev);
    deny_syscall(&mut rules, libc::SYS_io_uring_setup);
    deny_syscall(&mut rules, libc::SYS_io_uring_enter);
    deny_syscall(&mut rules, libc::SYS_io_uring_register);

    match mode {
        NetworkSeccompMode::Restricted => {
            deny_syscall(&mut rules, libc::SYS_connect);
            deny_syscall(&mut rules, libc::SYS_accept);
            deny_syscall(&mut rules, libc::SYS_accept4);
            deny_syscall(&mut rules, libc::SYS_bind);
            deny_syscall(&mut rules, libc::SYS_listen);
            deny_syscall(&mut rules, libc::SYS_getpeername);
            deny_syscall(&mut rules, libc::SYS_getsockname);
            deny_syscall(&mut rules, libc::SYS_shutdown);
            deny_syscall(&mut rules, libc::SYS_sendto);
            // An AF_UNIX SOCK_DGRAM socket can otherwise sendmsg to host
            // pathname Unix sockets visible under `--ro-bind / /`.
            deny_syscall(&mut rules, libc::SYS_sendmsg);
            deny_syscall(&mut rules, libc::SYS_sendmmsg);
            // NOTE: allowing recvfrom allows some tools like: `cargo clippy`
            // to run with their socketpair + child processes for sub-proc
            // management.
            // deny_syscall(&mut rules, libc::SYS_recvfrom);
            deny_syscall(&mut rules, libc::SYS_recvmmsg);
            deny_syscall(&mut rules, libc::SYS_getsockopt);
            deny_syscall(&mut rules, libc::SYS_setsockopt);

            // For `socket` we allow AF_UNIX (arg0 == AF_UNIX) and deny
            // everything else.
            let unix_only_rule = SeccompRule::new(vec![SeccompCondition::new(
                0, // first argument (domain)
                SeccompCmpArgLen::Dword,
                SeccompCmpOp::Ne,
                libc::AF_UNIX as u64,
            )?])?;

            rules.insert(libc::SYS_socket, vec![unix_only_rule.clone()]);
            rules.insert(libc::SYS_socketpair, vec![unix_only_rule]);
        }
        NetworkSeccompMode::ProxyRouted => {
            // In proxy-routed mode we allow IP sockets in the isolated
            // namespace (used to reach the local TCP bridge) but deny all
            // other socket families, including AF_UNIX. This prevents
            // bypassing the routed bridge via new Unix sockets and narrows the
            // socket surface in proxy-only mode.
            let deny_non_ip_socket = SeccompRule::new(vec![
                SeccompCondition::new(
                    0,
                    SeccompCmpArgLen::Dword,
                    SeccompCmpOp::Ne,
                    libc::AF_INET as u64,
                )?,
                SeccompCondition::new(
                    0,
                    SeccompCmpArgLen::Dword,
                    SeccompCmpOp::Ne,
                    libc::AF_INET6 as u64,
                )?,
            ])?;
            let deny_unix_socketpair = SeccompRule::new(vec![SeccompCondition::new(
                0,
                SeccompCmpArgLen::Dword,
                SeccompCmpOp::Eq,
                libc::AF_UNIX as u64,
            )?])?;
            rules.insert(libc::SYS_socket, vec![deny_non_ip_socket]);
            rules.insert(libc::SYS_socketpair, vec![deny_unix_socketpair]);
        }
    }

    Ok(rules)
}

/// Installs a seccomp filter for Linux network sandboxing.
///
/// The filter is applied to the current thread so only the sandboxed child
/// inherits it.
fn install_network_seccomp_filter_on_current_thread(
    mode: NetworkSeccompMode,
) -> std::result::Result<(), SandboxError> {
    let rules = build_network_seccomp_rules(mode)?;

    let filter = SeccompFilter::new(
        rules,
        SeccompAction::Allow,                     // default – allow
        SeccompAction::Errno(libc::EPERM as u32), // when rule matches – return EPERM
        if cfg!(target_arch = "x86_64") {
            TargetArch::x86_64
        } else if cfg!(target_arch = "aarch64") {
            TargetArch::aarch64
        } else {
            unimplemented!("unsupported architecture for seccomp filter");
        },
    )?;

    let prog: BpfProgram = filter.try_into()?;

    apply_filter(&prog)?;
    #[cfg(target_arch = "x86_64")]
    block_x32_syscalls()?;

    Ok(())
}

/// Install the strict entrypoint's baseline without weakening full-network mode.
///
/// Unix socket pairs remain usable for child-process IPC, but connecting to host
/// Unix sockets, creating namespaces, or changing mounts is never permitted.
pub(crate) fn apply_strict_restrictions(network_enabled: bool) -> Result<()> {
    set_no_new_privs()?;
    let mut rules = BTreeMap::new();
    for number in [
        libc::SYS_ptrace,
        libc::SYS_process_vm_readv,
        libc::SYS_process_vm_writev,
        libc::SYS_mount,
        libc::SYS_umount2,
        libc::SYS_pivot_root,
        libc::SYS_chroot,
        libc::SYS_setns,
        libc::SYS_unshare,
        libc::SYS_open_tree,
        libc::SYS_move_mount,
        libc::SYS_mount_setattr,
        libc::SYS_fsopen,
        libc::SYS_fsconfig,
        libc::SYS_fsmount,
        libc::SYS_fspick,
        libc::SYS_bpf,
        libc::SYS_perf_event_open,
        libc::SYS_io_uring_setup,
        libc::SYS_io_uring_enter,
        libc::SYS_io_uring_register,
        libc::SYS_keyctl,
        libc::SYS_add_key,
        libc::SYS_request_key,
        libc::SYS_linkat,
    ] {
        rules.insert(number, vec![]);
    }
    #[cfg(target_arch = "x86_64")]
    rules.insert(libc::SYS_link, vec![]);

    let namespace_flags = [
        libc::CLONE_NEWUSER,
        libc::CLONE_NEWNS,
        libc::CLONE_NEWNET,
        libc::CLONE_NEWPID,
        libc::CLONE_NEWIPC,
        libc::CLONE_NEWUTS,
        libc::CLONE_NEWCGROUP,
    ];
    let clone_rules = namespace_flags
        .into_iter()
        .map(|flag| {
            SeccompRule::new(vec![SeccompCondition::new(
                0,
                SeccompCmpArgLen::Dword,
                SeccompCmpOp::MaskedEq(flag as u64),
                flag as u64,
            )?])
        })
        .collect::<std::result::Result<Vec<_>, _>>()?;
    rules.insert(libc::SYS_clone, clone_rules);
    let socket_conditions = if network_enabled {
        vec![
            SeccompCondition::new(
                0,
                SeccompCmpArgLen::Dword,
                SeccompCmpOp::Ne,
                libc::AF_INET as u64,
            )?,
            SeccompCondition::new(
                0,
                SeccompCmpArgLen::Dword,
                SeccompCmpOp::Ne,
                libc::AF_INET6 as u64,
            )?,
        ]
    } else {
        // A socketpair is sufficient for sandbox-local IPC; a socket could
        // reach a host abstract Unix endpoint when the host netns is shared.
        Vec::new()
    };
    rules.insert(
        libc::SYS_socket,
        if socket_conditions.is_empty() {
            vec![]
        } else {
            vec![SeccompRule::new(socket_conditions)?]
        },
    );
    // A datagram socketpair can sendmsg to a host pathname Unix socket.
    // Connected stream/seqpacket pairs cannot select a different peer.
    // Rust uses seqpacket pairs to report errors during Command::spawn.
    let connected_types = [
        libc::SOCK_STREAM,
        libc::SOCK_STREAM | libc::SOCK_CLOEXEC,
        libc::SOCK_STREAM | libc::SOCK_NONBLOCK,
        libc::SOCK_STREAM | libc::SOCK_CLOEXEC | libc::SOCK_NONBLOCK,
        libc::SOCK_SEQPACKET,
        libc::SOCK_SEQPACKET | libc::SOCK_CLOEXEC,
        libc::SOCK_SEQPACKET | libc::SOCK_NONBLOCK,
        libc::SOCK_SEQPACKET | libc::SOCK_CLOEXEC | libc::SOCK_NONBLOCK,
    ];
    let disallowed_type = connected_types
        .into_iter()
        .map(|kind| {
            SeccompCondition::new(1, SeccompCmpArgLen::Dword, SeccompCmpOp::Ne, kind as u64)
        })
        .collect::<std::result::Result<Vec<_>, _>>()?;
    rules.insert(
        libc::SYS_socketpair,
        vec![
            SeccompRule::new(vec![SeccompCondition::new(
                0,
                SeccompCmpArgLen::Dword,
                SeccompCmpOp::Ne,
                libc::AF_UNIX as u64,
            )?])?,
            SeccompRule::new(disallowed_type)?,
        ],
    );
    if !network_enabled {
        for number in [
            libc::SYS_connect,
            libc::SYS_bind,
            libc::SYS_listen,
            libc::SYS_accept,
            libc::SYS_accept4,
        ] {
            rules.insert(number, vec![]);
        }
    }
    rules.insert(
        libc::SYS_ioctl,
        [libc::TIOCSTI as _, 0x541c]
            .into_iter()
            .map(|request| {
                SeccompRule::new(vec![SeccompCondition::new(
                    1,
                    SeccompCmpArgLen::Dword,
                    SeccompCmpOp::Eq,
                    request,
                )?])
            })
            .collect::<std::result::Result<Vec<_>, _>>()?,
    );
    install_strict_filter(rules, libc::EPERM)?;
    // libc falls back to clone when clone3 is unavailable; its pointer-based
    // flags cannot be inspected safely by seccomp.
    install_strict_filter(BTreeMap::from([(libc::SYS_clone3, vec![])]), libc::ENOSYS)?;
    #[cfg(target_arch = "x86_64")]
    block_x32_syscalls()?;
    Ok(())
}

#[cfg(target_arch = "x86_64")]
fn block_x32_syscalls() -> Result<()> {
    // x32 shares AUDIT_ARCH_X86_64 but adds this bit to syscall numbers. The
    // native deny table must not default-allow that alternate ABI.
    let program = [
        seccompiler::sock_filter {
            code: 0x20,
            jt: 0,
            jf: 0,
            k: 0,
        }, // LD nr
        seccompiler::sock_filter {
            code: 0x45,
            jt: 0,
            jf: 1,
            k: 0x4000_0000,
        }, // JSET x32
        seccompiler::sock_filter {
            code: 0x06,
            jt: 0,
            jf: 0,
            k: libc::SECCOMP_RET_ERRNO | libc::EPERM as u32,
        },
        seccompiler::sock_filter {
            code: 0x06,
            jt: 0,
            jf: 0,
            k: libc::SECCOMP_RET_ALLOW,
        },
    ];
    apply_filter(&program)?;
    Ok(())
}

fn install_strict_filter(rules: BTreeMap<i64, Vec<SeccompRule>>, errno: i32) -> Result<()> {
    let arch = if cfg!(target_arch = "x86_64") {
        TargetArch::x86_64
    } else if cfg!(target_arch = "aarch64") {
        TargetArch::aarch64
    } else {
        return Err(SandboxError::UnsupportedOperation(
            "strict seccomp architecture".into(),
        ));
    };
    let filter = SeccompFilter::new(
        rules,
        SeccompAction::Allow,
        SeccompAction::Errno(errno as u32),
        arch,
    )?;
    let program: BpfProgram = filter.try_into()?;
    apply_filter(&program)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::NetworkSeccompMode;
    use super::network_seccomp_mode;
    use super::should_install_network_seccomp;
    use crate::policy::NetworkSandboxPolicy;
    use pretty_assertions::assert_eq;

    #[test]
    fn managed_network_enforces_seccomp_even_for_full_network_policy() {
        assert_eq!(
            should_install_network_seccomp(NetworkSandboxPolicy::Enabled, true),
            true
        );
    }

    #[test]
    fn full_network_policy_without_managed_network_skips_seccomp() {
        assert_eq!(
            should_install_network_seccomp(NetworkSandboxPolicy::Enabled, false),
            false
        );
    }

    #[test]
    fn restricted_network_policy_always_installs_seccomp() {
        assert!(should_install_network_seccomp(
            NetworkSandboxPolicy::Restricted,
            false
        ));
        assert!(should_install_network_seccomp(
            NetworkSandboxPolicy::Restricted,
            true
        ));
    }

    #[test]
    fn managed_proxy_routes_use_proxy_routed_seccomp_mode() {
        assert_eq!(
            network_seccomp_mode(NetworkSandboxPolicy::Enabled, true, true),
            Some(NetworkSeccompMode::ProxyRouted)
        );
    }

    #[test]
    fn restricted_network_without_proxy_routing_uses_restricted_mode() {
        assert_eq!(
            network_seccomp_mode(NetworkSandboxPolicy::Restricted, false, false),
            Some(NetworkSeccompMode::Restricted)
        );
    }

    #[test]
    fn full_network_without_managed_proxy_skips_network_seccomp_mode() {
        assert_eq!(
            network_seccomp_mode(NetworkSandboxPolicy::Enabled, false, false),
            None
        );
    }

    #[test]
    fn restricted_network_rules_unconditionally_deny_sendmsg() {
        let rules = super::build_network_seccomp_rules(NetworkSeccompMode::Restricted)
            .expect("restricted seccomp rules should build");
        assert_eq!(
            rules.get(&libc::SYS_sendmsg).map(Vec::len),
            Some(0),
            "SYS_sendmsg must be unconditionally denied in Restricted mode"
        );
        assert_eq!(rules.get(&libc::SYS_sendto).map(Vec::len), Some(0));
        assert_eq!(rules.get(&libc::SYS_sendmmsg).map(Vec::len), Some(0));
    }

    #[test]
    fn restricted_seccomp_blocks_unix_dgram_sendmsg_to_host_socket() {
        use std::ffi::CString;
        use std::os::unix::ffi::OsStrExt;
        use std::os::unix::net::UnixDatagram;

        let dir = tempfile::tempdir().expect("tempdir");
        let sock_path = dir.path().join("host-dgram.sock");
        let server = UnixDatagram::bind(&sock_path).expect("bind host Unix datagram socket");
        server
            .set_nonblocking(true)
            .expect("set server nonblocking");

        let sock_bytes = sock_path.as_os_str().as_bytes().to_vec();
        let worker = std::thread::spawn(move || {
            if let Err(err) = super::apply_sandbox_policy_to_current_thread(
                NetworkSandboxPolicy::Restricted,
                false,
                false,
            ) {
                if std::fs::read_to_string("/proc/version")
                    .is_ok_and(|v| v.contains("Microsoft") && !v.contains("WSL2"))
                {
                    return;
                }
                panic!("failed to install restricted network seccomp filter: {err}");
            }

            // AF_UNIX SOCK_DGRAM creation is still allowed, so sendmsg itself must be blocked.
            let fd = unsafe { libc::socket(libc::AF_UNIX, libc::SOCK_DGRAM, 0) };
            assert!(fd >= 0, "expected AF_UNIX socket creation to succeed");

            let mut addr: libc::sockaddr_un = unsafe { std::mem::zeroed() };
            addr.sun_family = libc::AF_UNIX as libc::sa_family_t;
            let c_path = CString::new(sock_bytes).expect("socket path has no NUL");
            let bytes = c_path.as_bytes_with_nul();
            assert!(bytes.len() <= addr.sun_path.len());
            for (dst, src) in addr.sun_path.iter_mut().zip(bytes.iter()) {
                *dst = *src as libc::c_char;
            }
            let addr_len = (std::mem::offset_of!(libc::sockaddr_un, sun_path) + bytes.len())
                as libc::socklen_t;

            let mut payload = *b"escape-probe";
            let mut iov = libc::iovec {
                iov_base: payload.as_mut_ptr().cast(),
                iov_len: payload.len(),
            };
            let mut hdr: libc::msghdr = unsafe { std::mem::zeroed() };
            hdr.msg_name = (&mut addr as *mut libc::sockaddr_un).cast();
            hdr.msg_namelen = addr_len;
            hdr.msg_iov = &mut iov;
            hdr.msg_iovlen = 1;

            let rc = unsafe { libc::sendmsg(fd, &hdr, 0) };
            let err = std::io::Error::last_os_error();
            unsafe { libc::close(fd) };

            assert_eq!(rc, -1, "sendmsg to host Unix socket must be denied");
            assert_eq!(err.raw_os_error(), Some(libc::EPERM));

            // Connected AF_UNIX SOCK_STREAM socketpair write/read remains usable.
            let mut sv = [-1; 2];
            let pair_rc =
                unsafe { libc::socketpair(libc::AF_UNIX, libc::SOCK_STREAM, 0, sv.as_mut_ptr()) };
            assert_eq!(
                pair_rc, 0,
                "AF_UNIX stream socketpair should remain allowed"
            );
            let ping = b"ok";
            let written = unsafe { libc::write(sv[0], ping.as_ptr().cast(), ping.len()) };
            assert_eq!(written, 2);
            let mut got = [0u8; 2];
            let read_n = unsafe { libc::read(sv[1], got.as_mut_ptr().cast(), got.len()) };
            assert_eq!(read_n, 2);
            assert_eq!(&got, ping);
            unsafe {
                libc::close(sv[0]);
                libc::close(sv[1]);
            }
        });
        worker.join().expect("seccomp worker thread panicked");

        let mut buf = [0u8; 32];
        let recv_err = server
            .recv(&mut buf)
            .expect_err("host Unix datagram socket must not receive sandboxed datagrams");
        assert_eq!(recv_err.kind(), std::io::ErrorKind::WouldBlock);
    }

    #[cfg(target_arch = "x86_64")]
    #[test]
    fn network_seccomp_blocks_x32_abi_syscalls() {
        for mode in [
            NetworkSeccompMode::Restricted,
            NetworkSeccompMode::ProxyRouted,
        ] {
            let worker = std::thread::spawn(move || {
                super::set_no_new_privs().expect("PR_SET_NO_NEW_PRIVS should succeed");
                if let Err(err) = super::install_network_seccomp_filter_on_current_thread(mode) {
                    if std::fs::read_to_string("/proc/version")
                        .is_ok_and(|v| v.contains("Microsoft") && !v.contains("WSL2"))
                    {
                        return;
                    }
                    panic!("failed to install {mode:?} seccomp filter: {err}");
                }
                let rc = unsafe { libc::syscall(libc::SYS_getpid | 0x4000_0000) };
                let err = std::io::Error::last_os_error();
                assert_eq!(rc, -1, "x32 syscall must be rejected in {mode:?} mode");
                assert_eq!(
                    err.raw_os_error(),
                    Some(libc::EPERM),
                    "x32 syscall must fail with EPERM (not ENOSYS) in {mode:?} mode"
                );
            });
            worker.join().expect("x32 worker thread panicked");
        }
    }

    #[test]
    fn network_seccomp_rules_deny_ptrace_and_process_vm_io() {
        for mode in [
            NetworkSeccompMode::Restricted,
            NetworkSeccompMode::ProxyRouted,
        ] {
            let rules = super::build_network_seccomp_rules(mode).expect("rules should build");
            assert_eq!(rules.get(&libc::SYS_ptrace), Some(&vec![]));
            assert_eq!(rules.get(&libc::SYS_process_vm_readv), Some(&vec![]));
            assert_eq!(rules.get(&libc::SYS_process_vm_writev), Some(&vec![]));
        }
    }
}
