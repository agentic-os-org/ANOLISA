//! `pkg install` reports one version when several copies are installed.
//!
//! rpm and dpkg-query print their format once per match: every installed
//! kernel, or every architecture of a multilib package.
#![cfg(unix)]

use std::env;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

use cosh_platform::detect::Distro;
use cosh_platform::pkg::pkg_install;

/// Answers like `rpm` and `dpkg-query`: the format, expanded once per copy.
const QUERY_STUB: &str = r#"
for package; do :; done
case "$package" in
  kernel) copies='300:6.1:17.al8 100:5.10:16.al8 200:5.10:18.al8' ;;
  glibc) copies='100:2.32:1.al8 100:2.32:1.al8' ;;
  *) copies='100:1.2:3.al8' ;;
esac
for copy in $copies; do
  time=${copy%%:*} rest=${copy#*:}
  case "$*" in *'%{INSTALLTIME} '*) printf '%s ' "$time" ;; esac
  printf '%s-%s' "${rest%%:*}" "${rest#*:}"
  case "$*" in *"
"*) echo ;; esac
done
"#;

fn write_stub(path: &Path, script: &str) {
    fs::write(path, format!("#!/bin/sh\n{script}")).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
}

#[test]
fn install_reports_one_version_for_several_installed_copies() {
    let temp = tempfile::tempdir().unwrap();
    for command in ["dnf", "apt-get", "zypper"] {
        write_stub(&temp.path().join(command), "exit 0\n");
    }
    write_stub(
        &temp.path().join("apt-cache"),
        "printf '%s\\n' glibc single\n",
    );
    for command in ["rpm", "dpkg-query"] {
        write_stub(&temp.path().join(command), QUERY_STUB);
    }
    // This integration-test binary has one test, so replacing PATH is safe.
    env::set_var("PATH", temp.path());

    let version = "3".to_string();
    let rpm = Distro::Alinux {
        version: version.clone(),
    };
    let zypper = Distro::OpenSUSE {
        version: version.clone(),
    };
    let apt = Distro::Ubuntu { version };
    for (distro, package, expected) in [
        (&rpm, "kernel", "6.1-17.al8"),
        (&rpm, "glibc", "2.32-1.al8"),
        (&rpm, "single", "1.2-3.al8"),
        (&zypper, "kernel", "6.1-17.al8"),
        (&apt, "glibc", "2.32-1.al8"),
        (&apt, "single", "1.2-3.al8"),
    ] {
        let result = pkg_install(distro, package, false).expect(package);
        assert_eq!(result.version, expected, "{distro} {package}");
    }
}
