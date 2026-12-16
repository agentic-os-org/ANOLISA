//! Exercise the policy-free Landlock probe and its failure reports.

use std::collections::BTreeMap;
use std::os::unix::process::CommandExt as _;
use std::process::{Command, Output};

use seccompiler::{
    BpfProgram, SeccompAction, SeccompCmpArgLen, SeccompCmpOp, SeccompCondition, SeccompFilter,
    SeccompRule,
};
use serde_json::Value;

use super::CLI;

#[test]
fn probe_rejects_launch_arguments() {
    for args in [
        &["--policy", "policy.cedar"][..],
        &["--", "/bin/true"],
        &["--check"],
        &["--best-effort"],
        &["--status-fd", "9"],
    ] {
        let output = Command::new(CLI)
            .args(["landlock", "--probe"])
            .args(args)
            .output()
            .unwrap();
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert_eq!(output.status.code(), Some(2), "{args:?}: {stderr}");
        assert!(stderr.contains("cannot be used with"), "{stderr}");
        assert!(output.stdout.is_empty());
    }
}

#[test]
fn probe_installs_abi_rights_and_verifies_filesystem_operations() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let directory = tempfile::tempdir().unwrap();
    let output = Command::new(CLI)
        .args(["landlock", "--probe"])
        .env("TMPDIR", directory.path())
        .output()
        .unwrap();
    let report = report(&output);
    assert!(output.status.success(), "{report}");
    let abi = report["kernel_abi"].as_u64().unwrap();
    assert!(abi >= 1);
    assert_eq!(report["installation"], "installed");
    let handled = report["handled_access"].as_array().unwrap();
    for right in [
        "execute",
        "read_file",
        "read_dir",
        "write_file",
        "remove_dir",
        "remove_file",
        "make_char",
        "make_dir",
        "make_reg",
        "make_sock",
        "make_fifo",
        "make_block",
        "make_sym",
    ] {
        assert!(handled.contains(&Value::from(right)), "{report}");
    }
    for (right, minimum_abi) in [("refer", 2), ("truncate", 3), ("ioctl_dev", 5)] {
        assert_eq!(
            handled.contains(&Value::from(right)),
            abi >= minimum_abi,
            "{report}"
        );
    }
    assert_eq!(
        handled.len(),
        13 + usize::from(abi >= 2) + usize::from(abi >= 3) + usize::from(abi >= 5)
    );
    let mut expected = vec!["read_file", "write_file", "make_reg"];
    if abi >= 3 {
        expected.push("truncate");
    }
    expected.push("remove_file");
    assert_eq!(report["verified_access"], serde_json::json!(expected));
    let skipped = if abi >= 3 { vec![] } else { vec!["truncate"] };
    assert_eq!(report["skipped_access"], serde_json::json!(skipped));
    assert_eq!(report["allowed_read"], true);
    assert_eq!(report["blocked_read_errno"], libc::EACCES);
    assert!(report["error"].is_null());
    assert!(directory.path().read_dir().unwrap().next().is_none());
}

#[test]
fn probe_preserves_the_errno_when_preparing_files_fails() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let file = tempfile::NamedTempFile::new().unwrap();
    let output = Command::new(CLI)
        .args(["landlock", "--probe"])
        .env("TMPDIR", file.path())
        .output()
        .unwrap();
    let report = report(&output);
    assert_eq!(output.status.code(), Some(1), "{report}");
    assert_eq!(report["installation"], "not_attempted");
    assert_eq!(report["handled_access"], serde_json::json!([]));
    assert_eq!(report["verified_access"], serde_json::json!([]));
    assert_eq!(report["error"]["stage"], "prepare_files");
    assert_eq!(report["error"]["errno"], libc::ENOTDIR);
}

#[test]
fn probe_reports_kernel_errno_and_failure_stage() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    for (syscall, errno, stage, installation) in [
        (
            libc::SYS_landlock_create_ruleset,
            libc::EOPNOTSUPP,
            "abi_probe",
            "not_attempted",
        ),
        (
            libc::SYS_landlock_create_ruleset,
            libc::EPERM,
            "abi_probe",
            "not_attempted",
        ),
        (
            libc::SYS_landlock_restrict_self,
            libc::EPERM,
            "installation",
            "failed",
        ),
    ] {
        let directory = tempfile::tempdir().unwrap();
        let output = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "probe::reject_syscall_fixture",
                "--ignored",
                "--nocapture",
            ])
            .env("ASC_TEST_LANDLOCK_PROBE_SYSCALL", syscall.to_string())
            .env("ASC_TEST_LANDLOCK_PROBE_ERRNO", errno.to_string())
            .env("TMPDIR", directory.path())
            .output()
            .unwrap();
        let report = report(&output);
        assert_eq!(output.status.code(), Some(1), "{report}");
        assert_eq!(report["installation"], installation);
        assert_eq!(report["handled_access"], serde_json::json!([]));
        assert_eq!(report["verified_access"], serde_json::json!([]));
        assert_eq!(report["error"]["stage"], stage);
        assert_eq!(report["error"]["errno"], errno);
        assert_eq!(report["kernel_abi"].is_null(), stage == "abi_probe");
        assert_eq!(report["allowed_read"], false);
        assert!(report["blocked_read_errno"].is_null());
        assert!(directory.path().read_dir().unwrap().next().is_none());
    }
}

#[test]
fn probe_preserves_installation_and_cleanup_failures() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let directory = tempfile::tempdir().unwrap();
    let output = Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            "probe::reject_syscall_fixture",
            "--ignored",
            "--nocapture",
        ])
        .env(
            "ASC_TEST_LANDLOCK_PROBE_SYSCALL",
            libc::SYS_landlock_restrict_self.to_string(),
        )
        .env("ASC_TEST_LANDLOCK_PROBE_ERRNO", libc::EPERM.to_string())
        .env("ASC_TEST_LANDLOCK_PROBE_BLOCK_CLEANUP", "1")
        .env("TMPDIR", directory.path())
        .output()
        .unwrap();
    let report = report(&output);
    assert_eq!(output.status.code(), Some(1), "{report}");
    assert_eq!(report["error"]["stage"], "installation");
    assert_eq!(report["error"]["errno"], libc::EPERM);
    assert_eq!(report["cleanup_error"]["stage"], "cleanup");
    assert_eq!(report["cleanup_error"]["errno"], libc::EPERM);
    let path = std::path::Path::new(report["cleanup_error"]["fixture_path"].as_str().unwrap());
    assert_eq!(path.parent(), Some(directory.path()));
    assert!(path.is_dir());
}

#[test]
#[ignore = "subprocess fixture for Landlock probe syscall failures"]
fn reject_syscall_fixture() {
    let syscall = std::env::var("ASC_TEST_LANDLOCK_PROBE_SYSCALL")
        .unwrap()
        .parse()
        .unwrap();
    let errno = std::env::var("ASC_TEST_LANDLOCK_PROBE_ERRNO")
        .unwrap()
        .parse()
        .unwrap();
    let mut rules = BTreeMap::from([(syscall, vec![])]);
    if std::env::var_os("ASC_TEST_LANDLOCK_PROBE_BLOCK_CLEANUP").is_some() {
        let condition = SeccompCondition::new(
            2,
            SeccompCmpArgLen::Dword,
            SeccompCmpOp::Eq,
            libc::AT_REMOVEDIR as u64,
        )
        .unwrap();
        rules.insert(
            libc::SYS_unlinkat,
            vec![SeccompRule::new(vec![condition]).unwrap()],
        );
    }
    let filter = SeccompFilter::new(
        rules,
        SeccompAction::Allow,
        SeccompAction::Errno(errno),
        std::env::consts::ARCH.try_into().unwrap(),
    )
    .unwrap();
    let program: BpfProgram = filter.try_into().unwrap();
    seccompiler::apply_filter(&program).unwrap();
    let error = Command::new(CLI).args(["landlock", "--probe"]).exec();
    panic!("cannot run Landlock probe fixture: {error}");
}

fn report(output: &Output) -> Value {
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    let json = stdout
        .lines()
        .find(|line| line.starts_with('{'))
        .unwrap_or_else(|| panic!("missing probe report: {stdout}\n{stderr}"));
    let report: Value = serde_json::from_str(json).unwrap();
    assert_eq!(report["version"], 1);
    assert_eq!(report["operation"], "probe");
    report
}
