use super::{file_access_for_abi, install_rules, kernel_limitations, probe_abi, require_abi};
use crate::policy::Scope;
use crate::{KernelLimitation, Mode, Operation, Report};
use landlock::AccessFs;

#[test]
fn execution_hint_respects_policy_scope_and_effective_grants() {
    use std::io;
    use std::path::Path;

    let source = super::cedar_source(
        r#"@message("Use the approved tool.")
        forbid(principal, action == SecCore::Action::"file.exec", resource is SecCore::File)
        unless { resource.path == "/opt/bin" || resource.path like "/opt/bin/*" };"#
            .into(),
    )
    .unwrap();
    let mut report = Report::new(Operation::Launch, Mode::Strict);
    report.handled_access.push("execute");
    let hint = |path: &str, report: &Report| {
        let target = Path::new(path);
        let plan =
            super::projection::compile(&source, target, 1000, file_access_for_abi(3)).unwrap();
        let error = io::Error::from(io::ErrorKind::PermissionDenied);
        super::exec_message(target, &error, report, plan.exec_forbid.as_deref())
    };
    let denied = hint("/opt/bin-other/tool", &report);
    assert!(denied.contains("Cedar explicitly forbids file.exec. Use the approved tool."));
    let missing = hint("/opt/bin/tool", &report);
    assert!(missing.contains("No effective file.exec grant"));
    assert!(!missing.contains("approved tool"));
    report.projected.push(crate::ProjectedRule {
        path: "/opt/bin".into(),
        recursive: true,
        access: vec!["execute"],
    });
    assert!(hint("/opt/bin/tool", &report).contains("interpreter"));
}

#[test]
fn inline_input_preserves_comments_and_enforces_the_size_limit() {
    use std::path::Path;

    let policy = "// comment\npermit (principal, action, resource);";
    assert_eq!(super::read_policy(Path::new(policy)).unwrap(), policy);
    for path in [
        "//etc/policy",
        "./permit(x)",
        "forbidden.cedar",
        "@policies",
    ] {
        assert!(!super::inline_policy(path));
    }
    let oversized = format!("{{{}}}", " ".repeat(4 * 1024 * 1024));
    assert!(
        super::read_policy(Path::new(&oversized))
            .unwrap_err()
            .to_string()
            .contains("4 MiB")
    );
}

#[test]
fn best_effort_accepts_older_abis_and_strict_requires_truncate_support() {
    let strict = Report::new(Operation::Check, Mode::Strict);
    let best_effort = Report::new(Operation::Check, Mode::BestEffort);
    for unsupported in [1, 2] {
        assert!(require_abi(unsupported, strict.minimum_abi).is_err());
        assert!(require_abi(unsupported, best_effort.minimum_abi).is_ok());
    }
    assert!(require_abi(0, best_effort.minimum_abi).is_err());
    for supported in [3, 4, 5, 20] {
        assert!(require_abi(supported, strict.minimum_abi).is_ok());
    }
}

#[test]
fn filesystem_rights_and_limitations_follow_host_abi() {
    let abi1 = file_access_for_abi(1);
    let abi2 = file_access_for_abi(2);
    let abi3 = file_access_for_abi(3);
    let abi5 = file_access_for_abi(5);
    assert!(abi1.contains(AccessFs::ReadFile | AccessFs::WriteFile | AccessFs::RemoveFile));
    assert_eq!(abi2, abi1 | AccessFs::Refer);
    assert_eq!(abi3, abi2 | AccessFs::Truncate);
    assert_eq!(file_access_for_abi(4), abi3);
    assert_eq!(abi5, abi3 | AccessFs::IoctlDev);
    assert_eq!(file_access_for_abi(20), abi5);
    assert_eq!(
        kernel_limitations(1),
        [
            KernelLimitation::CrossDirectoryReparentingDenied,
            KernelLimitation::TruncateUnrestricted,
            KernelLimitation::DeviceIoctlUnrestricted
        ]
    );
    assert_eq!(
        kernel_limitations(2),
        [
            KernelLimitation::TruncateUnrestricted,
            KernelLimitation::DeviceIoctlUnrestricted
        ]
    );
    assert_eq!(
        kernel_limitations(3),
        [KernelLimitation::DeviceIoctlUnrestricted]
    );
    assert!(kernel_limitations(5).is_empty());
}

#[test]
fn kernel_installation_honors_selected_abi_masks() {
    use std::collections::BTreeMap;
    use std::fs::{self, OpenOptions};

    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let host_abi = probe_abi().unwrap();
    for abi in (1..=3).filter(|abi| *abi <= host_abi) {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().canonicalize().unwrap();
        let readonly = root.join("readonly");
        let writable = root.join("writable");
        fs::create_dir(&readonly).unwrap();
        fs::create_dir_all(writable.join("a")).unwrap();
        fs::create_dir_all(writable.join("b")).unwrap();
        fs::write(readonly.join("data"), "content").unwrap();
        fs::write(writable.join("a/move-me"), "content").unwrap();

        // Landlock changes the invoking thread only. Each test domain is
        // created on a new thread and is discarded when it exits.
        std::thread::spawn(move || {
            let access = file_access_for_abi(abi);
            install_rules(
                access,
                BTreeMap::from([
                    (
                        Scope::new(readonly.to_str().unwrap(), true).unwrap(),
                        AccessFs::ReadFile | AccessFs::ReadDir,
                    ),
                    (
                        Scope::new(writable.to_str().unwrap(), true).unwrap(),
                        access,
                    ),
                ]),
                &BTreeMap::new(),
                &mut Report::new(Operation::Check, Mode::Strict),
            )
            .unwrap();
            assert!(fs::read(readonly.join("data")).is_ok());
            assert!(fs::write(readonly.join("new"), "denied").is_err());
            assert!(
                OpenOptions::new()
                    .read(true)
                    .write(true)
                    .open(readonly.join("data"))
                    .is_err()
            );
            let truncated = rustix::fs::open(
                readonly.join("data"),
                rustix::fs::OFlags::RDONLY | rustix::fs::OFlags::TRUNC,
                rustix::fs::Mode::empty(),
            );
            assert_eq!(truncated.is_ok(), abi < 3);
            assert_eq!(
                fs::rename(writable.join("a/move-me"), writable.join("b/move-me")).is_ok(),
                abi >= 2
            );
        })
        .join()
        .unwrap();
    }
}
