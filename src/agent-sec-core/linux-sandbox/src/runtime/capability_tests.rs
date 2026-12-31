//! Exercise the real privilege drop on disposable threads with syscall faults.

use super::{SandboxError, drop_bounding_capability, drop_capabilities};
use seccompiler::{
    BpfProgram, SeccompAction, SeccompCmpArgLen, SeccompCmpOp, SeccompCondition, SeccompFilter,
    SeccompRule,
};
use std::collections::BTreeMap;

fn deny(syscall: i64, operation: Option<i32>, errno: i32) {
    let rules = operation
        .map(|op| {
            let condition =
                SeccompCondition::new(0, SeccompCmpArgLen::Dword, SeccompCmpOp::Eq, op as u64)
                    .unwrap();
            vec![SeccompRule::new(vec![condition]).unwrap()]
        })
        .unwrap_or_default();
    let program: BpfProgram = SeccompFilter::new(
        BTreeMap::from([(syscall, rules)]),
        SeccompAction::Allow,
        SeccompAction::Errno(errno as u32),
        std::env::consts::ARCH.try_into().unwrap(),
    )
    .unwrap()
    .try_into()
    .unwrap();
    seccompiler::apply_filter(&program).unwrap();
}

#[test]
fn usable_setpcap_empties_the_bounding_set() {
    std::thread::spawn(|| {
        // Probe on this thread because an LSM can deny an effective capability.
        if unsafe { libc::prctl(libc::PR_CAPBSET_DROP, 0, 0, 0, 0) } != 0 {
            assert_eq!(
                std::io::Error::last_os_error().raw_os_error(),
                Some(libc::EPERM)
            );
            return;
        }
        drop_capabilities().unwrap();
        let status = std::fs::read_to_string("/proc/thread-self/status").unwrap();
        assert!(status.contains("CapBnd:\t0000000000000000\n"), "{status}");
    })
    .join()
    .unwrap();
}

#[test]
fn denied_bounding_drop_still_clears_all_capabilities() {
    std::thread::spawn(|| {
        deny(libc::SYS_prctl, Some(libc::PR_CAPBSET_DROP), libc::EPERM);
        drop_capabilities().unwrap();
        let status = std::fs::read_to_string("/proc/thread-self/status").unwrap();
        for field in ["CapEff", "CapPrm", "CapInh", "CapAmb"] {
            assert!(
                status.contains(&format!("{field}:\t0000000000000000\n")),
                "{status}"
            );
        }
        assert!(status.contains("NoNewPrivs:\t1\n"));
    })
    .join()
    .unwrap();
}

#[test]
fn bounding_drop_requires_eperm_and_verified_no_new_privs() {
    for (operation, errno) in [
        (libc::PR_CAPBSET_DROP, libc::EACCES),
        // SECCOMP_RET_ERRNO with zero data simulates an unset flag.
        (libc::PR_GET_NO_NEW_PRIVS, 0),
        (libc::PR_GET_NO_NEW_PRIVS, libc::EPERM),
    ] {
        std::thread::spawn(move || {
            deny(libc::SYS_prctl, Some(libc::PR_CAPBSET_DROP), libc::EPERM);
            deny(libc::SYS_prctl, Some(operation), errno);
            assert!(drop_bounding_capability(0).is_err());
        })
        .join()
        .unwrap();
    }
}

#[test]
fn bounding_denial_never_excuses_other_capability_errors() {
    for (syscall, operation) in [
        (libc::SYS_prctl, Some(libc::PR_CAPBSET_READ)),
        (libc::SYS_prctl, Some(libc::PR_CAP_AMBIENT)),
        (libc::SYS_capset, None),
        (libc::SYS_capget, None),
    ] {
        std::thread::spawn(move || {
            deny(libc::SYS_prctl, Some(libc::PR_CAPBSET_DROP), libc::EPERM);
            deny(syscall, operation, libc::EIO);
            let Err(SandboxError::Io(error)) = drop_capabilities() else {
                panic!("expected a capability error");
            };
            assert_eq!(error.raw_os_error(), Some(libc::EIO));
        })
        .join()
        .unwrap();
    }
}
