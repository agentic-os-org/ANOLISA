//! Real isolation checks; dedicated Linux CI must enable ASC_SANDBOX_INTEGRATION.
#![cfg(target_os = "linux")]

use asc_sandbox_types::{BackendStatus, ExecutionSpec, PathFact};
use linux_sandbox::path::AbsolutePathBuf;
use linux_sandbox::policy::{
    FileSystemAccessMode, FileSystemPath, FileSystemSandboxEntry, FileSystemSandboxPolicy,
    FileSystemSpecialPath,
};
use std::fs::File;
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::Path;
use std::process::{Command, Output, Stdio};

fn enabled() -> bool {
    std::env::var_os("ASC_SANDBOX_INTEGRATION").is_some()
}

fn run_json_policy(
    work: &Path,
    full_read: bool,
    paths: &[(&Path, FileSystemAccessMode)],
    shell: &str,
) -> Output {
    run_json_policy_with_launcher(work, full_read, paths, shell, |sandbox| {
        Command::new(sandbox)
    })
}

fn run_json_policy_with_launcher(
    work: &Path,
    full_read: bool,
    paths: &[(&Path, FileSystemAccessMode)],
    shell: &str,
    launch: impl FnOnce(&Path) -> Command,
) -> Output {
    // The root suite cannot traverse the runner's checkout inside the user namespace.
    let executable_dir = tempfile::tempdir().unwrap();
    let sandbox = executable_dir.path().join("linux-sandbox");
    // A separate process keeps the writable executable fd out of concurrent test forks.
    let install = Command::new("install")
        .args(["-m", "0755", "--", env!("CARGO_BIN_EXE_linux-sandbox")])
        .arg(&sandbox)
        .output()
        .expect("start install for the test executable");
    assert!(install.status.success(), "{install:?}");
    let entry = |path: &Path, access| FileSystemSandboxEntry {
        path: FileSystemPath::Path {
            path: AbsolutePathBuf::try_from(path).unwrap(),
        },
        access,
    };
    let mut entries = vec![
        entry(work, FileSystemAccessMode::Write),
        entry(&sandbox, FileSystemAccessMode::Read),
    ];
    entries.extend(paths.iter().map(|&(path, access)| entry(path, access)));
    if full_read {
        entries.push(FileSystemSandboxEntry {
            path: FileSystemPath::Special {
                value: FileSystemSpecialPath::Root,
            },
            access: FileSystemAccessMode::Read,
        });
    }
    let policy = serde_json::to_string(&FileSystemSandboxPolicy::restricted(entries)).unwrap();
    launch(&sandbox)
        .current_dir(work)
        .arg("--sandbox-policy-cwd")
        .arg(work)
        .args([
            "--file-system-sandbox-policy",
            &policy,
            "--network-sandbox-policy",
            "\"restricted\"",
            "--",
            "/bin/sh",
            "-c",
            shell,
        ])
        .output()
        .unwrap()
}

#[test]
fn json_policy_rejects_missing_read_only_subpaths_without_creating_them() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let missing = work.path().join("missing");
    for full_read in [false, true] {
        let output = run_json_policy(
            work.path(),
            full_read,
            &[(&missing, FileSystemAccessMode::Read)],
            "printf started",
        );
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(!output.status.success(), "{output:?}");
        assert!(output.stdout.is_empty(), "{output:?}");
        assert!(
            stderr.contains("cannot resolve read-only subpath"),
            "{stderr}"
        );
        assert_eq!(
            missing.symlink_metadata().unwrap_err().kind(),
            std::io::ErrorKind::NotFound
        );
    }
}

#[test]
fn json_policy_enforces_canonical_read_through_direct_and_symlink_access() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let target = work.path().join("docs");
    let nested_write = target.join("output");
    let alias = work.path().join("alias");
    std::fs::create_dir_all(&nested_write).unwrap();
    std::fs::write(target.join("sample"), "original").unwrap();
    std::os::unix::fs::symlink("docs", &alias).unwrap();

    for full_read in [false, true] {
        let output = run_json_policy(
            work.path(),
            full_read,
            &[
                (&target, FileSystemAccessMode::Read),
                (&nested_write, FileSystemAccessMode::Write),
            ],
            "test \"$(cat docs/sample)\" = original && ! (printf updated >> docs/sample) && test \"$(cat alias/sample)\" = original && \
             ! (printf updated >> alias/sample) && \
             printf result > alias/output/result",
        );
        assert!(output.status.success(), "{output:?}");
        assert_eq!(
            std::fs::read_to_string(target.join("sample")).unwrap(),
            "original"
        );
        assert_eq!(std::fs::read_link(&alias).unwrap(), Path::new("docs"));
        assert_eq!(
            std::fs::read_to_string(nested_write.join("result")).unwrap(),
            "result"
        );
    }
}

#[test]
fn json_policy_rejects_writable_symlinks_before_starting_the_command() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let stable = tempfile::tempdir().unwrap();
    let alias = work.path().join("alias");
    let indirect = stable.path().join("indirect");
    std::fs::write(stable.path().join("sample"), "original").unwrap();
    std::os::unix::fs::symlink(stable.path(), &alias).unwrap();
    std::os::unix::fs::symlink(&alias, &indirect).unwrap();

    for path in [&alias, &alias.join("sample"), &indirect.join("sample")] {
        for (special_root, literal_root) in [(false, false), (true, false), (false, true)] {
            let mut paths = vec![(path.as_path(), FileSystemAccessMode::Read)];
            if literal_root {
                paths.push((Path::new("/"), FileSystemAccessMode::Read));
            }
            let output = run_json_policy(work.path(), special_root, &paths, "printf started");
            assert!(!output.status.success(), "{output:?}");
            assert!(output.stdout.is_empty(), "{output:?}");
            let stderr = String::from_utf8_lossy(&output.stderr);
            assert!(
                stderr.contains(&format!(
                    "read-only subpath {} crosses writable symlink {}",
                    path.display(),
                    alias.display()
                )),
                "{stderr}"
            );
        }
    }
}

#[test]
fn json_policy_accepts_a_read_alias_outside_writable_roots() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let data = tempfile::tempdir().unwrap();
    let stable = data.path().join("stable");
    let docs = work.path().join("docs");
    std::fs::create_dir(&docs).unwrap();
    std::fs::write(docs.join("sample"), "original").unwrap();
    std::os::unix::fs::symlink(&docs, &stable).unwrap();
    for full_read in [false, true] {
        let output = run_json_policy(
            work.path(),
            full_read,
            &[(&stable, FileSystemAccessMode::Read)],
            &format!(
                "test \"$(cat '{}/sample')\" = original && ! (printf updated >> docs/sample)",
                stable.display()
            ),
        );
        assert!(output.status.success(), "{output:?}");
    }
}

#[test]
fn json_policy_rejects_an_unrepresentable_read_only_mount_target() {
    use std::os::unix::ffi::OsStrExt;

    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let data = tempfile::tempdir().unwrap();
    let docs = work.path().join(std::ffi::OsStr::from_bytes(b"docs-\xff"));
    let stable = data.path().join("stable");
    std::fs::create_dir(&docs).unwrap();
    std::os::unix::fs::symlink(&docs, &stable).unwrap();
    let output = run_json_policy(
        work.path(),
        true,
        &[(&stable, FileSystemAccessMode::Read)],
        "printf started",
    );
    assert!(!output.status.success(), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    assert!(
        String::from_utf8_lossy(&output.stderr)
            .contains("read-only mount target is not valid UTF-8"),
        "{output:?}"
    );
}

#[test]
fn json_policy_keeps_existing_submounts_read_only() {
    if !enabled() || unsafe { libc::geteuid() } != 0 {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let docs = work.path().join("docs");
    let mounted = docs.join("mounted");
    std::fs::create_dir_all(&mounted).unwrap();
    let output = run_json_policy_with_launcher(
        work.path(),
        true,
        &[(&docs, FileSystemAccessMode::Read)],
        r#"test "$(cat docs/mounted/sample)" = original && ! (printf updated >> docs/mounted/sample)"#,
        |sandbox| {
            // The fixture mount disappears when the private mount namespace exits.
            let mut cmd = Command::new("unshare");
            cmd.args([
                "--mount",
                "--propagation",
                "private",
                "--",
                "/bin/sh",
                "-ec",
                r#"mount -t tmpfs tmpfs "$1"; printf original > "$1/sample"; shift; exec "$@""#,
                "sh",
            ])
            .arg(&mounted)
            .arg(sandbox);
            cmd
        },
    );
    assert!(output.status.success(), "{output:?}");
}

#[test]
fn json_policy_reports_a_noncanonical_writable_root_with_a_read_only_descendant() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let root = work.path().join("workspace");
    let read_only = root.join("docs");
    let alias = work.path().join("alias");
    std::fs::create_dir_all(&read_only).unwrap();
    std::os::unix::fs::symlink(&root, &alias).unwrap();

    let output = run_json_policy(
        &alias,
        true,
        &[(&read_only, FileSystemAccessMode::Read)],
        "printf started",
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(!output.status.success(), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    assert!(stderr.contains("to use its canonical path"), "{stderr}");
}

fn fact(path: &Path) -> PathFact {
    let canonical = path.canonicalize().unwrap();
    let metadata = canonical.metadata().unwrap();
    PathFact {
        path: path.to_str().unwrap().into(),
        canonical_path: canonical.to_str().unwrap().into(),
        is_directory: metadata.is_dir(),
        device: metadata.dev(),
        inode: metadata.ino(),
    }
}

fn spec(work: &Path, shell: &str) -> ExecutionSpec {
    let program = Path::new("/bin/sh").canonicalize().unwrap();
    serde_json::from_value(serde_json::json!({
        "version":1,
        "launch":{"program":"sh","resolved_program":program,"args":["-c",shell],"cwd":work,"env":{"PATH":"/usr/bin:/bin"}},
        "permissions":{"version":1,"filesystem":{"default":"deny","rules":[
            {"effect":"allow","path":"/","rights":["read"]},
            {"effect":"allow","path":work,"rights":["read","write"]}
        ]},"execution":{"deny_paths":[]},"network":{"mode":"off"}},
        "path_facts":[fact(Path::new("/")),fact(work),fact(&program)]
    })).unwrap()
}

fn run(spec: &ExecutionSpec) -> (Output, Vec<BackendStatus>) {
    run_with(spec, None, &[])
}

fn run_with(
    spec: &ExecutionSpec,
    stdin: Option<Stdio>,
    extra_fds: &[RawFd],
) -> (Output, Vec<BackendStatus>) {
    run_with_stdio(
        spec,
        [
            stdin.unwrap_or_else(Stdio::null),
            Stdio::piped(),
            Stdio::piped(),
        ],
        extra_fds,
        false,
        Default::default(),
    )
}

fn run_with_stdio(
    spec: &ExecutionSpec,
    [stdin, stdout, stderr]: [Stdio; 3],
    extra_fds: &[RawFd],
    preflight: bool,
    landlock: asc_sandbox_types::LandlockMode,
) -> (Output, Vec<BackendStatus>) {
    let mut input = tempfile::tempfile().unwrap();
    serde_json::to_writer(
        &mut input,
        &asc_sandbox_types::LinuxExecutionSpec { spec, landlock },
    )
    .unwrap();
    input.flush().unwrap();
    input.seek(SeekFrom::Start(0)).unwrap();
    let mut fds = [0; 2];
    assert_eq!(unsafe { libc::pipe2(fds.as_mut_ptr(), libc::O_CLOEXEC) }, 0);
    let mut reader = unsafe { File::from_raw_fd(fds[0]) };
    let writer = unsafe { File::from_raw_fd(fds[1]) };
    let input_fd = input.as_raw_fd();
    let status_fd = writer.as_raw_fd();
    let mut command = Command::new(env!("CARGO_BIN_EXE_linux-sandbox"));
    if preflight {
        command.arg("--preflight-landlock");
    }
    command.args([
        "--execution-spec-fd",
        &input_fd.to_string(),
        "--status-fd",
        &status_fd.to_string(),
    ]);
    command.stdin(stdin).stdout(stdout).stderr(stderr);
    let mut inherited = vec![input_fd, status_fd];
    inherited.extend_from_slice(extra_fds);
    let output = linux_sandbox::runtime::spawn_with_fds(&mut command, &inherited)
        .unwrap()
        .wait_with_output()
        .unwrap();
    drop(writer);
    let mut statuses = String::new();
    reader.read_to_string(&mut statuses).unwrap();
    let statuses: Vec<BackendStatus> = statuses
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    #[cfg(coverage)]
    collect_inner_profiles(spec, &statuses);
    (output, statuses)
}

#[cfg(coverage)]
fn collect_inner_profiles(spec: &ExecutionSpec, statuses: &[BackendStatus]) {
    let Some(profile_pattern) = std::env::var_os("LLVM_PROFILE_FILE") else {
        return;
    };
    let profile_directory = Path::new(&profile_pattern).parent().unwrap();
    let mut collected = 0;
    // The inner helper clears its environment and uses LLVM's default cwd output.
    // Preserve it before the test's writable temporary directory is removed.
    for entry in std::fs::read_dir(&spec.launch.cwd).unwrap() {
        let path = entry.unwrap().path();
        if !path
            .file_name()
            .unwrap()
            .to_string_lossy()
            .starts_with("default_")
            || path
                .extension()
                .is_none_or(|extension| extension != "profraw")
        {
            continue;
        }
        let profile = tempfile::Builder::new()
            .prefix("strict-inner-")
            .suffix(".profraw")
            .tempfile_in(profile_directory)
            .unwrap();
        assert!(std::fs::copy(&path, profile.path()).unwrap() > 0);
        profile.keep().unwrap();
        std::fs::remove_file(path).unwrap();
        collected += 1;
    }
    if statuses.contains(&BackendStatus::Installed) {
        assert!(
            collected > 0,
            "inner helper coverage profile was not collected"
        );
    }
}

#[test]
fn landlock_probe_distinguishes_protocol_errors_from_kernel_support() {
    let probe = |args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_linux-sandbox"))
            .arg("--check-landlock")
            .args(args)
            .output()
            .unwrap()
    };
    for (args, diagnostic) in [
        (&[][..], "expected --check-landlock MODE"),
        (&["unknown"][..], "expected off, auto or required"),
        (&["off", "extra"][..], "expected --check-landlock MODE"),
    ] {
        let reply = probe(args);
        assert_eq!(reply.status.code(), Some(125));
        assert!(reply.stdout.is_empty());
        assert!(String::from_utf8_lossy(&reply.stderr).contains(diagnostic));
    }
    assert_eq!(probe(&["off"]).stdout, b"landlock-write-v1\n");
    if enabled() {
        let reply = probe(&["auto"]);
        assert!(reply.status.success(), "{reply:?}");
        assert_eq!(reply.stdout, b"landlock-write-v1\n");
    }
    if std::env::var_os("ASC_LANDLOCK_INTEGRATION").is_some() {
        let reply = probe(&["required"]);
        assert!(reply.status.success(), "{reply:?}");
        assert_eq!(reply.stdout, b"landlock-write-v1\n");
    }
}

#[test]
fn required_preflight_installs_the_rules_without_starting_the_target() {
    if !enabled() || std::env::var_os("ASC_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let input = spec(work.path(), "echo started >> marker");
    let mode = asc_sandbox_types::LandlockMode::Required;
    let (output, statuses) = run_with_stdio(
        &input,
        [Stdio::null(), Stdio::piped(), Stdio::piped()],
        &[],
        true,
        mode,
    );
    assert!(output.status.success(), "{output:?} {statuses:?}");
    assert!(matches!(
        statuses.as_slice(),
        [BackendStatus::InstalledWithLandlock {
            landlock: asc_sandbox_types::LandlockStatus::Enforced { abi: 3.. }
        }]
    ));
    assert!(!work.path().join("marker").exists());
    let (output, statuses) = run_with_stdio(
        &input,
        [Stdio::null(), Stdio::piped(), Stdio::piped()],
        &[],
        false,
        mode,
    );
    assert!(output.status.success(), "{output:?} {statuses:?}");
    assert_eq!(
        std::fs::read_to_string(work.path().join("marker")).unwrap(),
        "started\n"
    );
}

#[test]
fn strict_runtime_enforces_write_and_read_carveouts() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let key = work.path().join("key");
    std::fs::write(&key, "secret").unwrap();
    let readonly = tempfile::tempdir().unwrap();
    let readonly_file = readonly.path().join("unchanged");
    std::fs::write(&readonly_file, "original").unwrap();
    let command = format!(
        "echo ok > result && ! cat key && test -f result && ! echo overwritten > '{}'",
        readonly_file.display()
    );
    let mut spec = spec(work.path(), &command);
    spec.permissions.filesystem.rules.push(
        serde_json::from_value(serde_json::json!({"effect":"deny","path":key,"rights":["read"]}))
            .unwrap(),
    );
    spec.path_facts.push(fact(&key));
    let (output, statuses) = run(&spec);
    assert!(
        output.status.success(),
        "{} {statuses:?}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(statuses.contains(&BackendStatus::Installed));
    assert!(statuses.contains(&BackendStatus::Started));
    assert_eq!(std::fs::read_to_string(readonly_file).unwrap(), "original");
    assert_eq!(
        std::fs::read_to_string(work.path().join("result")).unwrap(),
        "ok\n"
    );
}

#[test]
fn strict_runtime_never_chmods_host_bind_directories() {
    if !enabled() {
        return;
    }
    // Keep the helper's coverage output separate from the mount paths under test.
    let work = tempfile::tempdir().unwrap();
    let root = tempfile::tempdir().unwrap();
    let parent = root.path().join("sessions");
    let current = parent.join("current");
    let outside = root.path().join("outside");
    let nested = outside.join("nested");
    std::fs::create_dir_all(&current).unwrap();
    std::fs::create_dir_all(&nested).unwrap();
    let link = parent.join("link");
    std::os::unix::fs::symlink(&outside, &link).unwrap();
    for path in [&outside, &nested] {
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o750)).unwrap();
    }
    for writable in [false, true] {
        for hidden_parent in [false, true] {
            for exception in [false, true] {
                let mut input = spec(work.path(), "printf started");
                let paths = if hidden_parent {
                    [link.clone(), link.join("nested")]
                } else {
                    [outside.clone(), nested.clone()]
                };
                for path in paths {
                    input.permissions.filesystem.rules.push(
                        serde_json::from_value(serde_json::json!({
                            "effect":"allow", "path":path,
                            "rights":[if writable { "write" } else { "read" }]
                        }))
                        .unwrap(),
                    );
                    input.path_facts.push(fact(&path));
                }
                if hidden_parent {
                    input.permissions.filesystem.rules.push(
                        serde_json::from_value(serde_json::json!({
                            "effect":"deny", "path":parent, "rights":["read"],
                            "excluded_paths":if exception { vec![&current] } else { vec![] }
                        }))
                        .unwrap(),
                    );
                }
                input.path_facts.extend([fact(&parent), fact(&current)]);
                let before = [&outside, &nested].map(|path| {
                    let metadata = path.metadata().unwrap();
                    (metadata.mode(), metadata.dev(), metadata.ino())
                });
                let (output, statuses) = run(&input);
                let after = [&outside, &nested].map(|path| {
                    let metadata = path.metadata().unwrap();
                    (metadata.mode(), metadata.dev(), metadata.ino())
                });
                // Restore the fixture before asserting, including on a regressed launch.
                for path in [&outside, &nested] {
                    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o750)).unwrap();
                }
                assert_eq!(after, before, "host modes changed: {statuses:?}");
                if hidden_parent {
                    assert_eq!(output.status.code(), Some(125));
                    assert!(
                        matches!(statuses.as_slice(), [BackendStatus::Failed { message }]
                        if message.contains("search directories require canonical mount destinations")),
                        "{statuses:?}"
                    );
                    assert!(output.stdout.is_empty());
                } else {
                    assert!(
                        output.status.success(),
                        "{} {statuses:?}",
                        String::from_utf8_lossy(&output.stderr)
                    );
                    assert!(statuses.contains(&BackendStatus::Installed));
                    assert!(statuses.contains(&BackendStatus::Started));
                    assert_eq!(output.stdout, b"started");
                }
            }
        }
    }
}

#[test]
fn strict_runtime_restores_subtrees_without_exposing_parent_or_new_siblings() {
    if !enabled() {
        return;
    }
    let root = tempfile::tempdir().unwrap();
    let parent = root.path().join("sessions");
    let work = parent.join("group/current");
    std::fs::create_dir_all(&work).unwrap();
    let sibling = parent.join("other");
    std::fs::create_dir(&sibling).unwrap();
    std::fs::write(sibling.join("secret"), "hidden").unwrap();
    let private = work.join("private");
    std::fs::write(&private, "private").unwrap();
    let script = format!(
        r#"
set -eu
must_deny() {{ if "$@"; then echo "unexpected success: $*" >&2; exit 1; fi; }}
echo ready > started
i=0; while [ ! -e host-ready ] && [ "$i" -lt 100 ]; do sleep 0.05; i=$((i+1)); done
test -e host-ready
echo allowed > result
sh -c 'cat result > child-result'
must_deny ls '{parent}'
must_deny ls '{parent}/group'
must_deny touch '{parent}/new'
must_deny chmod 777 '{parent}'
must_deny cat '{parent}/other/secret'
must_deny cat '{parent}/late/secret'
must_deny cat private
must_deny mv '{parent}' '{parent}-moved'
must_deny mv '{work}' '{work}-moved'
ln -s '{parent}/other/secret' escape
must_deny cat escape
"#,
        parent = parent.display(),
        work = work.display()
    );
    let mut input = spec(&work, &script);
    input.permissions.filesystem.rules.extend([
        serde_json::from_value(serde_json::json!({"effect":"deny","path":parent,"rights":["read"],"excluded_paths":[work]})).unwrap(),
        serde_json::from_value(serde_json::json!({"effect":"deny","path":private,"rights":["read"]})).unwrap(),
    ]);
    input.path_facts.extend([fact(&parent), fact(&private)]);
    let host_work = work.clone();
    let host_parent = parent.clone();
    let producer = std::thread::spawn(move || {
        for _ in 0..200 {
            if host_work.join("started").exists() {
                std::fs::create_dir(host_parent.join("late")).unwrap();
                std::fs::write(host_parent.join("late/secret"), "new hidden sibling").unwrap();
                std::fs::write(host_work.join("host-ready"), "ready").unwrap();
                return;
            }
            std::thread::sleep(std::time::Duration::from_millis(50));
        }
        panic!("sandbox did not signal readiness");
    });
    let (output, statuses) = run(&input);
    producer.join().unwrap();
    assert!(
        output.status.success(),
        "{} {statuses:?}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(statuses.contains(&BackendStatus::Installed));
    assert!(statuses.contains(&BackendStatus::Started));
    assert_eq!(
        std::fs::read_to_string(work.join("child-result")).unwrap(),
        "allowed\n"
    );
    assert_eq!(std::fs::read_to_string(&private).unwrap(), "private");
    assert_eq!(
        std::fs::read_to_string(sibling.join("secret")).unwrap(),
        "hidden"
    );
}

#[test]
fn strict_runtime_rejects_reserved_aliases_with_unmounted_parent() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let aliases = tempfile::tempdir().unwrap();
    let data = tempfile::tempdir().unwrap();
    std::fs::write(data.path().join("data"), "allowed").unwrap();
    let alias = aliases.path().join("source");
    let marker = work.path().join("started");
    let mut base = spec(work.path(), "printf ran > started");
    // Leave the alias parent unmounted so the destination is created in the empty root.
    base.permissions.filesystem.rules.remove(0);
    for path in ["/usr", "/lib", "/lib64"] {
        let path = Path::new(path);
        if path.exists() {
            base.permissions.filesystem.rules.push(
                serde_json::from_value(serde_json::json!({
                    "effect":"allow", "path":path, "rights":["read"]
                }))
                .unwrap(),
            );
            base.path_facts.push(fact(path));
        }
    }
    for source in [
        data.path(),
        Path::new("/proc"),
        Path::new("/proc/sys"),
        Path::new("/dev"),
        Path::new("/dev/pts"),
    ] {
        std::os::unix::fs::symlink(source, &alias).unwrap();
        let mut request = base.clone();
        request.permissions.filesystem.rules.push(
            serde_json::from_value(serde_json::json!({
                "effect":"allow", "path":alias, "rights":["read"]
            }))
            .unwrap(),
        );
        request.path_facts.push(fact(&alias));
        if source == data.path() {
            request.launch.args[1] =
                format!("test -r '{}/data' && printf ran > started", alias.display());
        }
        let (output, statuses) = run(&request);
        if source == data.path() {
            assert!(
                output.status.success(),
                "{} {statuses:?}",
                String::from_utf8_lossy(&output.stderr)
            );
            assert!(statuses.contains(&BackendStatus::Started));
            assert_eq!(std::fs::read_to_string(&marker).unwrap(), "ran");
            std::fs::remove_file(&marker).unwrap();
        } else {
            assert_eq!(output.status.code(), Some(125));
            assert!(
                matches!(statuses.as_slice(), [BackendStatus::Failed { message }] if message.contains("reserved sandbox infrastructure path")),
                "{statuses:?}"
            );
            assert!(
                !marker.exists(),
                "target started for reserved source {}",
                source.display()
            );
        }
        std::fs::remove_file(&alias).unwrap();
    }
}

#[test]
fn strict_runtime_enforces_file_and_directory_noexec() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let executable = work.path().join("payload");
    std::fs::copy("/bin/true", &executable).unwrap();
    std::fs::set_permissions(&executable, std::fs::Permissions::from_mode(0o755)).unwrap();
    let nested = work.path().join("nested");
    std::fs::create_dir(&nested).unwrap();
    std::fs::copy(&executable, nested.join("payload")).unwrap();
    for path in [executable.as_path(), work.path()] {
        // A separate writable bind must inherit the directory restriction,
        // while a file-only restriction must leave its sibling executable.
        let nested_status = if path == work.path() { 126 } else { 0 };
        let command = format!(
            r#"./payload
               test $? -eq 126 && test -r ./payload || exit 1
               ! /proc/1/root{}/payload || exit 1
               printf ok > nested/out || exit 1
               ./nested/payload
               test $? -eq {nested_status}"#,
            work.path().display()
        );
        let mut spec = spec(work.path(), &command);
        spec.path_facts.push(fact(&nested));
        spec.permissions.filesystem.rules.push(
            serde_json::from_value(serde_json::json!({
                "effect":"allow","path":nested,"rights":["read","write"]
            }))
            .unwrap(),
        );
        spec.permissions.execution.deny_paths = vec![path.to_str().unwrap().into()];
        if path != work.path() {
            spec.path_facts.push(fact(path));
        }
        let (output, statuses) = run(&spec);
        assert!(
            output.status.success(),
            "{} {statuses:?}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(statuses.contains(&BackendStatus::Installed));
        assert_eq!(std::fs::read(nested.join("out")).unwrap(), b"ok");
        std::fs::remove_file(nested.join("out")).unwrap();
        assert!(Command::new(&executable).status().unwrap().success());
    }
}

#[test]
fn strict_runtime_drops_caps_and_applies_baseline_in_full_network() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let mut spec = spec(
        work.path(),
        r#"for field in CapEff CapPrm CapInh CapAmb; do
               grep -q "^${field}:[[:space:]]*0000000000000000$" /proc/$$/status || exit 1
           done
           grep -q '^NoNewPrivs:[[:space:]]*1$' /proc/$$/status && ! unshare -Ur true"#,
    );
    spec.permissions.network.mode = asc_sandbox_types::NetworkMode::Full;
    let (output, statuses) = run(&spec);
    assert!(
        output.status.success(),
        "{} {statuses:?}",
        String::from_utf8_lossy(&output.stderr)
    );
}

#[test]
fn strict_runtime_distinguishes_exec_failure_from_nonzero_exit() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let spec = spec(work.path(), "exit 23");
    let (output, statuses) = run(&spec);
    assert_eq!(output.status.code(), Some(23));
    assert!(statuses.contains(&BackendStatus::Exited {
        exit_code: Some(23),
        signal: None
    }));
    let mut invalid = spec;
    let text = work.path().join("not-executable");
    std::fs::write(&text, "not executable").unwrap();
    invalid.launch.resolved_program = text.to_str().unwrap().into();
    invalid.path_facts.push(fact(&text));
    let (_output, statuses) = run(&invalid);
    assert!(!statuses.contains(&BackendStatus::Started));
    assert!(
        statuses
            .iter()
            .any(|event| matches!(event, BackendStatus::Failed { .. }))
    );
}

#[test]
fn strict_runtime_blocks_ip_off_and_host_unix_sockets_in_full_mode() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let script = r#"python3 - <<'PYTHON'
import socket
for family in (socket.AF_INET, socket.AF_INET6):
    try:
        socket.socket(family, socket.SOCK_STREAM)
    except PermissionError:
        continue
    raise SystemExit('IP socket unexpectedly allowed')
PYTHON"#;
    let (output, statuses) = run(&spec(work.path(), script));
    assert!(
        output.status.success(),
        "{} {statuses:?}",
        String::from_utf8_lossy(&output.stderr)
    );
    let script = r#"python3 - <<'PYTHON'
import socket
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.bind(('127.0.0.1', 0))
    s.listen()
try:
    socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
except PermissionError:
    pass
else:
    raise SystemExit('host Unix socket unexpectedly allowed')
PYTHON"#;
    let mut spec = spec(work.path(), script);
    spec.permissions.network.mode = asc_sandbox_types::NetworkMode::Full;
    let (output, statuses) = run(&spec);
    assert!(
        output.status.success(),
        "{} {statuses:?}",
        String::from_utf8_lossy(&output.stderr)
    );
}

#[test]
fn strict_runtime_reports_signals_and_reaps_background_descendants() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let (_output, statuses) = run(&spec(work.path(), "kill -TERM $$"));
    assert!(
        statuses.contains(&BackendStatus::Exited {
            exit_code: None,
            signal: Some(libc::SIGTERM)
        }),
        "{statuses:?}"
    );
    let (output, statuses) = run(&spec(
        work.path(),
        "(sleep 0.3; echo escaped > descendant) & exit 0",
    ));
    assert!(
        output.status.success(),
        "{} {statuses:?}",
        String::from_utf8_lossy(&output.stderr)
    );
    std::thread::sleep(std::time::Duration::from_millis(500));
    assert!(
        !work.path().join("descendant").exists(),
        "background process escaped PID namespace cleanup"
    );
}

#[test]
fn strict_runtime_does_not_reopen_denied_parent_via_rename() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let parent = work.path().join("parent");
    std::fs::create_dir(&parent).unwrap();
    let key = parent.join("key");
    std::fs::write(&key, "secret").unwrap();
    let mut spec = spec(work.path(), "! mv parent moved && ! cat parent/key");
    spec.permissions.filesystem.rules.push(
        serde_json::from_value(serde_json::json!({"effect":"deny","path":key,"rights":["read"]}))
            .unwrap(),
    );
    spec.path_facts.push(fact(&key));
    let (output, statuses) = run(&spec);
    assert!(
        output.status.success(),
        "{} {statuses:?}",
        String::from_utf8_lossy(&output.stderr)
    );
}

#[test]
fn strict_runtime_blocks_helper_descriptor_and_memory_access() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let script = r#"python3 - <<'PYTHON'
import os

def assert_cannot_open(path):
    for access in (os.O_RDONLY, os.O_WRONLY):
        try:
            fd = os.open(path, access | os.O_NONBLOCK | os.O_CLOEXEC)
        except PermissionError:
            continue
        os.close(fd)
        raise AssertionError(f'opened trusted helper path: {path}, access={access}')

# Prove that procfs link/open operations work for a descriptor we own.
with open('/dev/null', 'rb') as control:
    path = f'/proc/self/fd/{control.fileno()}'
    assert os.readlink(path)
    for access in (os.O_RDONLY, os.O_WRONLY):
        os.close(os.open(path, access | os.O_NONBLOCK | os.O_CLOEXEC))

# PID 1 is the live setup/wait helper; missing targets must not count as denial.
os.stat('/proc/1/fd')
os.stat('/proc/1/mem')
# The fixture supplies all three stdio descriptors even if enumeration is denied.
descriptors = {'0', '1', '2'}
try:
    visible = set(os.listdir('/proc/1/fd'))
except PermissionError:
    pass
else:
    assert descriptors <= visible
    assert any(int(fd) > 2 for fd in visible), 'helper status descriptor is missing'
    descriptors.update(visible)

for fd in sorted(descriptors):
    path = f'/proc/1/fd/{fd}'
    try:
        os.readlink(path)
    except PermissionError:
        pass
    else:
        raise AssertionError(f'read trusted helper descriptor link: {path}')
    assert_cannot_open(path)
assert_cannot_open('/proc/1/mem')
PYTHON"#;
    let (output, statuses) = run(&spec(work.path(), script));
    assert!(
        output.status.success(),
        "{} {statuses:?}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(statuses.contains(&BackendStatus::Started));
}

#[test]
fn strict_runtime_closes_unlisted_inherited_descriptors() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let secret = tempfile::tempfile().unwrap();
    let fd = secret.as_raw_fd();
    let spec = spec(work.path(), &format!("test ! -e /proc/self/fd/{fd}"));
    let (output, statuses) = run_with(&spec, None, &[fd]);
    assert!(
        output.status.success(),
        "{} {statuses:?}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(statuses.contains(&BackendStatus::Started));
}

#[test]
fn strict_runtime_preserves_explicit_file_input_but_rejects_socket_input() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let mut input = tempfile::tempfile().unwrap();
    input.write_all(b"explicit input\n").unwrap();
    input.seek(SeekFrom::Start(0)).unwrap();
    let request = spec(work.path(), "cat");
    let (output, statuses) = run_with(&request, Some(Stdio::from(input)), &[]);
    assert!(output.status.success(), "{statuses:?}");
    assert_eq!(output.stdout, b"explicit input\n");

    let (socket, _peer) = std::os::unix::net::UnixStream::pair().unwrap();
    let socket: OwnedFd = socket.into();
    let (output, statuses) = run_with(&request, Some(Stdio::from(socket)), &[]);
    assert_eq!(output.status.code(), Some(125));
    assert!(!statuses.contains(&BackendStatus::Installed));
    assert!(statuses.iter().any(|status| matches!(status,
        BackendStatus::Failed { message } if message.contains("socket standard I/O")
    )));
}

#[test]
fn strict_runtime_rejects_directory_on_every_standard_descriptor() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let secret = tempfile::tempdir().unwrap();
    std::fs::write(secret.path().join("key"), "must stay outside").unwrap();
    for fd in 0..=2 {
        let script = format!(
            "printf ran > started; python3 -c 'import os; f=os.open(\"key\", os.O_RDONLY, dir_fd={fd}); open(\"leaked\", \"wb\").write(os.read(f, 100))'"
        );
        let mut request = spec(work.path(), &script);
        request.permissions.filesystem.rules.push(
            serde_json::from_value(serde_json::json!({
                "effect":"deny", "path":secret.path(), "rights":["read"]
            }))
            .unwrap(),
        );
        request.path_facts.push(fact(secret.path()));
        let mut stdio = [Stdio::null(), Stdio::piped(), Stdio::piped()];
        stdio[fd] = Stdio::from(File::open(secret.path()).unwrap());
        let (output, statuses) = run_with_stdio(&request, stdio, &[], false, Default::default());
        assert_eq!(output.status.code(), Some(125), "fd {fd}: {statuses:?}");
        assert!(
            matches!(statuses.as_slice(), [BackendStatus::Failed { message }] if message.contains("directory standard I/O")),
            "fd {fd}: {statuses:?}"
        );
        assert!(!work.path().join("started").exists());
        assert!(!work.path().join("leaked").exists());
    }
}

#[test]
fn strict_runtime_allows_connected_ipc_but_blocks_datagram_socketpairs() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let script = r#"python3 - <<'PYTHON'
import socket
for kind in (socket.SOCK_STREAM, socket.SOCK_SEQPACKET):
    for flags in (0, socket.SOCK_CLOEXEC, socket.SOCK_NONBLOCK,
                  socket.SOCK_CLOEXEC | socket.SOCK_NONBLOCK):
        left, right = socket.socketpair(socket.AF_UNIX, kind | flags)
        left.send(b'local')
        assert right.recv(5) == b'local'
        left.close()
        right.close()
try:
    socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
except PermissionError:
    pass
else:
    raise SystemExit('datagram socketpair can reach host Unix endpoints')
PYTHON"#;
    for mode in [
        asc_sandbox_types::NetworkMode::Off,
        asc_sandbox_types::NetworkMode::Full,
    ] {
        let mut spec = spec(work.path(), script);
        spec.permissions.network.mode = mode;
        let (output, statuses) = run(&spec);
        assert!(
            output.status.success(),
            "{} {statuses:?}",
            String::from_utf8_lossy(&output.stderr)
        );
    }
}

#[test]
fn strict_runtime_cannot_redirect_stream_pairs_to_a_host_unix_listener() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let listener = std::os::unix::net::UnixListener::bind(work.path().join("host.sock")).unwrap();
    listener.set_nonblocking(true).unwrap();
    let script = r#"python3 - <<'PYTHON'
import errno
import socket
left, right = socket.socketpair()
try:
    left.connect('host.sock')
except OSError as error:
    assert error.errno == errno.EISCONN
else:
    raise SystemExit('stream pair reconnected to a host Unix endpoint')
try:
    left.sendmsg([b'local'], [], 0, 'host.sock')
except OSError as error:
    assert error.errno == errno.EISCONN
else:
    assert right.recv(5) == b'local'
left.close()
right.close()
PYTHON"#;
    let mut spec = spec(work.path(), script);
    spec.permissions.network.mode = asc_sandbox_types::NetworkMode::Full;
    let (output, statuses) = run(&spec);
    assert!(
        output.status.success(),
        "{} {statuses:?}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(
        matches!(listener.accept(), Err(error) if error.kind() == std::io::ErrorKind::WouldBlock)
    );
}

#[test]
#[cfg(target_arch = "x86_64")]
fn strict_runtime_rejects_x32_syscall_abi_bypass() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let script = r#"python3 - <<'PYTHON'
import ctypes
import errno
import socket
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
for number in (39, 41):
    result = libc.syscall(ctypes.c_long(0x40000000 | number),
                          socket.AF_UNIX, socket.SOCK_STREAM, 0)
    assert result == -1 and ctypes.get_errno() == errno.EPERM, (result, ctypes.get_errno())
PYTHON"#;
    let mut spec = spec(work.path(), script);
    spec.permissions.network.mode = asc_sandbox_types::NetworkMode::Full;
    let (output, statuses) = run(&spec);
    assert!(
        output.status.success(),
        "{} {statuses:?}",
        String::from_utf8_lossy(&output.stderr)
    );
}

#[test]
fn strict_runtime_filters_terminal_injection_ioctls_only() {
    if !enabled() {
        return;
    }
    let work = tempfile::tempdir().unwrap();
    let script = r#"python3 - <<'PYTHON'
import ctypes
import errno
libc = ctypes.CDLL(None, use_errno=True)
for request in (0x5412, 0x541c):
    result = libc.ioctl(-1, ctypes.c_ulong(request), ctypes.c_void_p())
    assert result == -1 and ctypes.get_errno() == errno.EPERM, (request, ctypes.get_errno())
# TIOCGWINSZ must reach the kernel and fail for this invalid descriptor.
result = libc.ioctl(-1, ctypes.c_ulong(0x5413), ctypes.c_void_p())
assert result == -1 and ctypes.get_errno() == errno.EBADF, ctypes.get_errno()
PYTHON"#;
    let (output, statuses) = run(&spec(work.path(), script));
    assert!(
        output.status.success(),
        "{} {statuses:?}",
        String::from_utf8_lossy(&output.stderr)
    );
}
