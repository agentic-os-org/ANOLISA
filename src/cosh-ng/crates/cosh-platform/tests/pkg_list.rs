//! Public package-list behavior against isolated package-manager fixtures.
#![cfg(unix)]

use std::env;
use std::ffi::OsString;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

use cosh_platform::detect::Distro;
use cosh_platform::pkg::pkg_list;
use cosh_types::error::ErrorCode;

struct EnvironmentGuard {
    path: Option<OsString>,
    home: Option<OsString>,
}

impl EnvironmentGuard {
    fn install(bin: &Path, home: &Path) -> Self {
        let saved = Self {
            path: env::var_os("PATH"),
            home: env::var_os("HOME"),
        };
        // This integration-test binary has one test. Its subprocesses see a
        // fixed environment, and every executable comes from this fixture.
        env::set_var("PATH", bin);
        env::set_var("HOME", home);
        saved
    }
}

impl Drop for EnvironmentGuard {
    fn drop(&mut self) {
        for (name, value) in [("PATH", &self.path), ("HOME", &self.home)] {
            match value {
                Some(value) => env::set_var(name, value),
                None => env::remove_var(name),
            }
        }
    }
}

enum Expected {
    Empty,
    Package,
    BackendError,
}

struct Case<'a> {
    name: &'static str,
    exit_code: i32,
    stdout: &'a str,
    stderr: &'a str,
    expected: Expected,
}

fn write_backend(path: &Path, case: &Case<'_>) {
    let stdout = case.stdout.replace('\'', "'\"'\"'");
    let stderr = case.stderr.replace('\'', "'\"'\"'");
    fs::write(
        path,
        format!(
            "#!/bin/sh\nprintf '%s' '{stdout}'\nprintf '%s' '{stderr}' >&2\nexit {}\n",
            case.exit_code
        ),
    )
    .unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
}

#[test]
fn package_list_preserves_backend_failures_and_successful_empty_results() {
    let temp = tempfile::tempdir().unwrap();
    let bin = temp.path().join("bin");
    let home = temp.path().join("home");
    fs::create_dir(&bin).unwrap();
    fs::create_dir(&home).unwrap();
    let _environment = EnvironmentGuard::install(&bin, &home);

    let backends = [
        (
            "dnf",
            Distro::Fedora {
                version: "fixture".to_string(),
            },
            "Installed Packages\nfixture.x86_64 1.2.3 @System\n",
        ),
        (
            "dpkg-query",
            Distro::Debian {
                version: "fixture".to_string(),
            },
            "fixture\t1.2.3\tii \n",
        ),
        (
            "zypper",
            Distro::OpenSUSE {
                version: "fixture".to_string(),
            },
            "S | Name | Type | Version | Arch | Repository\n\
             --+------+-----+---------+------+-----------\n\
             i | fixture | package | 1.2.3 | x86_64 | @System\n",
        ),
        (
            "brew",
            Distro::MacOS {
                version: "fixture".to_string(),
            },
            "fixture 1.2.3\n",
        ),
    ];

    for (backend, distro, package_output) in backends {
        let cases = [
            Case {
                name: "successful package list",
                exit_code: 0,
                stdout: package_output,
                stderr: "",
                expected: Expected::Package,
            },
            Case {
                name: "successful empty list",
                exit_code: 0,
                stdout: "",
                stderr: "",
                expected: Expected::Empty,
            },
            Case {
                name: "backend failure without package output",
                exit_code: 7,
                stdout: "",
                stderr: "package database unavailable\n",
                expected: Expected::BackendError,
            },
            Case {
                name: "backend failure with partial package output",
                exit_code: 7,
                stdout: package_output,
                stderr: "package database unavailable\n",
                expected: Expected::BackendError,
            },
            Case {
                name: "backend failure with empty stderr",
                exit_code: 7,
                stdout: package_output,
                stderr: "",
                expected: Expected::BackendError,
            },
            Case {
                name: "backend failure with whitespace stderr",
                exit_code: 7,
                stdout: package_output,
                stderr: " \t\n",
                expected: Expected::BackendError,
            },
            Case {
                name: "exit 104 is an empty search only for zypper",
                exit_code: 104,
                stdout: "",
                stderr: "",
                expected: if backend == "zypper" {
                    Expected::Empty
                } else {
                    Expected::BackendError
                },
            },
            Case {
                name: "exit 106 preserves installed packages only for zypper",
                exit_code: 106,
                stdout: package_output,
                stderr: "Some repositories were skipped during refresh.\n",
                expected: if backend == "zypper" {
                    Expected::Package
                } else {
                    Expected::BackendError
                },
            },
            Case {
                name: "exit 106 preserves an empty installed list only for zypper",
                exit_code: 106,
                stdout: "",
                stderr: "Some repositories were skipped during refresh.\n",
                expected: if backend == "zypper" {
                    Expected::Empty
                } else {
                    Expected::BackendError
                },
            },
        ];

        for case in cases {
            write_backend(&bin.join(backend), &case);
            let result = pkg_list(&distro, true);
            let scenario = format!("{backend}: {}", case.name);
            match case.expected {
                Expected::Empty => {
                    let list = result.unwrap_or_else(|error| panic!("{scenario}: {error}"));
                    assert_eq!(list.total, 0, "{scenario}");
                    assert!(list.packages.is_empty(), "{scenario}: {list:?}");
                }
                Expected::Package => {
                    let list = result.unwrap_or_else(|error| panic!("{scenario}: {error}"));
                    assert_eq!(list.total, 1, "{scenario}: {list:?}");
                    assert_eq!(list.packages.len(), 1, "{scenario}: {list:?}");
                    assert_eq!(list.packages[0].name, "fixture", "{scenario}");
                    assert_eq!(list.packages[0].version, "1.2.3", "{scenario}");
                }
                Expected::BackendError => {
                    let error = result.expect_err(&scenario);
                    assert_eq!(error.code, ErrorCode::PkgBackendError, "{scenario}");
                    assert_eq!(error.subsystem, "pkg", "{scenario}");
                    assert!(error.recoverable, "{scenario}");
                    assert!(error.message.contains(backend), "{scenario}: {error}");
                    assert!(
                        error.message.contains(&case.exit_code.to_string()),
                        "{scenario}: {error}"
                    );
                    if !case.stderr.trim().is_empty() {
                        assert!(
                            error.message.contains(case.stderr.trim()),
                            "{scenario}: {error}"
                        );
                    }
                }
            }
        }
    }
}
