//! Public package queries against isolated package-manager fixtures.
#![cfg(unix)]

use std::env;
use std::ffi::OsString;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

use cosh_platform::detect::Distro;
use cosh_platform::pkg::{pkg_install, pkg_list, pkg_remove, pkg_search};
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

fn write_backend(path: &Path, stdout: &str, stderr: &str, exit_code: i32) {
    let stdout = stdout.replace('\'', "'\"'\"'");
    let stderr = stderr.replace('\'', "'\"'\"'");
    fs::write(
        path,
        format!(
            "#!/bin/sh\nprintf '%s' '{stdout}'\nprintf '%s' '{stderr}' >&2\nexit {exit_code}\n"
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
            "fixture\t1.2.3\thi \nremoved\t1.0\trc \n",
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
            write_backend(&bin.join(backend), case.stdout, case.stderr, case.exit_code);
            let result = pkg_list(&distro);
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

    check_zypper_table_records(&bin);
    check_dnf5_results(&bin);
    check_zypper_exit_codes(&bin);
}

// Streams, layout and exit codes of dnf5 5.2.18.0 on Fedora 43.
fn check_dnf5_results(bin: &Path) {
    let dnf = bin.join("dnf");
    fs::write(
        &dnf,
        r#"#!/bin/sh
case "$1 $2" in
"list --installed")
    printf 'Installed packages\ntree.x86_64 2.2.1-2.fc43 fedora\n' ;;
"list "*)
    echo 'No matching packages to list' >&2
    exit 1 ;;
"search "*)
    printf 'Matched fields: name (exact), summary\n'
    printf ' tree.x86_64\tFile system : tree viewer\n'
    printf 'Matched fields: name, summary\n'
    printf ' ebtree.x86_64\tElastic binary tree library\n' ;;
"remove "*)
    echo 'Nothing to do.'
    echo 'No packages to remove for argument: tree' >&2 ;;
esac
"#,
    )
    .unwrap();
    fs::set_permissions(&dnf, fs::Permissions::from_mode(0o755)).unwrap();
    let distro = Distro::Fedora {
        version: "43".to_string(),
    };

    let list = pkg_list(&distro).unwrap();
    assert_eq!(list.total, 1, "{list:?}");
    assert_eq!(list.packages[0].name, "tree");
    assert_eq!(list.packages[0].version, "2.2.1-2.fc43");

    let search = pkg_search(&distro, "tree").unwrap();
    assert_eq!(search.total, 1, "{search:?}");
    assert_eq!(search.packages[0].name, "tree");
    assert_eq!(search.packages[0].summary, "File system : tree viewer");

    for (dry_run, code) in [
        (false, ErrorCode::PkgBackendError),
        (true, ErrorCode::PkgNotFound),
    ] {
        let error = pkg_remove(&distro, "tree", dry_run).expect_err("tree is not installed");
        assert_eq!(error.code, code, "dry_run={dry_run}: {error}");
        assert!(error.message.contains("is not installed"), "{error}");
    }
}

// Zypper exits 104 when nothing matched and 106 when it completed the command
// but skipped a repository that failed to refresh.
fn check_zypper_exit_codes(bin: &Path) {
    let zypper = bin.join("zypper");
    let distro = Distro::OpenSUSE {
        version: "fixture".to_string(),
    };
    let rows = "S | Name | Summary | Type\n\
                --+------+---------+-----\n\
                i | fixture | Fixture | package\n";
    let skipped = "Some of the repositories have not been refreshed because of an error.\n";

    write_backend(&zypper, "No matching items found.\n", "", 104);
    assert_eq!(pkg_search(&distro, "fixture").unwrap().total, 0);
    let error = pkg_install(&distro, "fixture", false).expect_err("exit 104 installs nothing");
    assert_eq!(error.code, ErrorCode::PkgBackendError, "{error}");

    write_backend(&zypper, rows, skipped, 106);
    let search = pkg_search(&distro, "fixture").unwrap();
    assert_eq!(search.total, 1, "{search:?}");
    assert_eq!(search.packages[0].name, "fixture");

    write_backend(&zypper, "(1/1) Installing: fixture [done]\n", skipped, 106);
    for dry_run in [true, false] {
        let installed = pkg_install(&distro, "fixture", dry_run).unwrap();
        assert!(!installed.already_installed, "dry_run={dry_run}");
    }

    write_backend(&zypper, rows, "Repository is locked.\n", 7);
    assert!(pkg_search(&distro, "fixture").is_err());
    assert!(pkg_install(&distro, "fixture", false).is_err());
}

fn check_zypper_table_records(bin: &Path) {
    let distro = Distro::OpenSUSE {
        version: "fixture".to_string(),
    };
    // Both Zypper 1.14.93 status formatters can emit these markers.
    let statuses = [
        "", "l", "P", "R", "i", "i+", "il", "iP", "iR", "v", "v+", "vl", "vP", "vR", "!", "!l",
        "!P", "!R",
    ];
    let layouts = [
        ("plain table", "", "Name", "Summary"),
        (
            "progress before table",
            "Loading repository data...\nReading installed packages...\n\n",
            "Name",
            "Summary",
        ),
        (
            "localized table with extra progress",
            "Repository-Daten werden geladen...\nInstallierte Pakete werden gelesen...\n\nWeitere Informationen\n",
            "Paketname",
            "Zusammenfassung",
        ),
    ];

    for (layout, preamble, name, summary) in layouts {
        for populated in [true, false] {
            let mut list_output = format!(
                "{preamble}S | {name} | Type | Version | Arch | Repository\n\
                 --+------+-----+---------+------+-----------\n"
            );
            let mut search_output = format!(
                "{preamble}S | {name} | {summary} | Type\n\
                 --+------+---------+-----\n"
            );
            if populated {
                for (index, status) in statuses.iter().enumerate() {
                    list_output.push_str(&format!(
                        "{status} | fixture-{index} | package | 1.2.{index} | x86_64 | @System\n"
                    ));
                    search_output.push_str(&format!(
                        "{status} | fixture-{index} | Fixture {index} | package\n"
                    ));
                }
            }

            write_backend(&bin.join("zypper"), &list_output, "", 0);
            let list = pkg_list(&distro).unwrap();
            write_backend(&bin.join("zypper"), &search_output, "", 0);
            let search = pkg_search(&distro, "fixture-*").unwrap();
            let expected = if populated { statuses.len() } else { 0 };
            let scenario = format!("{layout}, populated={populated}");
            assert_eq!(
                (list.total, search.total),
                (expected, expected),
                "{scenario}"
            );
            assert_eq!(list.packages.len(), expected, "{scenario}");
            assert_eq!(search.packages.len(), expected, "{scenario}");
            for (index, (listed, found)) in list.packages.iter().zip(&search.packages).enumerate() {
                assert_eq!(listed.name, format!("fixture-{index}"), "{scenario}");
                assert_eq!(listed.version, format!("1.2.{index}"), "{scenario}");
                assert_eq!(listed.arch.as_deref(), Some("x86_64"), "{scenario}");
                assert_eq!(listed.repo.as_deref(), Some("@System"), "{scenario}");
                assert_eq!(found.name, listed.name, "{scenario}");
                assert_eq!(found.summary, format!("Fixture {index}"), "{scenario}");
                assert_eq!(found.version, None, "{scenario}");
                assert_eq!(found.installed, statuses[index] == "i", "{scenario}");
            }
        }
    }

    for output in ["", "Loading repository data...\nNo matching items found.\n"] {
        write_backend(&bin.join("zypper"), output, "", 0);
        assert_eq!(pkg_list(&distro).unwrap().total, 0);
        assert_eq!(pkg_search(&distro, "fixture-*").unwrap().total, 0);
    }
}
