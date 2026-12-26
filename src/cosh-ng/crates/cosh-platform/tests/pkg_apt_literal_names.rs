//! apt-get must never receive a name it would read as something else.
//!
//! `apt-get install nano-` removes `nano`, `apt-get remove sl+` installs `sl`,
//! and a name holding `.` or `+` that matches no package is used as a regex.
#![cfg(unix)]

use std::env;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

use cosh_platform::detect::Distro;
use cosh_platform::pkg::{pkg_install, pkg_remove};
use cosh_types::error::ErrorCode;

fn write_stub(path: &Path, script: &str) {
    fs::write(path, format!("#!/bin/sh\n{script}")).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
}

#[test]
fn apt_only_receives_exact_package_names() {
    let temp = tempfile::tempdir().unwrap();
    let log = temp.path().join("apt-get.log");
    write_stub(
        &temp.path().join("apt-get"),
        &format!("echo \"$*\" >>'{}'\n", log.display()),
    );
    write_stub(
        &temp.path().join("apt-cache"),
        "printf '%s\\n' nano sl g++ python3.10\n",
    );
    // This integration-test binary has one test, so replacing PATH is safe.
    env::set_var("PATH", temp.path());
    let distro = Distro::Ubuntu {
        version: "22.04".to_string(),
    };

    for name in [
        "nano-",
        "sl+",
        "nano:amd64-",
        "sl:amd64+",
        "cowsa.",
        "cow+say",
    ] {
        for dry_run in [false, true] {
            let install = pkg_install(&distro, name, dry_run).expect_err(name);
            assert_eq!(install.code, ErrorCode::PkgNotFound, "install {name}");
            let remove = pkg_remove(&distro, name, dry_run).expect_err(name);
            assert_eq!(remove.code, ErrorCode::PkgNotFound, "remove {name}");
        }
    }
    assert!(!log.exists(), "apt-get ran for a rewritable name");

    for name in ["nano", "g++", "g++:amd64", "python3.10"] {
        pkg_install(&distro, name, false).expect(name);
        pkg_remove(&distro, name, false).expect(name);
    }
    let calls = fs::read_to_string(&log).unwrap();
    assert!(calls.contains("install -y -- g++\n"), "{calls}");
    assert!(calls.contains("remove -y -- python3.10\n"), "{calls}");
    assert_eq!(calls.lines().count(), 8, "{calls}");

    // A failed lookup is a backend error, not a missing package.
    write_stub(
        &temp.path().join("apt-cache"),
        "echo 'E: lists are unreadable' >&2\nexit 100\n",
    );
    for dry_run in [false, true] {
        let install = pkg_install(&distro, "g++", dry_run).expect_err("install");
        let remove = pkg_remove(&distro, "g++", dry_run).expect_err("remove");
        for error in [install, remove] {
            assert_eq!(error.code, ErrorCode::PkgBackendError, "{}", error.message);
            assert!(
                error.message.contains("lists are unreadable"),
                "{}",
                error.message
            );
            assert!(error.recoverable);
        }
    }
    assert_eq!(fs::read_to_string(&log).unwrap(), calls, "apt-get ran");
}
