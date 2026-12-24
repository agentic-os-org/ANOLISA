//! Checks the structured launcher contract with and without kernel installation.

use std::collections::BTreeMap;
use std::fs::{self, File};
use std::os::unix::fs::PermissionsExt as _;
use std::os::unix::process::CommandExt as _;
use std::path::Path;
use std::process::{Command, Stdio};

use seccompiler::{BpfProgram, SeccompAction, SeccompFilter};
use serde_json::Value;

use super::{CLI, EXEC, Fixture, PYTHON, READ, READ_WRITE, WRITE, file, launch, statement, tree};

fn kernel_tests_enabled() -> bool {
    std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_some()
}

#[test]
fn inline_cedar_and_envelopes_match_policy_files() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("permit.cedar");
    let cedar = format!("permit(principal, {READ}, resource);");
    let check = |input: &Path| {
        let output = launch(input)
            .args(["--check", "--", "/bin/true"])
            .output()
            .unwrap();
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(output.status.success(), report["decision"] == "allow");
        report
    };
    for input in [
        cedar.clone(),
        format!("  // policy\n@id(\"read\")\n{cedar}"),
        format!("forbid (principal, {READ}, resource);"),
        serde_json::json!({
            "language": "cedar",
            "content": {
                "schema": asc_policy_cedar::schema::embedded_reference(),
                "text": cedar
            }
        })
        .to_string(),
    ] {
        fs::write(&path, &input).unwrap();
        let report = check(&path);
        assert_ne!(report["error"]["stage"], "policy", "{report}");
        if kernel_tests_enabled() {
            assert_eq!(report["installation"], "installed", "{report}");
        }
        assert_eq!(check(Path::new(&input)), report);
    }
    let bad = check(Path::new("// private comment\npermit(broken);"));
    let message = bad["error"]["message"].as_str().unwrap();
    assert_eq!(bad["error"]["stage"], "policy");
    assert!(message.contains("[Landlock] Cannot apply inline Cedar policy"));
    assert!(!message.contains("private comment"));
    assert_eq!(
        check(&tmp.path().join("missing.cedar"))["error"]["stage"],
        "policy"
    );
}

#[test]
fn best_effort_skips_symlink_grants_without_granting_the_target() {
    if !kernel_tests_enabled() {
        return;
    }
    let fixture = Fixture::new();
    let alias = fixture.root.join("alias");
    let target = fixture.root.join("denied");
    std::os::unix::fs::symlink(&target, &alias).unwrap();
    let policy = fixture.root.join("symlink.cedar");
    let grant = format!(
        "@id(\"alias-read\")\n{}",
        statement("permit", READ, "when", &tree(&alias))
    );
    fs::write(&policy, &grant).unwrap();
    let check = || {
        let output = launch(&policy)
            .args(["--check", "--best-effort", "--", "/bin/true"])
            .output()
            .unwrap();
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert!(output.status.success(), "{report}");
        assert_eq!(report["installation"], "installed");
        assert_eq!(report["diagnostics"][0]["kind"], "skipped_grant");
        assert_eq!(report["diagnostics"][0]["statement_id"], "alias-read");
        assert!(
            report["diagnostics"][0]["reason"]
                .as_str()
                .unwrap()
                .contains(alias.to_str().unwrap())
        );
        report
    };
    assert_eq!(check()["projected"], serde_json::json!([]));

    let mixed = grant + &statement("permit", READ, "when", &tree(Path::new("/usr")));
    fs::write(&policy, mixed).unwrap();
    let report = check();
    assert_eq!(report["projected"].as_array().unwrap().len(), 1);
    assert_eq!(report["projected"][0]["path"], "/usr");
    let output = launch(&policy)
        .args(["--best-effort", "--", "/usr/bin/cat"])
        .arg(target.join("entry"))
        .env("LC_ALL", "C")
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("alias-read"), "{stderr}");
    assert!(stderr.contains("entry: Permission denied"), "{stderr}");
}

#[test]
fn skipped_grants_do_not_mask_later_pin_errors() {
    if !kernel_tests_enabled() {
        return;
    }
    let fixture = Fixture::new();
    let alias = fixture.root.join("alias");
    std::os::unix::fs::symlink(fixture.root.join("denied"), &alias).unwrap();
    let child = file(&alias.join("entry"));
    let missing = fixture.root.join("missing");
    let policy = statement("permit", READ, "when", &file(Path::new("/dev/urandom")))
        + &statement("permit", READ, "when", &child)
        + &statement("permit", EXEC, "when", &child)
        + &statement("permit", READ, "when", &file(&missing));
    let output = launch(Path::new(&policy))
        .args(["--check", "--best-effort", "--", "/bin/true"])
        .output()
        .unwrap();
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert_eq!(report["installation"], "not_attempted");
    assert_eq!(report["error"]["stage"], "policy");
    assert!(
        report["error"]["message"]
            .as_str()
            .unwrap()
            .contains(missing.to_str().unwrap()),
        "{report}"
    );
    let diagnostics = report["diagnostics"].as_array().unwrap();
    assert_eq!(diagnostics.len(), 3, "{report}");
    assert!(
        diagnostics
            .iter()
            .all(|item| item["kind"] == "skipped_grant")
    );
    assert_ne!(
        diagnostics[1]["statement_id"],
        diagnostics[2]["statement_id"]
    );
}

#[test]
fn unsupported_character_device_is_withheld_only_in_best_effort() {
    if !kernel_tests_enabled() {
        return;
    }
    let device = Path::new("/dev/urandom");
    let policy = statement("permit", READ, "when", &file(device));
    for best_effort in [false, true] {
        let mut command = launch(Path::new(&policy));
        if best_effort {
            command.arg("--best-effort");
        }
        let output = command
            .args(["--check", "--", "/bin/true"])
            .output()
            .unwrap();
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(output.status.success(), best_effort, "{report}");
        if best_effort {
            assert_eq!(report["installation"], "installed");
            assert_eq!(report["projected"], serde_json::json!([]));
            assert_eq!(report["diagnostics"][0]["kind"], "skipped_grant");
            assert!(
                report["diagnostics"][0]["reason"]
                    .as_str()
                    .unwrap()
                    .contains("/dev/urandom")
            );
        } else {
            assert_eq!(report["error"]["stage"], "policy");
        }
    }
}

#[test]
fn strict_check_reports_read_conflict_and_candidate_rules() {
    let fixture = Fixture::new();
    let policy = fixture.root.join("mixed.cedar");
    let credentials = fixture.root.join("credentials");
    let out = fixture.root.join("out");
    fs::create_dir(&out).unwrap();
    fs::write(
        &policy,
        statement("permit", READ, "when", &tree(Path::new("/")))
            + &statement("permit", READ_WRITE, "when", &tree(&out))
            + "@id(\"9\")\n"
            + &statement("forbid", READ, "when", &tree(&credentials))
            + r#"@id("network")
permit(principal, action == SecCore::Action::"network.use", resource == SecCore::Network::"all");"#,
    )
    .unwrap();

    let checked = |extra: &[&str]| {
        launch(&policy)
            .arg("--check")
            .args(extra)
            .args(["--", "/bin/sh", "-c", "echo TARGET_STARTED"])
            .output()
            .unwrap()
    };
    let rejected = checked(&[]);
    assert_eq!(rejected.status.code(), Some(1));
    let report: Value = serde_json::from_slice(&rejected.stdout).unwrap();
    assert_eq!(report["version"], 1);
    assert_eq!(report["operation"], "check");
    assert_eq!(report["mode"], "strict");
    assert_eq!(report["decision"], "reject");
    assert_eq!(report["installation"], "not_attempted");
    assert_eq!(report["error"]["stage"], "policy");
    let projected_write = |report: &Value| {
        let abi = report["kernel_abi"].as_u64().unwrap_or(3);
        let grant = report["projected"]
            .as_array()
            .unwrap()
            .iter()
            .find(|rule| rule["path"] == out.to_str().unwrap())
            .expect("output directory has a projected grant");
        assert_eq!(grant["recursive"], true);
        let access = grant["access"].as_array().unwrap();
        assert!(access.contains(&"write_file".into()));
        assert_eq!(access.contains(&"truncate".into()), abi >= 3);
        assert_eq!(access.contains(&"refer".into()), abi >= 2);
    };
    projected_write(&report);
    let diagnostics = report["diagnostics"].as_array().unwrap();
    assert!(diagnostics.iter().any(|item| {
        item["kind"] == "unenforced"
            && item["statement_id"] == "9"
            && item["reason"].as_str().unwrap().contains("credentials")
    }));
    assert!(
        diagnostics
            .iter()
            .any(|item| { item["kind"] == "out_of_scope" && item["statement_id"] == "network" })
    );

    if kernel_tests_enabled() {
        let allowed = checked(&["--best-effort"]);
        let best_effort: Value = serde_json::from_slice(&allowed.stdout).unwrap();
        assert!(allowed.status.success(), "{best_effort}");
        assert_eq!(best_effort["mode"], "best_effort");
        assert_eq!(best_effort["decision"], "allow");
        assert_eq!(best_effort["installation"], "installed");
        assert_eq!(best_effort["diagnostics"], report["diagnostics"]);
        assert_eq!(best_effort["minimum_abi"], 1);
        assert!(best_effort["kernel_abi"].as_u64().unwrap() >= 1);
        projected_write(&best_effort);
        assert_eq!(best_effort["kernel_abi"], report["kernel_abi"]);
    }
}

#[test]
fn unprojectable_execution_statements_cannot_enable_ambient_execution() {
    let fixture = Fixture::new();
    for (effect, predicate) in [
        ("permit", r#"context.input.cwd == "/safe""#),
        ("permit", "context.input.arg_count == 0"),
        ("forbid", r#"context.input.cwd == "/safe""#),
    ] {
        let mut policy = statement("permit", READ, "when", &tree(Path::new("/")));
        if effect == "forbid" {
            policy.push_str(&statement("permit", EXEC, "when", &tree(Path::new("/"))));
        }
        policy.push_str("@id(\"conditional_exec\")\n");
        policy.push_str(&statement(
            effect,
            EXEC,
            "when",
            &format!(r#"resource.path == "/usr/bin/true" && {predicate}"#),
        ));
        fs::write(&fixture.policy, policy).unwrap();
        let check = |args: &[&str]| {
            let output = launch(&fixture.policy)
                .arg("--check")
                .args(args)
                .args(["--", "/bin/sh", "-c", "echo TARGET_STARTED"])
                .output()
                .unwrap();
            let report: Value = serde_json::from_slice(&output.stdout).unwrap();
            (output.status, report)
        };
        let assert_execution_report = |report: &Value| {
            if report["kernel_abi"].is_number() {
                assert!(
                    report["handled_access"]
                        .as_array()
                        .unwrap()
                        .contains(&"execute".into())
                );
            }
            let diagnostic = report["diagnostics"]
                .as_array()
                .unwrap()
                .iter()
                .find(|item| {
                    item["statement_id"] == "conditional_exec" && item["kind"] == "unenforced"
                })
                .expect("the unsupported execution statement is reported");
            assert!(
                diagnostic["reason"]
                    .as_str()
                    .unwrap()
                    .contains("withholding")
            );
            assert!(report["projected"].as_array().unwrap().iter().all(|rule| {
                !rule["access"]
                    .as_array()
                    .unwrap()
                    .contains(&"execute".into())
            }));
        };
        let (status, strict) = check(&[]);
        assert_eq!(status.code(), Some(1), "{strict}");
        assert_eq!(strict["error"]["stage"], "policy");
        assert_eq!(strict["installation"], "not_attempted");
        assert_execution_report(&strict);

        if kernel_tests_enabled() {
            let (status, best_effort) = check(&["--best-effort"]);
            assert!(status.success(), "{best_effort}");
            assert_eq!(best_effort["installation"], "installed");
            assert_execution_report(&best_effort);
            super::verify_rejection(
                launch(&fixture.policy).arg("--best-effort"),
                "Permission denied",
            );
        }
    }
}

#[test]
fn symlink_alias_execution_restriction_withholds_execution_grants() {
    let fixture = Fixture::new();
    let granted = fixture.root.join("granted");
    let payload = granted.join("payload.sh");
    let alias = fixture.root.join("alias.sh");
    let marker = fixture.root.join("marker");
    fs::create_dir(&granted).unwrap();
    fs::write(
        &payload,
        format!("#!/bin/sh\nprintf ran > \"{}\"\n", marker.display()),
    )
    .unwrap();
    fs::set_permissions(&payload, fs::Permissions::from_mode(0o755)).unwrap();
    std::os::unix::fs::symlink(&payload, &alias).unwrap();
    let shell = fs::canonicalize("/bin/sh").unwrap();
    let mut policy = statement("permit", READ, "when", &tree(Path::new("/")))
        + &statement("permit", WRITE, "when", &tree(&fixture.root))
        + &statement("permit", EXEC, "when", &tree(&granted))
        + &statement("permit", EXEC, "when", &tree(shell.parent().unwrap()));
    for runtime in ["/lib", "/lib64", "/usr/lib", "/usr/lib64"] {
        if let Ok(runtime) = fs::canonicalize(runtime) {
            policy.push_str(&statement("permit", EXEC, "when", &tree(&runtime)));
        }
    }
    policy.push_str("@id(\"alias-exec\")\n@message(\"alias blocked\")\n");
    policy.push_str(&statement("forbid", EXEC, "when", &file(&alias)));
    fs::write(&fixture.policy, policy).unwrap();

    let check = |args: &[&str]| {
        let output = launch(&fixture.policy)
            .arg("--check")
            .args(args)
            .arg("--")
            .arg(&alias)
            .output()
            .unwrap();
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        (output.status, report)
    };
    let assert_execution_report = |report: &Value| {
        let diagnostic = report["diagnostics"]
            .as_array()
            .unwrap()
            .iter()
            .find(|item| item["statement_id"] == "alias-exec" && item["kind"] == "unenforced")
            .expect("the alias execution restriction is reported");
        assert!(
            diagnostic["reason"]
                .as_str()
                .unwrap()
                .contains("withholding all execution grants"),
            "{diagnostic}"
        );
        assert!(report["projected"].as_array().unwrap().iter().all(|rule| {
            !rule["access"]
                .as_array()
                .unwrap()
                .contains(&"execute".into())
        }));
    };
    let (status, strict) = check(&[]);
    assert_eq!(status.code(), Some(1), "{strict}");
    assert_eq!(strict["error"]["stage"], "policy");
    assert_eq!(strict["installation"], "not_attempted");
    assert_execution_report(&strict);

    if kernel_tests_enabled() {
        let (status, best_effort) = check(&["--best-effort"]);
        assert!(status.success(), "{best_effort}");
        assert_eq!(best_effort["decision"], "allow");
        assert_eq!(best_effort["installation"], "installed");
        assert_execution_report(&best_effort);
        let launch_output = launch(&fixture.policy)
            .arg("--best-effort")
            .arg("--")
            .arg(&alias)
            .output()
            .unwrap();
        assert!(!launch_output.status.success());
        assert!(launch_output.stdout.is_empty());
        assert!(
            String::from_utf8_lossy(&launch_output.stderr).contains("Permission denied"),
            "{}",
            String::from_utf8_lossy(&launch_output.stderr)
        );
        assert!(!marker.exists(), "the forbidden payload ran");
    }
}

#[test]
fn read_write_only_policy_retains_ambient_execution() {
    if !kernel_tests_enabled() {
        return;
    }
    let fixture = Fixture::new();
    let writable = fixture.root.join("read-write");
    fs::write(
        &fixture.policy,
        statement("permit", READ, "when", &tree(Path::new("/")))
            + &statement("permit", READ_WRITE, "when", &tree(&writable)),
    )
    .unwrap();
    let checked = launch(&fixture.policy)
        .args(["--best-effort", "--check", "--", "/bin/sh"])
        .output()
        .unwrap();
    let report: Value = serde_json::from_slice(&checked.stdout).unwrap();
    assert!(checked.status.success(), "{report}");
    assert!(
        !report["handled_access"]
            .as_array()
            .unwrap()
            .contains(&"execute".into())
    );

    let output = launch(&fixture.policy)
        .args([
            "--best-effort",
            "--",
            "/bin/sh",
            "-c",
            "echo TARGET_STARTED",
        ])
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(output.stdout, b"TARGET_STARTED\n");
}

#[test]
fn successful_check_only_writes_its_report() {
    if !kernel_tests_enabled() {
        return;
    }
    let fixture = Fixture::new();
    let policy = fixture.root.join("check.cedar");
    let result_file = fixture.root.join("check.json");
    let marker = fixture.root.join("read-write/marker");
    fs::write(
        &policy,
        statement("permit", READ, "when", &tree(Path::new("/usr")))
            + &statement(
                "permit",
                READ_WRITE,
                "when",
                &tree(&fixture.root.join("read-write")),
            )
            + &statement("permit", READ_WRITE, "when", &file(Path::new("/dev/null"))),
    )
    .unwrap();
    let status = launch(&policy)
        .args([
            "--check",
            "--",
            "/bin/sh",
            "-c",
            "echo yes > \"$1\"",
            "probe",
        ])
        .arg(&marker)
        .stdout(File::create(&result_file).unwrap())
        .status()
        .unwrap();
    let report: Value = serde_json::from_slice(&fs::read(result_file).unwrap()).unwrap();
    assert!(status.success(), "{report}");
    assert_eq!(report["installation"], "installed");
    let null_grant = report["projected"]
        .as_array()
        .unwrap()
        .iter()
        .find(|rule| rule["path"] == "/dev/null")
        .unwrap();
    let expected = if report["kernel_abi"].as_i64().unwrap() >= 5 {
        serde_json::json!(["read_file", "write_file", "ioctl_dev"])
    } else {
        serde_json::json!(["read_file", "write_file"])
    };
    assert_eq!(null_grant["access"], expected);
    assert!(!marker.exists());
}

fn with_status_pipe(policy: &Path) -> Command {
    // The harness captures the status pipe as its stdout. The target sees a
    // different channel for both its ordinary output and stderr.
    let mut command = Command::new("/bin/sh");
    command
        .args([
            "-c",
            "exec 9>&1 1>&2; exec \"$@\"",
            "pipe",
            CLI,
            "landlock",
            "--status-fd",
            "9",
            "--policy",
        ])
        .arg(policy)
        .stdin(Stdio::null());
    command
}

#[test]
fn launch_rejects_a_status_pipe_shared_with_the_target() {
    let fixture = Fixture::new();
    let output = Command::new("/bin/sh")
        .args([
            "-c",
            "exec 9>&1; exec \"$@\"",
            "pipe",
            CLI,
            "landlock",
            "--status-fd",
            "9",
            "--policy",
        ])
        .arg(&fixture.policy)
        .args(["--", "/bin/sh", "-c", "echo TARGET_STARTED"])
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert!(!output.status.success());
    assert!(output.stdout.is_empty());
    assert!(
        String::from_utf8_lossy(&output.stderr).contains("status FD must not alias standard I/O")
    );
}

#[test]
fn launch_reports_installation_without_passing_status_fd_to_target() {
    if !kernel_tests_enabled() {
        return;
    }
    let fixture = Fixture::new();
    let output = with_status_pipe(&fixture.policy)
        .args(["--", PYTHON, "-I", "-c", "import errno, os\ntry: os.fstat(9)\nexcept OSError as error: assert error.errno == errno.EBADF\nelse: raise AssertionError('status fd survived exec')\nprint('TARGET_STARTED')"])
        .output().unwrap();
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{report}\n{stderr}");
    assert!(stderr.contains("TARGET_STARTED"));
    assert_eq!(report["operation"], "launch");
    assert_eq!(report["decision"], "allow");
    assert_eq!(report["installation"], "installed");
    assert!(report["error"].is_null());
}

#[test]
#[ignore = "requires root to launch Landlock under a different UID"]
fn launch_reports_to_a_cross_uid_supervisor() {
    // The alternate UID may be unable to traverse the build tree or TMPDIR.
    let scratch = tempfile::tempdir_in("/tmp").unwrap();
    let cli = scratch.path().join("agent-sec-cli");
    fs::copy(CLI, &cli).unwrap();
    fs::set_permissions(&cli, fs::Permissions::from_mode(0o755)).unwrap();
    let policy = scratch.path().join("status.cedar");
    let denied = scratch.path().join("denied");
    fs::write(
        &policy,
        statement("permit", READ, "when", &tree(Path::new("/usr"))),
    )
    .unwrap();
    fs::write(&denied, "readable before confinement").unwrap();
    for file in [&policy, &denied] {
        fs::set_permissions(file, fs::Permissions::from_mode(0o644)).unwrap();
    }
    fs::set_permissions(scratch.path(), fs::Permissions::from_mode(0o755)).unwrap();
    let output = Command::new(PYTHON)
        .args(["-I", "-c", CROSS_UID_STATUS_PIPE])
        .arg(cli)
        .arg(policy)
        .arg(denied)
        .current_dir(scratch.path())
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{stderr}");
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(report["operation"], "launch");
    assert_eq!(report["decision"], "allow");
    assert_eq!(report["installation"], "installed");
    assert!(report["error"].is_null());
}

const CROSS_UID_STATUS_PIPE: &str = r"
import fcntl
import os
import subprocess
import sys

cli, policy, denied = sys.argv[1:]
read_fd, write_fd = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
os.set_blocking(read_fd, True)
os.fchmod(write_fd, 0o600)
assert os.fstat(write_fd).st_uid == os.geteuid() == 0
flags = fcntl.fcntl(write_fd, fcntl.F_GETFL)
assert flags & os.O_NONBLOCK

# Force the launcher to tolerate backpressure without changing shared flags.
prefill = b'x' * fcntl.fcntl(write_fd, fcntl.F_GETPIPE_SZ)
assert os.write(write_fd, prefill) == len(prefill)

target = '''
import errno
import os
import sys

assert os.geteuid() == 65534
try:
    os.fstat(int(sys.argv[1]))
except OSError as error:
    assert error.errno == errno.EBADF
else:
    raise AssertionError('status fd survived exec')
try:
    open(sys.argv[2]).close()
except PermissionError:
    pass
else:
    raise AssertionError('Landlock did not deny file access')
print('TARGET_STARTED')
'''
with subprocess.Popen(
    [cli, 'landlock', '--policy', policy, '--status-fd', str(write_fd), '--',
     sys.executable, '-I', '-c', target, str(write_fd), denied],
    user=65534, group=65534, extra_groups=[],
    pass_fds=(write_fd,), stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
) as child, os.fdopen(read_fd, 'rb') as status:
    try:
        child.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass
    assert status.read(len(prefill)) == prefill
    try:
        stdout, stderr = child.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        child.kill()
        raise
    assert child.returncode == 0, stderr.decode()
    assert stdout == b'TARGET_STARTED\n', stdout
    assert fcntl.fcntl(write_fd, fcntl.F_GETFL) == flags
    os.close(write_fd)
    sys.stdout.buffer.write(status.read())
";

#[test]
fn missing_target_identifies_the_program_without_echoing_arguments() {
    let output = launch(Path::new("unused"))
        .args(["--", "/missing/asc-not-installed", "private-argument"])
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(!output.status.success());
    assert!(stderr.contains("[Landlock] Cannot start /missing/asc-not-installed"));
    assert!(!stderr.contains("private-argument"));
}

#[test]
fn exec_hint_only_names_a_forbid_that_matches_the_target() {
    if !kernel_tests_enabled() {
        return;
    }
    let fixture = Fixture::new();
    let target = fs::canonicalize("/bin/true").unwrap();
    let excluded = statement("forbid", EXEC, "unless", &file(&target));
    let unrelated = format!("@message(\"Other programs only.\")\n{excluded}");
    for (policy, expected) in [
        (unrelated.clone(), "No effective file.exec grant"),
        (
            unrelated + &statement("forbid", EXEC, "when", &tree(target.parent().unwrap())),
            "Cedar explicitly forbids file.exec.",
        ),
    ] {
        fs::write(&fixture.policy, policy).unwrap();
        let output = with_status_pipe(&fixture.policy)
            .arg("--")
            .arg(&target)
            .output()
            .unwrap();
        assert!(!output.status.success());
        let report: Value = serde_json::Deserializer::from_slice(&output.stdout)
            .into_iter()
            .last()
            .unwrap()
            .unwrap();
        let message = report["error"]["message"].as_str().unwrap();
        assert!(message.contains(expected), "{message}");
        assert!(!message.contains("Other programs only."));
        assert!(String::from_utf8_lossy(&output.stderr).contains(message));
    }
}

#[test]
fn permitted_script_does_not_blame_a_denied_interpreter_on_the_script() {
    if !kernel_tests_enabled() {
        return;
    }
    let fixture = Fixture::new();
    let script = fixture.root.join("script");
    fs::write(&script, "#!/bin/sh\nexit 0\n").unwrap();
    fs::set_permissions(&script, fs::Permissions::from_mode(0o755)).unwrap();
    let policy = statement("permit", READ, "when", &tree(Path::new("/")))
        + &statement("permit", EXEC, "when", &file(&script));
    fs::write(&fixture.policy, policy).unwrap();
    let output = launch(&fixture.policy)
        .arg("--")
        .arg(&script)
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(!output.status.success());
    assert!(stderr.contains("interpreter"), "{stderr}");
    assert!(!stderr.contains("file.exec"), "{stderr}");
}

#[test]
fn status_pipe_distinguishes_exec_failure_after_installation() {
    if !kernel_tests_enabled() {
        return;
    }
    let fixture = Fixture::new();
    let executable = fixture.root.join("read-only/exec-error");
    fs::write(
        &executable,
        "#!/nonexistent/asc-landlock-test-interpreter\n",
    )
    .unwrap();
    fs::set_permissions(&executable, fs::Permissions::from_mode(0o755)).unwrap();
    let output = with_status_pipe(&fixture.policy)
        .arg("--")
        .arg(executable)
        .output()
        .unwrap();
    let reports = serde_json::Deserializer::from_slice(&output.stdout)
        .into_iter::<Value>()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    assert!(!output.status.success());
    assert_eq!(reports.len(), 2);
    assert_eq!(reports[0]["decision"], "allow");
    assert_eq!(reports[1]["decision"], "reject");
    assert_eq!(reports[1]["error"]["stage"], "exec");
    let message = reports[1]["error"]["message"].as_str().unwrap();
    assert!(message.contains("exec-error"));
    assert!(message.contains("interpreter"));
    assert!(!message.contains("forbids"));
    assert!(String::from_utf8_lossy(&output.stderr).contains(message));
    assert_eq!(reports[1]["installation"], "installed");
}

#[test]
fn installation_failure_is_distinct_from_cedar_projection() {
    if !kernel_tests_enabled() {
        return;
    }
    let fixture = Fixture::new();
    let output = Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            "reports::installation_failure_fixture",
            "--nocapture",
            "--ignored",
        ])
        .env("ASC_TEST_LANDLOCK_INSTALLATION_POLICY", &fixture.policy)
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    let stdout = String::from_utf8_lossy(&output.stdout);
    let json = stdout.lines().find(|line| line.starts_with('{')).unwrap();
    let report: Value = serde_json::from_str(json).unwrap();
    assert_eq!(report["mode"], "best_effort");
    assert_eq!(report["decision"], "reject");
    assert_eq!(report["installation"], "failed");
    assert_eq!(report["error"]["stage"], "installation");
    assert!(!report["projected"].as_array().unwrap().is_empty());
    assert!(!stdout.contains("TARGET_STARTED"));
}

#[test]
#[ignore = "subprocess fixture invoked by the installation failure test"]
fn installation_failure_fixture() {
    let filter = SeccompFilter::new(
        BTreeMap::from([(libc::SYS_landlock_restrict_self, vec![])]),
        SeccompAction::Allow,
        SeccompAction::Errno(u32::try_from(libc::EPERM).unwrap()),
        std::env::consts::ARCH.try_into().unwrap(),
    )
    .unwrap();
    let program: BpfProgram = filter.try_into().unwrap();
    seccompiler::apply_filter(&program).unwrap();
    let policy = std::env::var_os("ASC_TEST_LANDLOCK_INSTALLATION_POLICY").unwrap();
    let error = Command::new(CLI)
        .args(["landlock", "--policy"])
        .arg(policy)
        .args([
            "--check",
            "--best-effort",
            "--",
            "/bin/sh",
            "-c",
            "echo TARGET_STARTED",
        ])
        .exec();
    panic!("cannot run launcher fixture: {error}");
}
