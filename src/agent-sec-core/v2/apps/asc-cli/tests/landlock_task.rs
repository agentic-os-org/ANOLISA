//! Exercises the standalone Landlock launcher and its file access restrictions.

#![cfg(target_os = "linux")]

#[path = "landlock_task/descriptor_failures.rs"]
mod descriptor_failures;
#[path = "landlock_task/probe.rs"]
mod probe;
#[path = "landlock_task/reports.rs"]
mod reports;

use std::fs::{self, File};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

const CLI: &str = env!("CARGO_BIN_EXE_agent-sec-cli");
const PYTHON: &str = "/usr/bin/python3";
const READ: &str = r#"action == SecCore::Action::"file.read""#;
const EXEC: &str = r#"action == SecCore::Action::"file.exec""#;
const WRITE: &str = r#"action == SecCore::Action::"file.write""#;
const READ_WRITE: &str =
    r#"action in [SecCore::Action::"file.read", SecCore::Action::"file.write"]"#;

fn tree(path: &Path) -> String {
    let path = path.to_string_lossy();
    let prefix = path.trim_end_matches('/');
    format!("(resource.path == \"{path}\" || resource.path like \"{prefix}/*\")")
}

fn file(path: &Path) -> String {
    format!("resource.path == \"{}\"", path.display())
}

fn statement(effect: &str, action: &str, clause: &str, condition: &str) -> String {
    format!(
        "{effect}(principal, {action}, resource is SecCore::File) {clause} {{ {condition} }};\n"
    )
}

fn launch(policy: &Path) -> Command {
    let mut cli = Command::new(CLI);
    cli.arg("landlock").arg("--policy").arg(policy);
    cli.stdin(Stdio::null());
    cli
}

fn verify_rejection(cli: &mut Command, expected: &str) {
    let output = cli
        .args(["--", "/bin/sh", "-c", "echo TARGET_STARTED"])
        .output()
        .unwrap();
    assert!(!output.status.success());
    assert!(output.stdout.is_empty());
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains(expected), "expected {expected}: {stderr}");
}

fn verify_projection_warning(cli: &mut Command, expected: &str) {
    let output = cli
        .args(["--", "/bin/sh", "-c", "echo TARGET_STARTED"])
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{stderr}");
    assert_eq!(output.stdout, b"TARGET_STARTED\n");
    assert!(stderr.contains(expected), "expected {expected}: {stderr}");
}

#[test]
fn rejects_unrepresentable_policies_before_start() {
    let tmp = tempfile::tempdir().unwrap();
    let policy = tmp.path().join("task.cedar");
    fs::write(
        &policy,
        r#"forbid(principal, action == SecCore::Action::"network.use", resource);"#,
    )
    .unwrap();
    verify_rejection(&mut launch(&policy), "no applicable Landlock file rules");
    verify_rejection(
        launch(&policy).arg("--best-effort"),
        "no applicable Landlock file rules",
    );

    let permit = statement("permit", READ, "when", &tree(Path::new("/usr")));
    for (action, condition, diagnostic) in [
        (
            WRITE,
            r#"context.input.operation == SecCore::WriteOperation::"rename""#,
            "unsupported file operation projection",
        ),
        (
            READ,
            "resource.path like \"/work/*\"",
            "expected a literal file path",
        ),
    ] {
        let restriction = statement("forbid", action, "when", condition);
        fs::write(&policy, format!("{permit}@id(\"deny\")\n{restriction}")).unwrap();
        verify_rejection(
            &mut launch(&policy),
            &format!("Cedar statement deny: skipped restriction: {diagnostic}"),
        );
    }
}

#[test]
fn reports_unenforceable_write_restrictions_and_launches() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let fixture = Fixture::new();
    let victim = fixture.root.join("files/denied");
    let policy = fixture.root.join("unsafe-write.cedar");
    let permit = statement("permit", READ, "when", &tree(Path::new("/usr")));
    let approval = r#"@advice("{\"verdict\":\"escalate\",\"message\":\"Confirm writes\"}")"#;
    for restriction in [
        statement("forbid", WRITE, "when", &file(&victim)),
        statement("forbid", WRITE, "unless", &tree(&fixture.root)),
        format!(
            "{approval}\n{}",
            statement("permit", WRITE, "when", &file(&victim))
        ),
        statement(
            "forbid",
            WRITE,
            "when",
            r#"context.input.operation == SecCore::WriteOperation::"setattr""#,
        ),
    ] {
        let expected = if restriction.contains("WriteOperation") {
            "unsupported file operation"
        } else {
            "skipped setattr restriction"
        };
        fs::write(&policy, format!("{permit}{restriction}")).unwrap();
        verify_rejection(&mut launch(&policy), expected);
        verify_projection_warning(launch(&policy).arg("--best-effort"), expected);
    }
}

fn exclusion_policy(root: &Path, private: &str, is_tree: bool) -> String {
    let private = root.join(private);
    let condition = if is_tree {
        tree(&private)
    } else {
        file(&private)
    };
    statement("permit", READ, "when", &tree(Path::new("/usr")))
        + &statement("permit", READ_WRITE, "when", &tree(root))
        + &statement("forbid", READ, "when", &condition)
}

#[test]
fn warns_about_aliases_for_separate_allow_roots() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let policy = root.join("exclusion.cedar");
    fs::create_dir(root.join("public")).unwrap();
    fs::write(
        &policy,
        statement("permit", READ, "when", &tree(Path::new("/usr")))
            + &statement("permit", READ, "when", &tree(&root.join("public")))
            + &statement("forbid", READ, "when", &tree(&root.join("private"))),
    )
    .unwrap();
    verify_projection_warning(
        launch(&policy).arg("--best-effort"),
        "access through filesystem aliases is not ruled out",
    );
    verify_rejection(
        &mut launch(&policy),
        "access through filesystem aliases is not ruled out",
    );
}

#[test]
fn reports_read_exclusions_across_changes_in_the_hierarchy() {
    use rustix::fs::{CWD, RenameFlags, renameat_with};

    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let policy = root.join("exclusion.cedar");
    let public = root.join("public");
    let private = root.join("private");

    fs::write(&public, "file fixture").unwrap();
    fs::write(&policy, exclusion_policy(root, "private", false)).unwrap();
    let diagnostic = "not enforced; retained grant at";
    verify_rejection(&mut launch(&policy), diagnostic);
    verify_projection_warning(launch(&policy).arg("--best-effort"), diagnostic);
    fs::hard_link(&public, &private).unwrap();
    verify_projection_warning(launch(&policy).arg("--best-effort"), diagnostic);
    fs::remove_file(&private).unwrap();
    fs::rename(&public, &private).unwrap();
    verify_projection_warning(launch(&policy).arg("--best-effort"), diagnostic);

    fs::remove_file(&private).unwrap();
    fs::create_dir(&public).unwrap();
    fs::create_dir(&private).unwrap();
    fs::write(public.join("marker"), "public layout").unwrap();
    fs::write(&policy, exclusion_policy(root, "private", true)).unwrap();
    verify_projection_warning(launch(&policy).arg("--best-effort"), diagnostic);
    renameat_with(CWD, &public, CWD, &private, RenameFlags::EXCHANGE).unwrap();
    assert!(private.join("marker").is_file());
    verify_projection_warning(launch(&policy).arg("--best-effort"), diagnostic);
}

#[test]
#[ignore = "requires CAP_SYS_ADMIN to create an isolated bind-mount fixture"]
fn reports_path_exclusions_with_bind_mount_alias() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let policy = root.join("exclusion.cedar");
    let public = root.join("public");
    let private = root.join("private");
    fs::create_dir(&public).unwrap();
    fs::create_dir(&private).unwrap();
    fs::write(
        &policy,
        statement("permit", READ, "when", &tree(Path::new("/usr")))
            + &statement("permit", READ, "when", &tree(&public))
            + &statement("forbid", READ, "when", &tree(&private)),
    )
    .unwrap();

    let mut wrapped = Command::new("unshare");
    wrapped
        .args([
            "--mount",
            "--",
            "/bin/sh",
            "-ec",
            r#"
mount --bind -- "$1" "$2"
test "$(stat -c '%d:%i' -- "$1")" = "$(stat -c '%d:%i' -- "$2")"
shift 2
exec "$@"
"#,
            "mount-fixture",
        ])
        .arg(public)
        .arg(private)
        .arg(CLI)
        .args(["landlock", "--policy"])
        .arg(policy)
        .arg("--best-effort")
        .stdin(Stdio::null());
    verify_projection_warning(
        &mut wrapped,
        "access through filesystem aliases is not ruled out",
    );
}

#[test]
fn launcher_accepts_only_policy_as_permission_input() {
    for flag in ["--runtime-read", "--from-scope", "--file-only"] {
        verify_rejection(
            launch(Path::new("task.cedar")).arg(flag),
            &format!("unexpected argument '{flag}'"),
        );
    }
}

#[test]
fn rejects_non_cedar_policy_before_start() {
    let temp = tempfile::tempdir().unwrap();
    let policy = temp.path().join("policy.toml");
    fs::write(
        &policy,
        "abi = 3\n[[ruleset]]\nhandled_access_fs = [\"abi.all\"]\n",
    )
    .unwrap();
    verify_rejection(&mut launch(&policy), "invalid Cedar syntax");
}

#[test]
fn file_projection_preserves_file_restrictions_and_checks_launch_subject() {
    let tmp = tempfile::tempdir().unwrap();
    let policy = tmp.path().join("task.cedar");
    fs::write(
        &policy,
        statement(
            "forbid",
            READ,
            "when",
            r#"principal has agentType && principal.agentType == "cosh" && resource.path == "/secret""#,
        ),
    )
    .unwrap();
    verify_rejection(&mut launch(&policy), "cannot verify agentType");
    fs::write(
        &policy,
        statement("forbid", READ, "when", r#"resource.path like "/secret/*""#),
    )
    .unwrap();
    verify_rejection(&mut launch(&policy), "expected a literal file path");
}

#[test]
fn kernel_projects_explicit_file_grants_from_mixed_cedar() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path().join("work");
    for directory in ["secret", "config", "out"] {
        fs::create_dir_all(root.join(directory)).unwrap();
        fs::write(root.join(directory).join("entry"), "initial").unwrap();
    }
    let previous = root.join("previous.zip");
    fs::write(&previous, "initial").unwrap();

    let mut cedar = statement("permit", READ, "when", &tree(Path::new("/usr")));
    cedar.push_str(&statement(
        "permit",
        READ_WRITE,
        "when",
        &tree(&root.join("out")),
    ));
    cedar.push_str(&statement(
        "permit",
        READ,
        "when",
        &tree(&root.join("config")),
    ));
    cedar.push_str(&statement("permit", READ_WRITE, "when", &file(&previous)));
    cedar.push_str(
        r#"
@id("network")
@advice("{\"verdict\":\"escalate\",\"message\":\"Confirm networking\"}")
permit(principal, action == SecCore::Action::"network.use", resource == SecCore::Network::"all");
"#,
    );
    let policy = tmp.path().join("task.cedar");
    fs::write(&policy, cedar).unwrap();

    let output = launch(&policy)
        .args([
            PYTHON,
            "-I",
            "-c",
            r#"
import sys
from pathlib import Path
root = Path(sys.argv[1])

def denied(action):
    try:
        action()
    except PermissionError:
        return
    raise AssertionError("unexpected permission")

assert (root / "config/entry").read_text() == "initial"
denied(lambda: (root / "config/entry").write_text("changed"))
denied(lambda: (root / "config/entry").unlink())
denied(lambda: list((root / "secret").iterdir()))
denied(lambda: (root / "secret/entry").read_text())
denied(lambda: (root / "secret/entry").write_text("changed"))
denied(lambda: (root / "secret").rename(root / "out/moved"))
(root / "previous.zip").write_text("updated")
denied(lambda: (root / "previous.zip").unlink())
denied(lambda: (root / "previous.zip").rename(root / "removed.zip"))
(root / "out/new").write_text("allowed")
"#,
        ])
        .arg(root)
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{stderr}");
    assert!(stderr.contains("Cedar statement network: skipped non-file action"));
}

#[test]
fn best_effort_applies_remaining_grants_when_cedar_is_partially_representable() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    for directory in ["out", "config", "releases", "credentials"] {
        fs::create_dir(root.join(directory)).unwrap();
        fs::write(root.join(directory).join("entry"), "initial").unwrap();
    }
    let policy = root.join("task.cedar");
    let path = |name| root.join(name).display().to_string();
    let (out, config, releases) = (path("out"), path("config"), path("releases"));
    let cedar = statement("permit", READ, "when", &tree(Path::new("/")))
        + &statement(
            "permit",
            WRITE,
            "when",
            &format!(
                r#"resource.path == "{out}" || resource.path like "{out}/*" ||
                   resource.path == "{config}" || resource.path like "{config}/*" ||
                   resource.path == "{releases}" || resource.path like "{releases}/*""#,
            ),
        )
        + "@id(\"6\")\n"
        + &statement(
            "forbid",
            WRITE,
            "when",
            &format!(
                r#"{} && context.input.operation == SecCore::WriteOperation::"delete""#,
                file(&root.join("releases/entry")),
            ),
        )
        + "@id(\"9\")\n"
        + &statement("forbid", READ, "when", &tree(&root.join("credentials")))
        + r#"@id("12")
@advice("{\"verdict\":\"escalate\",\"message\":\"Confirm config writes\"}")
"# + &statement("permit", WRITE, "when", &tree(&root.join("config")));
    fs::write(&policy, cedar).unwrap();

    verify_rejection(&mut launch(&policy), "not enforced; retained grant at /");
    let output = launch(&policy)
        .arg("--best-effort")
        .args([
            PYTHON,
            "-I",
            "-c",
            r#"
import sys
from pathlib import Path

def denied(action):
    try:
        action()
    except PermissionError:
        return
    raise AssertionError("unexpected permission")

root = Path(sys.argv[1])
assert (root / 'credentials/entry').read_text() == 'initial'
denied(lambda: (root / 'config/entry').write_text('changed'))
denied(lambda: (root / 'releases/entry').unlink())
denied(lambda: (root / 'releases/entry').rename(root / 'releases/replacement'))
(root / 'releases/new').write_text('allowed')
(root / 'out/new').write_text('allowed')
"#,
        ])
        .arg(root)
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{stderr}");
    assert!(
        stderr.contains("Cedar statement 6: withheld remove grant"),
        "{stderr}"
    );
    assert!(
        stderr.contains("not enforced; retained grant at /"),
        "{stderr}"
    );
    assert!(
        stderr.contains("Cedar statement 12: runtime advice unavailable"),
        "{stderr}"
    );
}

struct Fixture {
    _temp: tempfile::TempDir,
    root: PathBuf,
    policy: PathBuf,
}

impl Fixture {
    fn new() -> Self {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap();
        for dir in [
            "read-only",
            "read-write",
            "write-only",
            "denied",
            "files",
            "otherwise-denied",
        ] {
            fs::create_dir(root.join(dir)).unwrap();
            fs::write(root.join(dir).join("entry"), "initial").unwrap();
        }
        for path in ["read-only", "read-write", "denied"] {
            fs::write(root.join("files").join(path), "initial").unwrap();
        }

        let mut cedar = statement("permit", READ, "when", &tree(Path::new("/usr")));
        cedar.push_str(&statement(
            "permit",
            WRITE,
            "when",
            &tree(&root.join("write-only")),
        ));
        for (name, action) in [("read-only", READ), ("read-write", READ_WRITE)] {
            cedar.push_str(&statement(
                "permit",
                action,
                "when",
                &tree(&root.join(name)),
            ));
            cedar.push_str(&statement(
                "permit",
                action,
                "when",
                &file(&root.join("files").join(name)),
            ));
        }
        let policy = root.join("task.json");
        fs::write(
            &policy,
            serde_json::json!({
                "language": "cedar",
                "content": {
                    "schema": asc_policy_cedar::schema::embedded_reference(),
                    "text": cedar
                }
            })
            .to_string(),
        )
        .unwrap();
        Self {
            _temp: temp,
            root,
            policy,
        }
    }
}

const FILESYSTEM_PROBE: &str = r"
import errno
import os
import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1])
ro = root / 'read-only'
rw = root / 'read-write'
deny = root / 'denied'
files = root / 'files'

def denied(operation):
    try:
        operation()
    except OSError as error:
        assert error.errno in (errno.EACCES, errno.EPERM), error
    else:
        raise AssertionError('protected operation succeeded')

assert sorted(os.listdir(ro)) == ['entry']
assert (ro / 'entry').read_text() == 'initial'
denied(lambda: (ro / 'entry').write_text('unexpected'))
denied(lambda: os.truncate(ro / 'entry', 0))
denied(lambda: (ro / 'entry').unlink())
denied(lambda: (ro / 'entry').rename(ro / 'renamed'))
denied(lambda: (ro / 'new').touch())
denied(lambda: ro.rename(root / 'relocated'))

assert (rw / 'entry').read_text() == 'initial'
(rw / 'entry').write_text('updated')
os.truncate(rw / 'entry', 3)
(rw / 'entry').rename(rw / 'moved')
assert (rw / 'moved').read_text() == 'upd'
(rw / 'moved').unlink()
(rw / 'new').mkdir()
(rw / 'new' / 'child').write_text('allowed')

wo = root / 'write-only'
(wo / 'created').write_text('write-only')
denied(lambda: os.listdir(wo))
denied(lambda: (wo / 'created').read_text())

for path in (deny, root / 'otherwise-denied'):
    denied(lambda: os.listdir(path))
    denied(lambda: (path / 'entry').read_text())
    denied(lambda: os.truncate(path / 'entry', 0))
    denied(lambda: (path / 'entry').unlink())
    denied(lambda: (path / 'new').touch())

assert (files / 'read-only').read_text() == 'initial'
denied(lambda: (files / 'read-only').write_text('unexpected'))
denied(lambda: os.truncate(files / 'read-only', 0))
denied(lambda: (files / 'read-only').rename(files / 'renamed'))
(files / 'read-write').write_text('updated')
os.truncate(files / 'read-write', 3)
assert (files / 'read-write').read_text() == 'upd'
denied(lambda: (files / 'read-write').unlink())
denied(lambda: (files / 'denied').read_text())
denied(lambda: (files / 'denied').write_text('unexpected'))
denied(lambda: os.truncate(files / 'denied', 0))
denied(lambda: (files / 'other').touch())

child = '''
import sys
from pathlib import Path
root = Path(sys.argv[1])
assert (root / 'read-only/entry').read_text() == 'initial'
(root / 'read-write/from-child').write_text('child')
for name in ('denied/entry', 'files/denied'):
    for operation in (Path.read_text, lambda path: path.write_text('unexpected')):
        try:
            operation(root / name)
        except PermissionError:
            pass
        else:
            raise AssertionError(name)
'''
subprocess.run([sys.executable, '-I', '-c', child, str(root)], check=True)
";

#[test]
fn kernel_enforces_cedar_on_files_and_descendants() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let fixture = Fixture::new();
    let output = launch(&fixture.policy)
        .env("PATH", "/usr/bin:/bin")
        .args(["python3", "-I", "-c", FILESYSTEM_PROBE])
        .arg(&fixture.root)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        fs::read_to_string(fixture.root.join("read-write/from-child")).unwrap(),
        "child"
    );
}

#[test]
fn kernel_launcher_rejects_preopened_regular_stdio() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let fixture = Fixture::new();
    let secret = File::open(fixture.root.join("files/denied")).unwrap();
    verify_rejection(
        launch(&fixture.policy).arg("--best-effort").stdin(secret),
        "standard I/O must use",
    );
}

#[test]
fn kernel_launcher_drops_inherited_file_descriptors() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let fixture = Fixture::new();
    let output = Command::new("/bin/sh")
        .args(["-c", "exec 9< \"$1\"; shift; exec \"$@\"", "prepare"])
        .arg(fixture.root.join("files/denied"))
        .args([CLI, "landlock", "--policy"])
        .arg(&fixture.policy)
        .args([
            "--",
            PYTHON,
            "-I",
            "-c",
            "import errno, os\ntry: os.fstat(9)\nexcept OSError as error: assert error.errno == errno.EBADF\nelse: raise AssertionError('inherited fd')",
        ])
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
}

#[test]
fn kernel_launcher_rejects_missing_symlink_and_shared_inode_grants() {
    use std::os::unix::fs::symlink;

    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let fixture = Fixture::new();
    let target = fixture.root.join("files/denied");
    let link = fixture.root.join("alias");
    let policy = fixture.root.join("alias.cedar");
    fs::write(&policy, statement("permit", READ, "when", &file(&link))).unwrap();
    verify_rejection(&mut launch(&policy), "cannot pin Landlock path");
    verify_rejection(
        launch(&policy).arg("--best-effort"),
        "cannot pin Landlock path",
    );
    symlink(&target, &link).unwrap();
    verify_rejection(&mut launch(&policy), "cannot pin Landlock path");
    fs::remove_file(&link).unwrap();
    fs::hard_link(&target, &link).unwrap();
    verify_rejection(
        launch(&policy).arg("--best-effort"),
        "multiply linked file grant",
    );
}

#[test]
fn default_policy_launches_system_programs_but_denies_temporary_copies() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let tmp = tempfile::tempdir_in("/tmp").unwrap();
    let policy = tmp.path().join("default.cedar");
    let default = Command::new(CLI)
        .args(["policy", "default"])
        .output()
        .unwrap();
    assert!(default.status.success());
    fs::write(&policy, default.stdout).unwrap();

    let program = Path::new("/usr/bin/true");
    let run = |path: &Path| {
        launch(&policy)
            .args(["--best-effort", "--"])
            .arg(path)
            .env("LC_ALL", "C")
            .output()
            .unwrap()
    };
    let allowed = run(program);
    assert!(allowed.status.success(), "{allowed:?}");

    // The same executable in a readable, writable directory must stay blocked.
    let copy = tmp.path().join("true");
    fs::copy(program, &copy).unwrap();
    assert!(Command::new(&copy).status().unwrap().success());
    let denied = run(&copy);
    assert_eq!(denied.status.code(), Some(1), "{denied:?}");
    assert!(String::from_utf8_lossy(&denied.stderr).contains("Permission denied"));
}

#[test]
fn cedar_exec_grants_apply_to_the_target_and_descendants() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let fixture = Fixture::new();
    let binary = Path::new("/bin/true");
    let allowed = fixture.root.join("allowed-exec");
    let blocked = fixture.root.join("blocked-exec");
    let script = fixture.root.join("interpreter-input.sh");
    fs::copy(binary, &allowed).unwrap();
    fs::copy(binary, &blocked).unwrap();
    fs::write(&script, "#!/bin/sh\nexit 37\n").unwrap();
    let python = fs::canonicalize(PYTHON).unwrap();
    let shell = fs::canonicalize("/bin/sh").unwrap();
    let mut policy = statement("permit", READ, "when", &tree(Path::new("/")));
    policy.push_str(&statement("permit", EXEC, "when", &file(&allowed)));
    for executable in [&python, &shell] {
        policy.push_str(&statement(
            "permit",
            EXEC,
            "when",
            &tree(executable.parent().unwrap()),
        ));
    }
    for runtime in ["/lib", "/lib64", "/usr/lib", "/usr/lib64"] {
        if let Ok(runtime) = fs::canonicalize(runtime) {
            policy.push_str(&statement("permit", EXEC, "when", &tree(&runtime)));
        }
    }
    fs::write(&fixture.policy, &policy).unwrap();

    let script_source = r#"
import errno, subprocess, sys
allowed, blocked, shell, script = sys.argv[1:]
assert subprocess.run([allowed]).returncode == 0
try:
    subprocess.run([blocked])
except PermissionError as error:
    assert error.errno == errno.EACCES
else:
    raise AssertionError("ungranted executable ran")
assert subprocess.run([shell, script]).returncode == 37
"#;
    let probe = Command::new(CLI)
        .args(["landlock", "--probe"])
        .output()
        .unwrap();
    let report: serde_json::Value = serde_json::from_slice(&probe.stdout).unwrap();
    assert!(probe.status.success(), "{report}");
    let abi = report["kernel_abi"].as_u64().unwrap();
    eprintln!("Landlock execution integration ABI {abi}");
    let modes: &[&[&str]] = if abi >= 3 {
        &[&[], &["--best-effort"]]
    } else {
        &[&["--best-effort"]]
    };
    for mode in modes {
        let direct = launch(&fixture.policy)
            .args(*mode)
            .arg("--")
            .arg(&blocked)
            .output()
            .unwrap();
        assert!(!direct.status.success());
        let stderr = String::from_utf8_lossy(&direct.stderr);
        assert!(stderr.contains("Permission denied"));
        assert!(stderr.contains("[Landlock] Cannot execute"));
        assert!(stderr.contains(blocked.to_str().unwrap()));
        assert!(stderr.contains("No effective file.exec grant"));
        let output = launch(&fixture.policy)
            .args(*mode)
            .args(["--", PYTHON, "-c", script_source])
            .args([&allowed, &blocked, &shell, &script])
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );

        fs::write(
            &fixture.policy,
            format!(
                "@message(\"Use the installed program.\")\n{}",
                statement("forbid", EXEC, "when", &file(&blocked))
            ),
        )
        .unwrap();
        let denied = launch(&fixture.policy)
            .args(*mode)
            .arg("--")
            .arg(&blocked)
            .output()
            .unwrap();
        assert!(!denied.status.success());
        let stderr = String::from_utf8_lossy(&denied.stderr);
        assert!(stderr.contains("Permission denied"));
        assert!(stderr.contains("Cedar explicitly forbids file.exec. Use the installed program."));
        fs::write(&fixture.policy, &policy).unwrap();
    }
}
