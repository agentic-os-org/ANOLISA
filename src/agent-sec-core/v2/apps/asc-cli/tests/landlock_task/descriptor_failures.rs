//! Inject descriptor cleanup errors in a separate Linux process.

use std::collections::BTreeMap;
use std::os::unix::process::CommandExt as _;
use std::process::{Command, Stdio};

use seccompiler::{
    BpfProgram, SeccompAction, SeccompCmpArgLen, SeccompCmpOp, SeccompCondition, SeccompFilter,
    SeccompRule,
};

use super::{CLI, Fixture, PYTHON};

#[test]
fn kernel_verifies_descriptor_cleanup_after_bulk_and_fallback_failures() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let fixture = Fixture::new();
    for fail_fallback in [false, true] {
        let output = Command::new("/bin/sh")
            .args(["-c", "exec 9< \"$1\"; shift; exec \"$@\"", "fixture"])
            .arg(fixture.root.join("files/denied"))
            .arg(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "descriptor_failures::fd_cleanup_fixture",
                "--nocapture",
                "--ignored",
            ])
            .env("ASC_TEST_FD_CLEANUP_POLICY", &fixture.policy)
            .env(
                "ASC_TEST_FD_CLEANUP_FALLBACK",
                u8::from(fail_fallback).to_string(),
            )
            .stdin(Stdio::null())
            .output()
            .unwrap();

        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.contains("FD_FILTER_INSTALLED"), "{stdout}\n{stderr}");
        if fail_fallback {
            assert!(!output.status.success(), "{stdout}\n{stderr}");
            assert!(!stdout.contains("TARGET_STARTED"), "{stdout}");
            assert!(
                stderr.contains("descriptor 9 is missing close-on-exec"),
                "{stderr}"
            );
        } else {
            assert!(output.status.success(), "{stdout}\n{stderr}");
            assert!(stdout.contains("TARGET_STARTED"), "{stdout}");
        }
    }
}

#[test]
#[ignore = "subprocess fixture invoked by the descriptor cleanup test"]
fn fd_cleanup_fixture() {
    let policy = std::env::var_os("ASC_TEST_FD_CLEANUP_POLICY").unwrap();
    let fail_fallback = std::env::var("ASC_TEST_FD_CLEANUP_FALLBACK").unwrap() == "1";
    let mut rules = BTreeMap::from([(libc::SYS_close_range, vec![])]);
    if fail_fallback {
        let condition = |index, value| {
            SeccompCondition::new(index, SeccompCmpArgLen::Dword, SeccompCmpOp::Eq, value).unwrap()
        };
        rules.insert(
            libc::SYS_fcntl,
            vec![
                SeccompRule::new(vec![
                    condition(0, 9),
                    condition(1, u64::try_from(libc::F_SETFD).unwrap()),
                ])
                .unwrap(),
            ],
        );
    }
    let filter = SeccompFilter::new(
        rules,
        SeccompAction::Allow,
        SeccompAction::Errno(u32::try_from(libc::EPERM).unwrap()),
        std::env::consts::ARCH.try_into().unwrap(),
    )
    .unwrap();
    let program: BpfProgram = filter.try_into().unwrap();
    seccompiler::apply_filter(&program).unwrap();
    eprintln!("FD_FILTER_INSTALLED");

    let error = Command::new(CLI)
        .args(["landlock", "--policy"])
        .arg(policy)
        .args([
            "--",
            PYTHON,
            "-I",
            "-c",
            "import errno, os\ntry: os.fstat(9)\nexcept OSError as e: assert e.errno == errno.EBADF\nelse: raise AssertionError('descriptor survived exec')\nprint('TARGET_STARTED')",
        ])
        .exec();
    panic!("cannot run launcher fixture: {error}");
}
