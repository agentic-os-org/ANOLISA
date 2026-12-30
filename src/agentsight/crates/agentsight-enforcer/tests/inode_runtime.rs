#![cfg(all(feature = "actplane", target_os = "linux"))]

use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::fs::MetadataExt;
use std::path::PathBuf;
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::sync::{OnceLock, mpsc::Receiver};
use std::time::Duration;

use agentsight_enforcement_protocol::{
    ApplyCredentialPolicy, ApplyPolicy, BindingState, CredentialExfiltrationPolicy,
    DestinationScope, FILE_PROTECTION_POLICY_VERSION, FileProtectionExclusion,
    FileProtectionExclusionKind, FileProtectionPolicy, FileProtectionTarget,
    FileProtectionTargetKind, FileProtectionTopologyMode, FileProtections, PolicyMode,
    SecurityEvent, SecurityEventKind,
};
use agentsight_enforcer::{ActPlaneBackend, BackendError, EnforcementBackend, SubscriberClass};
use uuid::Uuid;

const LEGACY_BINARY_ENV: &str = "ACTPLANE_TEST_LEGACY_ENFORCER_BIN";
const LEGACY_INSTALL_ENV: &str = "ACTPLANE_TEST_LEGACY_PIN_INSTALL";

const WORKER: &str = r#"
import errno, os, socket, sys
path = sys.argv[1]
fd = os.open(path, os.O_RDONLY)
heldmaps = []
print('ready', flush=True)
for line in sys.stdin:
    op = line.strip()
    try:
        if op == 'unlink':
            os.unlink(path)
        elif op == 'rename':
            os.rename(path, path + '.renamed')
        elif op == 'renameparent':
            parent = os.path.dirname(path)
            os.rename(parent, parent + '.moved')
        elif op == 'renameroot':
            anc = os.path.dirname(os.path.dirname(path))
            os.rename(anc, anc + '.moved')
        elif op == 'readfd':
            os.lseek(fd, 0, os.SEEK_SET)
            os.read(fd, 4096)
        elif op in ('read', 'hardlink', 'symlink'):
            readpath = path if op == 'read' else path + '.' + op
            with open(readpath, 'rb') as f:
                f.read()
        elif op == 'writeonly':
            out = os.open(path, os.O_WRONLY)
            os.close(out)
        elif op == 'readchild':
            import subprocess
            child = subprocess.run(['cat', path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if child.returncode != 0:
                raise OSError(errno.EPERM, 'child denied')
        elif op.startswith('readconnectchild '):
            import subprocess
            child = subprocess.run([
                'python3', '-c',
                "import socket,sys; f=open(sys.argv[1],'rb'); f.read(); f.close(); s=socket.socket(); s.setblocking(False); s.connect_ex((sys.argv[2],9))",
                path, op.split()[1],
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if child.returncode != 0:
                raise OSError(errno.EPERM, 'child credential flow failed')
        elif op == 'holdmap':
            import mmap
            heldmaps.append(mmap.mmap(fd, 0, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ))
        elif op == 'mmap':
            import mmap
            with mmap.mmap(fd, 0, access=mmap.ACCESS_READ) as m:
                m.read()
        elif op.startswith('connect '):
            with socket.socket() as s:
                s.setblocking(False)
                s.connect_ex((op.split()[1], 9))
        elif op == 'exit':
            break
        else:
            raise ValueError(op)
        print('ok', flush=True)
    except OSError as e:
        print('errno=' + str(e.errno), flush=True)
"#;

const PRIVATE_TMP_WORKER: &str = r#"
set -eu
mount -t tmpfs tmpfs /tmp
mkdir -p "$(dirname "$1")"
printf 'synthetic fixture, not a credential\n' > "$1"
exec python3 -u -c "$2" "$1"
"#;

struct Worker {
    child: Child,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
}

impl Worker {
    fn spawn(path: &str) -> Self {
        let mut command = Command::new("unshare");
        command.args(["-n", "python3", "-u", "-c", WORKER, path]);
        Self::spawn_command(&mut command)
    }

    fn spawn_private_tmp(path: &str) -> Self {
        let mut command = Command::new("unshare");
        command.args([
            "-n",
            "-m",
            "--propagation",
            "private",
            "sh",
            "-c",
            PRIVATE_TMP_WORKER,
            "sh",
            path,
            WORKER,
        ]);
        Self::spawn_command(&mut command)
    }

    fn spawn_command(command: &mut Command) -> Self {
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .expect("spawn isolated test process");
        let input = child.stdin.take().expect("child stdin");
        let mut output = BufReader::new(child.stdout.take().expect("child stdout"));
        let mut ready = String::new();
        output.read_line(&mut ready).expect("worker ready");
        assert_eq!(ready.trim(), "ready");
        Self {
            child,
            input,
            output,
        }
    }

    fn pid(&self) -> i32 {
        self.child.id() as i32
    }

    fn start_time(&self) -> u64 {
        fs::read_to_string(format!("/proc/{}/stat", self.pid()))
            .expect("process stat")
            .rsplit_once(") ")
            .expect("comm terminator")
            .1
            .split_whitespace()
            .nth(19)
            .expect("start time")
            .parse()
            .expect("numeric start time")
    }

    fn run(&mut self, command: &str) -> String {
        writeln!(self.input, "{command}").expect("worker command");
        self.input.flush().expect("flush command");
        let mut result = String::new();
        self.output.read_line(&mut result).expect("worker result");
        result.trim().to_owned()
    }
}

impl Drop for Worker {
    fn drop(&mut self) {
        let _ = writeln!(self.input, "exit");
        let _ = self.input.flush();
        let _ = self.child.wait();
    }
}

const TREE_WORKER: &str = r#"
import ctypes, mmap, os, sys
libc = ctypes.CDLL(None, use_errno=True)
openfds = {}
heldmaps = []
for line in sys.stdin:
    parts = line.rstrip('\n').split('\t')
    op = parts[0]
    try:
        if op == 'touch':
            with open(parts[1], 'wb') as f:
                f.write(b'fixture')
        elif op == 'create_empty':
            os.close(os.open(parts[1], os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        elif op == 'mkdir':
            os.mkdir(parts[1])
        elif op == 'bind':
            os.makedirs(parts[2], exist_ok=True)
            rc = libc.mount(parts[1].encode(), parts[2].encode(), None, 4096, None)
            if rc != 0:
                value = ctypes.get_errno()
                raise OSError(value, os.strerror(value))
        elif op == 'unlink':
            os.unlink(parts[1])
        elif op == 'openfd':
            openfds[parts[1]] = os.open(parts[1], os.O_RDWR)
        elif op == 'closefd':
            os.close(openfds.pop(parts[1]))
        elif op == 'writefd':
            os.write(openfds[parts[1]], b'-writefd')
        elif op == 'pwritefd':
            os.pwrite(openfds[parts[1]], b'pwritefd', 0)
        elif op == 'readfd':
            os.pread(openfds[parts[1]], 4096, 0)
        elif op == 'write':
            with open(parts[1], 'ab') as f:
                f.write(b'-write')
        elif op == 'pwrite':
            fd = os.open(parts[1], os.O_RDWR)
            try:
                os.pwrite(fd, b'pwrite', 0)
            finally:
                os.close(fd)
        elif op == 'read':
            with open(parts[1], 'rb') as f:
                f.read()
        elif op == 'mmap_read':
            with open(parts[1], 'rb') as f:
                with mmap.mmap(f.fileno(), 0, flags=mmap.MAP_PRIVATE,
                               prot=mmap.PROT_READ) as mapped:
                    mapped[0:1]
        elif op == 'link':
            os.link(parts[1], parts[2])
        elif op == 'holdmap':
            with open(parts[1], 'rb') as f:
                heldmaps.append(mmap.mmap(f.fileno(), 0, flags=mmap.MAP_PRIVATE,
                                          prot=mmap.PROT_READ))
        elif op == 'dropmaps':
            while heldmaps:
                heldmaps.pop().close()
        elif op == 'truncate':
            os.truncate(parts[1], 1)
        elif op == 'ftruncatefd':
            os.ftruncate(openfds[parts[1]], 1)
        elif op == 'otrunc':
            os.close(os.open(parts[1], os.O_WRONLY | os.O_TRUNC))
        elif op == 'mmap_write':
            with open(parts[1], 'r+b') as f:
                with mmap.mmap(f.fileno(), 0, flags=mmap.MAP_SHARED,
                               prot=mmap.PROT_READ | mmap.PROT_WRITE) as mapped:
                    mapped[0:1] = b'M'
                    mapped.flush()
        elif op == 'rmdir':
            os.rmdir(parts[1])
        elif op == 'rename':
            os.rename(parts[1], parts[2])
        elif op in ('exchange', 'noreplace'):
            flags = 2 if op == 'exchange' else 1
            rc = libc.renameat2(-100, parts[1].encode(), -100, parts[2].encode(), flags)
            if rc != 0:
                value = ctypes.get_errno()
                raise OSError(value, os.strerror(value))
        elif op == 'exit':
            break
        else:
            raise ValueError(op)
        print('ok', flush=True)
    except OSError as e:
        print('errno=' + str(e.errno), flush=True)
for fd in openfds.values():
    os.close(fd)
"#;

struct TreeWorker {
    child: Child,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
}

impl TreeWorker {
    fn spawn_private_mount() -> Self {
        let mut command = Command::new("unshare");
        command.args(["--mount", "--propagation", "private", "python3"]);
        Self::spawn_command(&mut command)
    }

    fn spawn_command(command: &mut Command) -> Self {
        let mut child = command
            .args(["-u", "-c", TREE_WORKER])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .expect("spawn tree test process");
        Self {
            input: child.stdin.take().expect("child stdin"),
            output: BufReader::new(child.stdout.take().expect("child stdout")),
            child,
        }
    }

    fn pid(&self) -> i32 {
        self.child.id() as i32
    }

    fn start_time(&self) -> u64 {
        fs::read_to_string(format!("/proc/{}/stat", self.pid()))
            .expect("process stat")
            .rsplit_once(") ")
            .expect("comm terminator")
            .1
            .split_whitespace()
            .nth(19)
            .expect("start time")
            .parse()
            .expect("numeric start time")
    }

    fn snapshot(path: &str) -> Option<(u64, u64, Vec<u8>)> {
        fs::metadata(path).ok().map(|metadata| {
            let content = if metadata.is_file() {
                fs::read(path).expect("snapshot content")
            } else {
                let mut entries: Vec<_> = fs::read_dir(path)
                    .expect("snapshot directory")
                    .map(|entry| entry.expect("directory entry").file_name())
                    .collect();
                entries.sort();
                let descendants: Vec<_> = entries
                    .iter()
                    .map(|name| {
                        let child = std::path::Path::new(path).join(name);
                        (
                            name,
                            Self::snapshot(child.to_str().expect("ASCII fixture path")),
                        )
                    })
                    .collect();
                format!("{descendants:?}").into_bytes()
            };
            (metadata.dev(), metadata.ino(), content)
        })
    }

    fn run(&mut self, operation: &str, paths: &[&str]) -> String {
        let before: Vec<_> = paths.iter().map(|path| Self::snapshot(path)).collect();
        write!(self.input, "{operation}").expect("worker operation");
        for path in paths {
            write!(self.input, "\t{path}").expect("worker path");
        }
        writeln!(self.input).expect("worker command");
        self.input.flush().expect("flush command");
        let mut result = String::new();
        self.output.read_line(&mut result).expect("worker result");
        let result = result.trim().to_owned();
        let after: Vec<_> = paths.iter().map(|path| Self::snapshot(path)).collect();
        if result.starts_with("errno=") {
            if operation == "touch" && before[0].is_none() {
                assert_eq!(
                    after[0].as_ref().map(|entry| entry.2.as_slice()),
                    Some(b"".as_slice()),
                    "creation must complete before the first write is denied"
                );
            } else {
                assert_eq!(before, after, "denied {operation} changed inode/content");
            }
        } else if result == "ok" {
            match operation {
                "rename" | "noreplace" => {
                    assert!(after[0].is_none(), "rename left source behind");
                    assert_eq!(after[1], before[0], "rename lost source identity/content");
                }
                "exchange" => {
                    assert_eq!(after[0], before[1], "exchange source identity/content");
                    assert_eq!(after[1], before[0], "exchange target identity/content");
                }
                "unlink" | "rmdir" => assert!(after[0].is_none()),
                "touch" | "create_empty" | "mkdir" => assert!(after[0].is_some()),
                "bind" => assert!(after[1].is_some()),
                "link" => assert_eq!(
                    after[1].as_ref().map(|entry| (entry.0, entry.1)),
                    before[0].as_ref().map(|entry| (entry.0, entry.1)),
                    "link must name the source inode"
                ),
                "read" | "readfd" | "openfd" | "closefd" | "mmap_read" | "holdmap" | "dropmaps" => {
                    assert_eq!(after, before)
                }
                "write" | "pwrite" | "writefd" | "pwritefd" | "truncate" | "ftruncatefd"
                | "otrunc" | "mmap_write" => {
                    assert_eq!(
                        after[0].as_ref().map(|entry| (entry.0, entry.1)),
                        before[0].as_ref().map(|entry| (entry.0, entry.1))
                    );
                    assert_ne!(after[0], before[0]);
                }
                _ => panic!("unexpected operation {operation}"),
            }
        }
        result
    }
}

impl Drop for TreeWorker {
    fn drop(&mut self) {
        let _ = writeln!(self.input, "exit");
        let _ = self.input.flush();
        let _ = self.child.wait();
    }
}

fn fresh_pin_root(name: &str) -> PathBuf {
    static PARENT: OnceLock<PathBuf> = OnceLock::new();
    // Fixture setup replaces the process variable; later fixtures reuse the original parent.
    PARENT
        .get_or_init(|| {
            std::env::var_os("ACTPLANE_BPF_PIN_ROOT")
                .map(PathBuf::from)
                .unwrap_or_else(|| PathBuf::from("/sys/fs/bpf"))
        })
        .join(name)
}

struct Files {
    root: PathBuf,
    pin_root: PathBuf,
}

impl Files {
    fn new(profile: &str) -> Self {
        let name = format!("ap-{}", &Uuid::new_v4().simple().to_string()[..10]);
        let root = PathBuf::from("/tmp").join(&name);
        let pin_root = fresh_pin_root(&name);
        fs::create_dir(&root).expect("test directory");
        fs::write(
            root.join("source"),
            b"synthetic fixture, not a credential\n",
        )
        .expect("source fixture");
        // This ignored test must run alone; runtime threads are joined before the next profile.
        unsafe {
            std::env::set_var("ACTPLANE_PINNED_PROFILE", profile);
            std::env::set_var("ACTPLANE_BPF_PIN_ROOT", &pin_root);
        }
        Self { root, pin_root }
    }

    fn source(&self) -> String {
        self.root
            .join("source")
            .to_str()
            .expect("ASCII path")
            .to_owned()
    }
}

impl Drop for Files {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.pin_root);
        let _ = fs::remove_dir_all(&self.root);
    }
}

struct TreeFiles {
    outer: PathBuf,
    root: PathBuf,
    outside: PathBuf,
    pin_root: PathBuf,
}

impl TreeFiles {
    fn new() -> Self {
        let name = format!("ap-tree-{}", &Uuid::new_v4().simple().to_string()[..10]);
        let outer = PathBuf::from("/dev/shm").join(&name);
        let root = outer.join("protected");
        let outside = outer.join("outside");
        let pin_root = fresh_pin_root(&name);
        fs::create_dir_all(root.join("nested")).expect("protected tree");
        fs::create_dir(&outside).expect("outside directory");
        fs::write(root.join("existing"), b"existing").expect("existing descendant");
        fs::write(root.join("nested/child"), b"nested").expect("nested descendant");
        fs::write(outside.join("marker"), b"marker").expect("binding marker");
        // The ignored suite runs alone and joins runtime threads between fixtures.
        unsafe {
            std::env::set_var("ACTPLANE_PINNED_PROFILE", "agent-file-guard");
            std::env::set_var("ACTPLANE_BPF_PIN_ROOT", &pin_root);
        }
        Self {
            outer,
            root,
            outside,
            pin_root,
        }
    }

    fn text(path: &std::path::Path) -> &str {
        path.to_str().expect("ASCII fixture path")
    }
}

impl Drop for TreeFiles {
    fn drop(&mut self) {
        // Runtime lock files are shared and must not be removed by a pin fixture.
        let _ = fs::remove_dir_all(&self.pin_root);
        let _ = fs::remove_dir_all(&self.outer);
    }
}

fn read_policy(worker: &Worker, path: &str) -> ApplyPolicy {
    ApplyPolicy {
        binding_id: Uuid::new_v4(),
        agent_id: "file-read-test".into(),
        session_id: None,
        root_pid: worker.pid(),
        process_start_time: worker.start_time(),
        policy_id: "file-deny-read".into(),
        policy_revision: "1".into(),
        policy_dsl: String::new(),
        policy_mode: Some(PolicyMode::Enforce),
        file_protection_policy: Some(FileProtectionPolicy {
            version: FILE_PROTECTION_POLICY_VERSION,
            topology_mode: FileProtectionTopologyMode::StaticAtApply,
            targets: vec![FileProtectionTarget {
                path: path.into(),
                kind: FileProtectionTargetKind::ExactFile,
                protections: FileProtections {
                    delete: false,
                    ordinary_write: false,
                    read: true,
                },
                exclusions: vec![],
            }],
        }),
    }
}

#[test]
#[ignore = "requires root, active BPF LSM, unlimited memlock, and --test-threads=1"]
fn preexisting_target_enforced_in_nested_pid_namespace() {
    const CHILD_ENV: &str = "ACTPLANE_TEST_ENFORCEMENT_PIDNS";
    if std::env::var_os(CHILD_ENV).is_none() {
        let test_binary = std::env::current_exe().expect("current test binary");
        let status = Command::new("unshare")
            .args(["--pid", "--fork", "--mount-proc"])
            .arg(test_binary)
            .args([
                "preexisting_target_enforced_in_nested_pid_namespace",
                "--exact",
                "--ignored",
                "--nocapture",
                "--test-threads=1",
            ])
            .env(CHILD_ENV, "1")
            .status()
            .expect("spawn PID-namespaced enforcement test");
        assert!(status.success(), "nested PID namespace enforcement failed");
        return;
    }

    let files = Files::new("agent-file-guard");
    let path = files.source();
    let mut worker = Worker::spawn(&path);
    let backend = ActPlaneBackend::open().expect("real kernel backend");
    let capabilities = backend.health().expect("nested health").capabilities;
    assert!(capabilities.file_delete_guard);
    assert!(capabilities.file_entry_delete_protection);
    let events = backend.subscribe(Uuid::new_v4(), SubscriberClass::Required);
    let request = read_policy(&worker, &path);
    let local_pid = request.root_pid;
    let start_time = request.process_start_time;
    let binding = backend
        .apply(request)
        .expect("apply to existing namespaced target");
    assert_eq!(worker.run("read"), "errno=1", "target read must be denied");
    let event = events
        .recv_timeout(Duration::from_secs(5))
        .expect("read violation evidence");
    assert_eq!(event.operation, "read");
    assert!(event.blocked);
    assert_ne!(event.pid, local_pid, "event must use kernel PID");
    assert_eq!(event.process_start_time, start_time);

    assert_eq!(worker.run("readchild"), "errno=1");
    let child_event = events
        .recv_timeout(Duration::from_secs(5))
        .expect("descendant read violation evidence");
    assert_eq!(child_event.operation, "read");
    assert!(child_event.blocked);
    assert_ne!(child_event.pid, event.pid, "event must identify the child");
    assert_ne!(
        child_event.process_start_time, 0,
        "descendant start time must come from the kernel event"
    );
    backend.detach(binding.request.binding_id).expect("detach");
    assert_eq!(worker.run("read"), "ok", "detach must remove enforcement");

    let mut delete_request = read_policy(&worker, &path);
    delete_request.binding_id = Uuid::new_v4();
    delete_request.policy_id = "file-deny-delete".into();
    let delete_policy = delete_request
        .file_protection_policy
        .as_mut()
        .expect("delete policy");
    delete_policy.targets[0].protections = FileProtections {
        delete: true,
        ordinary_write: false,
        read: false,
    };
    let delete_binding = backend
        .apply(delete_request)
        .expect("apply delete guard in nested PID namespace");
    assert_eq!(worker.run("unlink"), "errno=1");
    let delete_event = events
        .recv_timeout(Duration::from_secs(5))
        .expect("unlink violation evidence");
    assert_eq!(delete_event.operation, "unlink");
    assert!(delete_event.blocked);
    assert_eq!(delete_event.pid, event.pid);
    assert_eq!(delete_event.process_start_time, start_time);
    backend
        .detach(delete_binding.request.binding_id)
        .expect("detach delete guard");
    assert_eq!(worker.run("unlink"), "ok", "detach must permit unlink");
    fs::write(&path, b"synthetic fixture, not a credential\n").expect("restore credential fixture");
    assert_eq!(worker.run("read"), "ok");
    backend.shutdown().expect("shutdown");
    drop(backend);

    let credential_files = Files::new("credential-exfiltration");
    let backend = ActPlaneBackend::open().expect("credential backend");
    let events = backend.subscribe_security_events();
    let binding = backend
        .apply_credential_policy(ApplyCredentialPolicy {
            binding_id: Uuid::new_v4(),
            agent_id: "nested-credential-test".into(),
            session_id: None,
            root_pid: worker.pid(),
            process_start_time: worker.start_time(),
            policy: CredentialExfiltrationPolicy {
                policy_id: "nested-credential-fixture".into(),
                revision: 1,
                source_patterns: vec![path.clone()],
                trusted_endpoints: vec!["9.9.9.9".into()],
                taint_label: "CREDENTIAL".into(),
                taint_ttl_secs: 900,
                destination_scope: DestinationScope::PublicIpv4,
                mode: PolicyMode::Audit,
            },
        })
        .expect("apply credential policy to existing namespaced target");
    assert_eq!(worker.run("readconnectchild 8.8.8.8"), "ok");
    receive_chain(&events, &path);
    backend
        .detach(binding.request.binding_id)
        .expect("detach credential policy");
    backend.shutdown().expect("shutdown credential backend");
    drop(credential_files);
}

#[test]
#[ignore = "requires root, BPF LSM, and ACTPLANE_TEST_LEGACY_ENFORCER_BIN"]
fn pre_start_boottime_pin_upgrade_restores_violation_delivery() {
    let legacy_binary = std::env::var_os(LEGACY_BINARY_ENV).expect("legacy enforcer test binary");
    let files = Files::new("agent-file-guard");
    let status = Command::new(legacy_binary)
        .args([
            "actplane_legacy_pin_install_for_upgrade_test",
            "--exact",
            "--ignored",
            "--nocapture",
            "--test-threads=1",
        ])
        .env(LEGACY_INSTALL_ENV, "1")
        .status()
        .expect("install legacy pinned engine");
    assert!(status.success(), "legacy pinned engine installation failed");

    let old_marker = files.pin_root.join(
        "maps/agentsight_profile_agent_file_guard_v9_a62e5d9d96f91101cda019519053e950d532380a",
    );
    let current_marker = files.pin_root.join(
        "maps/agentsight_profile_agent_file_guard_v10_a62e5d9d96f91101cda019519053e950d532380a",
    );
    assert!(old_marker.exists(), "legacy ABI marker must be present");

    let path = files.source();
    let mut worker = Worker::spawn(&path);
    let backend = ActPlaneBackend::open().expect("upgrade legacy pinned engine");
    assert!(!old_marker.exists(), "legacy ABI pin must be replaced");
    assert!(current_marker.exists(), "current ABI marker must be pinned");
    let events = backend.subscribe(Uuid::new_v4(), SubscriberClass::Required);
    let request = read_policy(&worker, &path);
    let start_time = request.process_start_time;
    let binding = backend.apply(request).expect("apply after ABI upgrade");
    assert_eq!(worker.run("read"), "errno=1");
    let event = events
        .recv_timeout(Duration::from_secs(5))
        .expect("violation delivered after ABI upgrade");
    assert_eq!(event.operation, "read");
    assert!(event.blocked);
    assert_eq!(event.process_start_time, start_time);
    backend.detach(binding.request.binding_id).expect("detach");
    backend.shutdown().expect("shutdown");
}

#[test]
#[ignore = "internal helper for the pinned ABI upgrade test"]
fn actplane_legacy_pin_install_for_upgrade_test() {
    assert!(std::env::var_os(LEGACY_INSTALL_ENV).is_some());
    let backend = ActPlaneBackend::open().expect("install legacy pinned engine");
    backend.shutdown().expect("shutdown legacy backend");
    drop(backend);
}

#[test]
#[ignore = "requires root, active BPF LSM, unlimited memlock, and --test-threads=1"]
fn exact_file_read_protection_blocks_read_aliases_mapping_and_children() {
    let files = Files::new("agent-file-guard");
    let path = files.source();
    fs::hard_link(&path, format!("{path}.hardlink")).expect("hardlink fixture");
    std::os::unix::fs::symlink(&path, format!("{path}.symlink")).expect("symlink fixture");
    let mut worker = Worker::spawn(&path);
    let backend = ActPlaneBackend::open().expect("real kernel backend");
    assert!(
        backend
            .health()
            .expect("health")
            .capabilities
            .file_read_protection
    );
    let subscription = Uuid::new_v4();
    let events = backend.subscribe(subscription, SubscriberClass::Required);
    let binding = backend
        .apply(read_policy(&worker, &path))
        .expect("apply read policy");
    for operation in ["read", "readfd", "mmap", "hardlink", "symlink", "readchild"] {
        assert_eq!(
            worker.run(operation),
            "errno=1",
            "{operation} must be denied"
        );
    }
    assert_eq!(
        worker.run("writeonly"),
        "ok",
        "read-only restriction must not silently deny writing"
    );
    assert!(fs::read(&path).is_ok(), "unbound process retains access");
    let event = events
        .recv_timeout(Duration::from_secs(5))
        .expect("read violation evidence");
    assert_eq!(event.operation, "read");
    assert!(event.blocked);
    backend.detach(binding.request.binding_id).expect("detach");
    assert_eq!(worker.run("read"), "ok");
    let mut readonly = read_policy(&worker, &path);
    readonly.file_protection_policy.as_mut().unwrap().targets[0].protections = FileProtections {
        delete: true,
        ordinary_write: true,
        read: false,
    };
    let readonly_binding = backend
        .apply(readonly)
        .expect("existing readonly/delete policy");
    assert_eq!(worker.run("read"), "ok", "readonly still permits reads");
    for operation in ["writeonly", "unlink", "rename"] {
        assert_eq!(
            worker.run(operation),
            "errno=1",
            "existing protection must deny {operation}"
        );
    }
    backend
        .detach(readonly_binding.request.binding_id)
        .expect("detach readonly");
    backend.unsubscribe(subscription);
    backend.shutdown().expect("shutdown");
}

#[test]
#[ignore = "requires root, active BPF LSM, unlimited memlock, and --test-threads=1"]
fn read_protection_rejects_preexisting_private_mapping() {
    let files = Files::new("agent-file-guard");
    let path = files.source();
    let mut worker = Worker::spawn(&path);
    assert_eq!(worker.run("holdmap"), "ok");
    let backend = ActPlaneBackend::open().expect("real kernel backend");
    let error = backend
        .apply(read_policy(&worker, &path))
        .expect_err("mapping must reject apply");
    assert!(
        error.to_string().contains("pre-existing mapping"),
        "{error}"
    );
    assert!(backend.bindings().expect("bindings").is_empty());
    assert_eq!(
        worker.run("read"),
        "ok",
        "rejected apply must not mutate kernel state"
    );
    backend.shutdown().expect("shutdown");
}

fn structured_write_only_policy_allows_deep_deletes() {
    let files = TreeFiles::new();
    let write_target = files.root.join("write-only-target");
    fs::write(&write_target, b"protected content").expect("write-only fixture");

    let mut deep = files.outside.clone();
    for _ in 0..260 {
        deep.push("d");
        fs::create_dir(&deep).expect("deep unrelated directory");
    }
    let deep_unlink = deep.join("unlink");
    let deep_empty = deep.join("empty");
    let deep_rename_source = deep.join("rename-source");
    let shallow_rename_destination = files.outer.join("renamed-from-deep");
    let shallow_rename_source = files.outer.join("rename-into-deep");
    let deep_rename_destination = deep.join("rename-destination");
    let deep_exchange = deep.join("exchange-deep");
    let shallow_exchange = files.outer.join("exchange-shallow");
    fs::write(&deep_unlink, b"unlink").expect("deep unlink fixture");
    fs::create_dir(&deep_empty).expect("deep empty directory");
    fs::write(&deep_rename_source, b"deep source").expect("deep rename source");
    fs::write(&shallow_rename_source, b"shallow source").expect("shallow rename source");
    fs::write(&deep_exchange, b"deep exchange").expect("deep exchange endpoint");
    fs::write(&shallow_exchange, b"shallow exchange").expect("shallow exchange endpoint");

    let mut worker = TreeWorker::spawn_private_mount();
    let backend = ActPlaneBackend::open().expect("write-only structured runtime");
    let binding_id = Uuid::new_v4();
    backend
        .apply(ApplyPolicy {
            binding_id,
            agent_id: "structured-write-only-kernel-test".into(),
            session_id: None,
            root_pid: worker.pid(),
            process_start_time: worker.start_time(),
            policy_id: "structured-write-only-kernel".into(),
            policy_revision: "1".into(),
            policy_dsl: String::new(),
            policy_mode: Some(PolicyMode::Enforce),
            file_protection_policy: Some(FileProtectionPolicy {
                version: FILE_PROTECTION_POLICY_VERSION,
                topology_mode: FileProtectionTopologyMode::StaticAtApply,
                targets: vec![FileProtectionTarget {
                    path: TreeFiles::text(&write_target).into(),
                    kind: FileProtectionTargetKind::ExactFile,
                    protections: FileProtections {
                        delete: false,
                        ordinary_write: true,
                        read: false,
                    },
                    exclusions: vec![],
                }],
            }),
        })
        .expect("apply strict structured write-only policy");

    for operation in ["write", "pwrite"] {
        assert_eq!(
            worker.run(operation, &[TreeFiles::text(&write_target)]),
            "errno=1",
            "write-only target must deny {operation}"
        );
    }
    assert_eq!(
        worker.run("unlink", &[TreeFiles::text(&deep_unlink)]),
        "ok",
        "write-only domains must not classify unrelated deep unlink"
    );
    assert_eq!(
        worker.run("rmdir", &[TreeFiles::text(&deep_empty)]),
        "ok",
        "write-only domains must not classify unrelated deep rmdir"
    );
    assert_eq!(
        worker.run(
            "rename",
            &[
                TreeFiles::text(&deep_rename_source),
                TreeFiles::text(&shallow_rename_destination),
            ]
        ),
        "ok",
        "write-only domains must not classify an unrelated deep rename source"
    );
    assert_eq!(
        worker.run(
            "rename",
            &[
                TreeFiles::text(&shallow_rename_source),
                TreeFiles::text(&deep_rename_destination),
            ]
        ),
        "ok",
        "write-only domains must not classify an unrelated deep rename destination"
    );
    assert_eq!(
        worker.run(
            "exchange",
            &[
                TreeFiles::text(&deep_exchange),
                TreeFiles::text(&shallow_exchange),
            ]
        ),
        "ok",
        "write-only domains must not classify unrelated exchange endpoints"
    );

    backend
        .detach(binding_id)
        .expect("detach structured write-only binding");
}

fn structured_policy_classifier() {
    let files = TreeFiles::new();
    let mut worker = TreeWorker::spawn_private_mount();
    let bind_alias = files.outside.join("bind-alias");
    assert_eq!(
        worker.run(
            "bind",
            &[TreeFiles::text(&files.root), TreeFiles::text(&bind_alias)]
        ),
        "ok"
    );
    let external_mount_source = files.outside.join("external-source");
    let protected_submount = files.root.join("nested/mounted");
    fs::create_dir(&external_mount_source).expect("create external mount source");
    fs::write(external_mount_source.join("entry"), b"mounted").expect("mounted entry");
    assert_eq!(
        worker.run(
            "bind",
            &[
                TreeFiles::text(&external_mount_source),
                TreeFiles::text(&protected_submount),
            ]
        ),
        "ok"
    );
    let real_parent = files.outer.join("real");
    let real_tree = real_parent.join("tree");
    fs::create_dir_all(&real_tree).expect("create canonical symlink target tree");
    let intermediate_alias = files.outside.join("alias");
    std::os::unix::fs::symlink(&real_parent, &intermediate_alias)
        .expect("create intermediate target symlink");
    let authored_alias_tree = intermediate_alias.join("tree");
    let alias_mount_source = files.outside.join("alias-mount-source");
    let alias_submount = real_tree.join("mounted");
    fs::create_dir(&alias_mount_source).expect("create aliased-tree mount source");
    fs::write(alias_mount_source.join("entry"), b"mounted through alias")
        .expect("create aliased-tree mounted entry");
    assert_eq!(
        worker.run(
            "bind",
            &[
                TreeFiles::text(&alias_mount_source),
                TreeFiles::text(&alias_submount),
            ]
        ),
        "ok"
    );
    let excluded = files.root.join("excluded");
    let overlap = excluded.join("overlap");
    let second_root = files.outer.join("second-root");
    fs::create_dir_all(&overlap).expect("excluded overlap tree");
    fs::create_dir(&second_root).expect("second protected root");
    let exact_parent = files.outer.join("exact-parent");
    fs::create_dir(&exact_parent).expect("create exact parent");
    let exact = exact_parent.join("exact");
    let exact_exclusion = files.root.join("excluded-exact");
    let future_excluded_dir = files.root.join("future-cache");
    let nested_direct = excluded.join("direct");
    let overlap_file = overlap.join("protected");
    let delete_only_file = second_root.join("delete-only");
    let write_only = exact_parent.join("write-only");
    let ordinary_out_of_scope = exact_parent.join("ordinary-out-of-scope");
    let mut explicit_parent = files.outside.clone();
    for _ in 0..260 {
        explicit_parent = explicit_parent.join("p");
    }
    let deep_exact = explicit_parent.join("exact");
    let deep_root = explicit_parent.join("nearby-root");
    fs::create_dir_all(&deep_root).expect("deep explicit tree");
    fs::write(&deep_exact, b"deep exact").expect("deep exact fixture");
    let deep_child = deep_root.join("child");
    fs::write(&deep_child, b"deep child").expect("deep child fixture");
    for (path, content) in [
        (&exact, b"exact".as_slice()),
        (&exact_exclusion, b"excluded".as_slice()),
        (&nested_direct, b"direct".as_slice()),
        (&overlap_file, b"overlap".as_slice()),
        (&delete_only_file, b"delete-only".as_slice()),
        (&write_only, b"write-only".as_slice()),
        (&ordinary_out_of_scope, b"scope".as_slice()),
    ] {
        fs::write(path, content).expect("classifier fixture file");
    }
    let write_hardlink = files.outside.join("write-hardlink");
    fs::hard_link(&write_only, &write_hardlink).expect("pre-existing outside exact hardlink");
    let tree_entry = files.root.join("existing");
    let tree_hardlink = files.outside.join("tree-hardlink");
    fs::hard_link(&tree_entry, &tree_hardlink).expect("pre-existing outside tree hardlink");
    // Writable descriptors held before activation can later be mapped
    // shared-writable without another open, so apply must reject them.
    for path in [&write_only, &ordinary_out_of_scope] {
        assert_eq!(worker.run("openfd", &[TreeFiles::text(path)]), "ok");
    }
    assert_eq!(
        worker.run("ftruncatefd", &[TreeFiles::text(&ordinary_out_of_scope)]),
        "ok"
    );
    fs::write(&ordinary_out_of_scope, b"reset").expect("reset before activation");

    let protected =
        |path: &std::path::Path, kind, delete, ordinary_write, exclusions| FileProtectionTarget {
            path: TreeFiles::text(path).into(),
            kind,
            protections: FileProtections {
                delete,
                ordinary_write,
                read: false,
            },
            exclusions,
        };
    let backend = ActPlaneBackend::open().expect("structured classifier runtime");
    let capabilities = backend.health().expect("structured health").capabilities;
    assert!(capabilities.file_entry_delete_protection);
    assert!(capabilities.directory_tree_delete_protection);
    assert!(capabilities.ordinary_write_protection);
    assert!(capabilities.static_mount_topology);
    assert!(!capabilities.dynamic_mount_topology);
    assert!(!capabilities.complete_content_protection);
    let events = backend.subscribe(Uuid::new_v4(), SubscriberClass::Required);
    let binding_id = Uuid::new_v4();
    for mode in [None, Some(PolicyMode::Audit), Some(PolicyMode::Observe)] {
        let error = backend
            .apply(ApplyPolicy {
                binding_id,
                agent_id: "structured-kernel-test".into(),
                session_id: None,
                root_pid: worker.pid(),
                process_start_time: worker.start_time(),
                policy_id: "structured-classifier-kernel".into(),
                policy_revision: "1".into(),
                policy_dsl: String::new(),
                policy_mode: mode,
                file_protection_policy: Some(FileProtectionPolicy {
                    version: FILE_PROTECTION_POLICY_VERSION,
                    topology_mode: FileProtectionTopologyMode::StaticAtApply,
                    targets: vec![protected(
                        &write_only,
                        FileProtectionTargetKind::ExactFile,
                        true,
                        true,
                        vec![],
                    )],
                }),
            })
            .expect_err("non-enforcing structured request must fail");
        assert!(matches!(error, BackendError::CompileFailure(message)
            if message.contains("requires explicit policy_mode=enforce")));
        assert!(backend.bindings().expect("no partial binding").is_empty());
        assert_eq!(worker.run("write", &[TreeFiles::text(&write_only)]), "ok");
    }
    let request = ApplyPolicy {
        binding_id,
        agent_id: "structured-kernel-test".into(),
        session_id: None,
        root_pid: worker.pid(),
        process_start_time: worker.start_time(),
        policy_id: "structured-classifier-kernel".into(),
        policy_revision: "1".into(),
        policy_dsl: String::new(),
        policy_mode: Some(PolicyMode::Enforce),
        file_protection_policy: Some(FileProtectionPolicy {
            version: FILE_PROTECTION_POLICY_VERSION,
            topology_mode: FileProtectionTopologyMode::StaticAtApply,
            targets: vec![
                protected(
                    &exact,
                    FileProtectionTargetKind::ExactFile,
                    true,
                    false,
                    vec![],
                ),
                protected(
                    &files.root,
                    FileProtectionTargetKind::DirectoryTree,
                    true,
                    true,
                    vec![
                        FileProtectionExclusion {
                            path: TreeFiles::text(&exact_exclusion).into(),
                            kind: FileProtectionExclusionKind::ExactEntry,
                        },
                        FileProtectionExclusion {
                            path: TreeFiles::text(&excluded).into(),
                            kind: FileProtectionExclusionKind::DirectorySubtree,
                        },
                        FileProtectionExclusion {
                            path: TreeFiles::text(&future_excluded_dir).into(),
                            kind: FileProtectionExclusionKind::DirectorySubtree,
                        },
                    ],
                ),
                protected(
                    &authored_alias_tree,
                    FileProtectionTargetKind::DirectoryTree,
                    true,
                    true,
                    vec![],
                ),
                protected(
                    &nested_direct,
                    FileProtectionTargetKind::ExactFile,
                    true,
                    true,
                    vec![],
                ),
                protected(
                    &overlap,
                    FileProtectionTargetKind::DirectoryTree,
                    true,
                    false,
                    vec![],
                ),
                protected(
                    &second_root,
                    FileProtectionTargetKind::DirectoryTree,
                    true,
                    false,
                    vec![],
                ),
                protected(
                    &write_only,
                    FileProtectionTargetKind::ExactFile,
                    false,
                    true,
                    vec![],
                ),
                protected(
                    &ordinary_out_of_scope,
                    FileProtectionTargetKind::ExactFile,
                    false,
                    true,
                    vec![],
                ),
                protected(
                    &deep_exact,
                    FileProtectionTargetKind::ExactFile,
                    true,
                    true,
                    vec![],
                ),
                protected(
                    &deep_root,
                    FileProtectionTargetKind::DirectoryTree,
                    true,
                    true,
                    vec![],
                ),
            ],
        }),
    };
    let error = backend
        .apply(request.clone())
        .expect_err("held writable descriptors must reject apply");
    assert!(
        matches!(&error, BackendError::PreexistingWritableFd { path, .. }
            if path == TreeFiles::text(&write_only)
                || path == TreeFiles::text(&ordinary_out_of_scope)),
        "{error:?}"
    );
    assert!(backend.bindings().expect("no partial binding").is_empty());
    assert_eq!(
        worker.run("write", &[TreeFiles::text(&write_only)]),
        "ok",
        "a rejected apply must not leave kernel state behind"
    );
    for path in [&write_only, &ordinary_out_of_scope] {
        assert_eq!(worker.run("closefd", &[TreeFiles::text(path)]), "ok");
    }
    let binding = backend
        .apply(request)
        .expect("apply structured classifier policy");
    assert!(binding.domain_id.is_some());

    assert_eq!(worker.run("read", &[TreeFiles::text(&exact)]), "ok");
    assert_eq!(worker.run("write", &[TreeFiles::text(&exact)]), "ok");
    // Exact write targets carry an inode write guard, so a writable
    // descriptor cannot be obtained after activation either. Writes through
    // a descriptor are covered by the tree entry opened below.
    assert_eq!(
        worker.run("openfd", &[TreeFiles::text(&write_only)]),
        "errno=1"
    );
    assert_eq!(worker.run("read", &[TreeFiles::text(&write_only)]), "ok");
    assert_eq!(
        worker.run("write", &[TreeFiles::text(&write_only)]),
        "errno=1"
    );
    assert_eq!(
        worker.run("pwrite", &[TreeFiles::text(&write_only)]),
        "errno=1"
    );
    // The exact target's inode write guard follows every name of the inode;
    // a tree entry is classified by path, so its outside alias stays writable.
    for (protected_path, outside_link, alias_writable) in [
        (&write_only, &write_hardlink, false),
        (&tree_entry, &tree_hardlink, true),
    ] {
        let identity = fs::metadata(protected_path)
            .expect("protected hardlink inode")
            .ino();
        for operation in ["write", "pwrite"] {
            let before = fs::read(protected_path).expect("protected content before alias write");
            assert_eq!(
                worker.run(operation, &[TreeFiles::text(outside_link)]),
                if alias_writable { "ok" } else { "errno=1" },
                "{operation} through {}",
                outside_link.display()
            );
            assert_eq!(
                fs::metadata(protected_path)
                    .expect("protected inode after write")
                    .ino(),
                identity
            );
            assert_eq!(
                fs::read(protected_path).expect("protected content after alias write") != before,
                alias_writable
            );
            assert_eq!(
                worker.run(operation, &[TreeFiles::text(protected_path)]),
                "errno=1"
            );
        }
        assert_eq!(worker.run("unlink", &[TreeFiles::text(outside_link)]), "ok");
        assert!(protected_path.exists());
    }
    let old_write_inode = fs::metadata(&write_only)
        .expect("original exact write inode")
        .ino();
    fs::remove_file(&write_only).expect("replace exact write target");
    fs::write(&write_only, b"replacement").expect("recreate exact write target");
    assert_ne!(
        fs::metadata(&write_only)
            .expect("replacement write inode")
            .ino(),
        old_write_inode
    );
    for operation in ["write", "pwrite"] {
        assert_eq!(
            worker.run(operation, &[TreeFiles::text(&write_only)]),
            "errno=1"
        );
        assert_eq!(
            worker.run(operation, &[TreeFiles::text(&bind_alias.join("existing"))]),
            "errno=1"
        );
    }
    assert_eq!(
        worker.run("write", &[TreeFiles::text(&ordinary_out_of_scope)]),
        "errno=1"
    );
    // Content-loss entries beyond write(2) are mediated for exact targets.
    for operation in ["truncate", "otrunc", "mmap_write", "openfd"] {
        assert_eq!(
            worker.run(operation, &[TreeFiles::text(&ordinary_out_of_scope)]),
            "errno=1",
            "{operation} on an exact ordinary-write target"
        );
    }
    assert_eq!(
        worker.run(
            "unlink",
            &[TreeFiles::text(&external_mount_source.join("entry"))]
        ),
        "errno=1"
    );
    for operation in ["write", "pwrite", "unlink"] {
        assert_eq!(
            worker.run(
                operation,
                &[TreeFiles::text(&alias_mount_source.join("entry"))]
            ),
            "errno=1",
            "the backing source of a submount below an intermediate-symlink target must be registered"
        );
    }
    assert_eq!(worker.run("unlink", &[TreeFiles::text(&exact)]), "errno=1");
    let replacement = files.outside.join("replacement");
    fs::write(&replacement, b"replacement").expect("replacement source");
    assert_eq!(
        worker.run(
            "rename",
            &[TreeFiles::text(&replacement), TreeFiles::text(&exact)]
        ),
        "errno=1"
    );
    let hardlink = files.outside.join("exact-hardlink");
    fs::hard_link(&exact, &hardlink).expect("exact external hardlink");
    assert_eq!(worker.run("unlink", &[TreeFiles::text(&hardlink)]), "ok");
    let old_delete_inode = fs::metadata(&exact)
        .expect("original exact delete inode")
        .ino();
    fs::remove_file(&exact).expect("replace exact delete target");
    fs::write(&exact, b"replacement inode").expect("recreate exact delete target");
    assert_ne!(
        fs::metadata(&exact)
            .expect("replacement delete inode")
            .ino(),
        old_delete_inode
    );
    assert_eq!(worker.run("unlink", &[TreeFiles::text(&exact)]), "errno=1");
    let exact_parent_alias = files.outer.join("outside-alias");
    std::os::unix::fs::symlink(&exact_parent, &exact_parent_alias)
        .expect("create exact parent alias");
    assert_eq!(
        worker.run(
            "unlink",
            &[TreeFiles::text(&exact_parent_alias.join("exact"))]
        ),
        "errno=1"
    );
    fs::remove_file(&exact_parent_alias).expect("remove exact parent alias");
    let exact_exchange = files.outside.join("exact-exchange");
    fs::write(&exact_exchange, b"outside").expect("exact exchange peer");
    for paths in [[&exact, &exact_exchange], [&exact_exchange, &exact]] {
        assert_eq!(
            worker.run(
                "exchange",
                &[TreeFiles::text(paths[0]), TreeFiles::text(paths[1])]
            ),
            "errno=1"
        );
    }
    let renamed_exact_parent = files.outer.join("exact-parent-renamed");
    assert_eq!(
        worker.run(
            "rename",
            &[
                TreeFiles::text(&exact_parent),
                TreeFiles::text(&renamed_exact_parent)
            ]
        ),
        "errno=1"
    );

    let created_empty = files.root.join("created-empty");
    assert_eq!(
        worker.run("create_empty", &[TreeFiles::text(&created_empty)]),
        "ok",
        "entry creation without initialization writes remains allowed"
    );
    assert_eq!(worker.run("read", &[TreeFiles::text(&created_empty)]), "ok");
    assert_eq!(
        worker.run("openfd", &[TreeFiles::text(&created_empty)]),
        "ok"
    );
    assert_eq!(
        worker.run("writefd", &[TreeFiles::text(&created_empty)]),
        "errno=1"
    );
    assert_eq!(
        worker.run("pwritefd", &[TreeFiles::text(&created_empty)]),
        "errno=1"
    );
    assert_eq!(
        worker.run("write", &[TreeFiles::text(&created_empty)]),
        "errno=1"
    );
    assert_eq!(
        worker.run("pwrite", &[TreeFiles::text(&created_empty)]),
        "errno=1"
    );
    let future = files.root.join("future");
    assert_eq!(
        worker.run("touch", &[TreeFiles::text(&future)]),
        "errno=1",
        "the create may succeed but its initialization write must not"
    );
    assert_eq!(worker.run("read", &[TreeFiles::text(&future)]), "ok");
    assert_eq!(worker.run("unlink", &[TreeFiles::text(&future)]), "errno=1");
    assert_eq!(
        worker.run("unlink", &[TreeFiles::text(&bind_alias.join("future"))]),
        "errno=1"
    );
    let empty = files.root.join("empty-structured");
    assert_eq!(worker.run("mkdir", &[TreeFiles::text(&empty)]), "ok");
    assert_eq!(worker.run("rmdir", &[TreeFiles::text(&empty)]), "errno=1");
    assert_eq!(
        worker.run("rmdir", &[TreeFiles::text(&files.root)]),
        "errno=1"
    );

    assert_eq!(
        worker.run("write", &[TreeFiles::text(&exact_exclusion)]),
        "ok"
    );
    assert_eq!(
        worker.run("pwrite", &[TreeFiles::text(&exact_exclusion)]),
        "ok"
    );
    assert_eq!(
        worker.run("unlink", &[TreeFiles::text(&exact_exclusion)]),
        "ok"
    );
    assert_eq!(
        worker.run("touch", &[TreeFiles::text(&exact_exclusion)]),
        "ok"
    );
    assert_eq!(
        worker.run("unlink", &[TreeFiles::text(&exact_exclusion)]),
        "ok"
    );
    let exclusion_replacement = files.outside.join("exclusion-replacement");
    fs::write(&exclusion_replacement, b"replacement").expect("exclusion replacement");
    assert_eq!(
        worker.run(
            "rename",
            &[
                TreeFiles::text(&exclusion_replacement),
                TreeFiles::text(&exact_exclusion),
            ]
        ),
        "ok"
    );
    let moved_exclusion = files.outside.join("moved-exclusion");
    assert_eq!(
        worker.run(
            "rename",
            &[
                TreeFiles::text(&exact_exclusion),
                TreeFiles::text(&moved_exclusion),
            ]
        ),
        "ok"
    );
    assert_eq!(
        worker.run(
            "rename",
            &[
                TreeFiles::text(&moved_exclusion),
                TreeFiles::text(&exact_exclusion),
            ]
        ),
        "ok"
    );
    let excluded_future = excluded.join("future");
    assert_eq!(
        worker.run("touch", &[TreeFiles::text(&excluded_future)]),
        "ok"
    );
    assert_eq!(
        worker.run("pwrite", &[TreeFiles::text(&excluded_future)]),
        "ok"
    );
    assert_eq!(
        worker.run("unlink", &[TreeFiles::text(&excluded_future)]),
        "ok"
    );
    assert_eq!(
        worker.run("mkdir", &[TreeFiles::text(&future_excluded_dir)]),
        "ok"
    );
    let future_excluded_child = future_excluded_dir.join("child");
    assert_eq!(
        worker.run("touch", &[TreeFiles::text(&future_excluded_child)]),
        "ok"
    );
    assert_eq!(
        worker.run("unlink", &[TreeFiles::text(&future_excluded_child)]),
        "ok"
    );
    assert_eq!(
        worker.run("rmdir", &[TreeFiles::text(&future_excluded_dir)]),
        "ok"
    );
    assert_eq!(worker.run("read", &[TreeFiles::text(&nested_direct)]), "ok");
    assert_eq!(
        worker.run("write", &[TreeFiles::text(&nested_direct)]),
        "errno=1",
        "an explicit write target must override its ancestor exclusion"
    );
    assert_eq!(
        worker.run("pwrite", &[TreeFiles::text(&nested_direct)]),
        "errno=1"
    );
    assert_eq!(
        worker.run("unlink", &[TreeFiles::text(&nested_direct)]),
        "errno=1"
    );
    assert_eq!(worker.run("write", &[TreeFiles::text(&overlap_file)]), "ok");
    assert_eq!(
        worker.run("unlink", &[TreeFiles::text(&overlap_file)]),
        "errno=1"
    );
    assert_eq!(
        worker.run("write", &[TreeFiles::text(&delete_only_file)]),
        "ok",
        "delete-only targets must permit ordinary writes"
    );
    assert_eq!(
        worker.run("pwrite", &[TreeFiles::text(&delete_only_file)]),
        "ok"
    );
    assert_eq!(
        worker.run("unlink", &[TreeFiles::text(&delete_only_file)]),
        "errno=1"
    );

    let cross = files.root.join("cross-root");
    fs::write(&cross, b"cross").expect("cross-root source");
    assert_eq!(
        worker.run(
            "rename",
            &[
                TreeFiles::text(&cross),
                TreeFiles::text(&second_root.join("cross-root"))
            ]
        ),
        "ok"
    );
    let protected_to_excluded = files.root.join("protected-to-excluded");
    fs::write(&protected_to_excluded, b"protected").expect("protected move source");
    assert_eq!(
        worker.run(
            "rename",
            &[
                TreeFiles::text(&protected_to_excluded),
                TreeFiles::text(&excluded.join("protected-to-excluded")),
            ]
        ),
        "errno=1"
    );
    let excluded_to_protected = excluded.join("excluded-to-protected");
    fs::write(&excluded_to_protected, b"excluded").expect("excluded move source");
    assert_eq!(
        worker.run(
            "rename",
            &[
                TreeFiles::text(&excluded_to_protected),
                TreeFiles::text(&files.root.join("excluded-to-protected")),
            ]
        ),
        "ok"
    );
    let protected_exchange = files.root.join("exchange");
    let second_exchange = second_root.join("exchange");
    fs::write(&protected_exchange, b"one").expect("exchange one");
    fs::write(&second_exchange, b"two").expect("exchange two");
    assert_eq!(
        worker.run(
            "exchange",
            &[
                TreeFiles::text(&protected_exchange),
                TreeFiles::text(&second_exchange),
            ]
        ),
        "ok"
    );
    let outside_exchange = files.outside.join("exchange");
    fs::write(&outside_exchange, b"outside").expect("outside exchange");
    for paths in [
        [&protected_exchange, &outside_exchange],
        [&outside_exchange, &protected_exchange],
    ] {
        assert_eq!(
            worker.run(
                "exchange",
                &[TreeFiles::text(paths[0]), TreeFiles::text(paths[1])]
            ),
            "errno=1"
        );
    }
    let excluded_exchange = excluded.join("exchange");
    fs::write(&excluded_exchange, b"excluded").expect("excluded exchange");
    for paths in [
        [&protected_exchange, &excluded_exchange],
        [&excluded_exchange, &protected_exchange],
    ] {
        assert_eq!(
            worker.run(
                "exchange",
                &[TreeFiles::text(paths[0]), TreeFiles::text(paths[1])]
            ),
            "errno=1"
        );
    }

    let mut deep = files.root.clone();
    for depth in 1..=260 {
        deep = deep.join("d");
        assert_eq!(worker.run("mkdir", &[TreeFiles::text(&deep)]), "ok");
        if [254, 255, 260].contains(&depth) {
            let entry = deep.join("entry");
            fs::write(&entry, b"depth fixture").expect("depth file");
            for operation in ["write", "pwrite"] {
                assert_eq!(
                    worker.run(operation, &[TreeFiles::text(&entry)]),
                    if depth == 254 { "errno=1" } else { "ok" },
                    "bounded ancestry at depth {depth} for {operation}"
                );
            }
            assert_eq!(
                worker.run("unlink", &[TreeFiles::text(&entry)]),
                "errno=1",
                "delete remains fail-closed at depth {depth}"
            );
        }
    }
    for entry in [&deep_exact, &deep_child] {
        for operation in ["write", "pwrite", "unlink"] {
            assert_eq!(
                worker.run(operation, &[TreeFiles::text(entry)]),
                "errno=1",
                "deep explicit target or nearby root must still match"
            );
        }
    }

    let mut target_paths: Vec<_> = binding
        .request
        .file_protection_policy
        .as_ref()
        .unwrap()
        .targets
        .iter()
        .map(|target| &target.path)
        .collect();
    target_paths.sort();
    let rule_for = |path: &std::path::Path| {
        let index = target_paths
            .iter()
            .position(|target| target.as_str() == TreeFiles::text(path))
            .unwrap();
        format!("file-protection-target-{}", index + 1)
    };
    let observed: Vec<_> = events.try_iter().collect();
    for (operation, path) in [
        ("unlink", &exact),
        ("ordinary_write", &write_only),
        ("rmdir", &files.root),
    ] {
        let rule = rule_for(path);
        assert!(
            observed.iter().any(|event| {
                event.operation == operation
                    && event.blocked
                    && event.binding_id == binding_id
                    && event.rule_id.as_deref() == Some(rule.as_str())
            }),
            "{operation} denials must retain the matched target rule"
        );
    }
    backend
        .detach(binding_id)
        .expect("detach structured binding");
    for operation in ["openfd", "ftruncatefd"] {
        assert_eq!(
            worker.run(operation, &[TreeFiles::text(&ordinary_out_of_scope)]),
            "ok",
            "{operation} after detach"
        );
    }
    assert_eq!(worker.run("write", &[TreeFiles::text(&write_only)]), "ok");
    assert_eq!(worker.run("unlink", &[TreeFiles::text(&exact)]), "ok");
}

fn file_guard() {
    let files = Files::new("agent-file-guard");
    let source = files.source();
    let mut worker = Worker::spawn(&source);
    let backend = ActPlaneBackend::open().expect("file guard runtime");
    assert!(
        backend
            .health()
            .expect("health")
            .capabilities
            .file_delete_guard
    );
    let events = backend.subscribe(Uuid::new_v4(), SubscriberClass::Required);
    let binding_id = Uuid::new_v4();
    backend.apply(ApplyPolicy {
        binding_id,
        agent_id: "inode-test".into(),
        session_id: None,
        root_pid: worker.pid(),
        process_start_time: worker.start_time(),
        policy_id: "inode-guard".into(),
        policy_revision: "1".into(),
        policy_dsl: format!(
            "source AGENT = exec \"**\"\nrule unrelated:\nnotify open file \"/tmp/never-matches\" if AGENT\nbecause \"unrelated\"\nrule protected:\nblock unlink file \"{source}\" if AGENT\nbecause \"keep fixture\"\n"
        ),
        policy_mode: Some(PolicyMode::Enforce),
        file_protection_policy: None,
    }).expect("apply file guard");
    for operation in ["unlink", "rename"] {
        assert_eq!(worker.run(operation), "errno=1");
        assert!(PathBuf::from(&source).exists());
        let event = events
            .recv_timeout(Duration::from_secs(3))
            .expect("guard audit event");
        assert_eq!(event.operation, operation);
        assert_eq!(event.target, source);
        assert_eq!(event.rule_id.as_deref(), Some("protected"));
        assert_eq!(event.reason.as_deref(), Some("keep fixture"));
        assert!(event.blocked);
    }
    let unguarded_path = files.root.join("outside");
    fs::hard_link(&source, &unguarded_path).expect("outside-domain hardlink");
    fs::remove_file(&unguarded_path).expect("unbound caller is not blocked");
    backend.detach(binding_id).expect("detach guard");
    assert_eq!(worker.run("unlink"), "ok");
    assert!(events.recv_timeout(Duration::from_millis(250)).is_err());
}

fn receive_chain(events: &Receiver<SecurityEvent>, source: &str) {
    let mut found_source = false;
    let mut found_taint = false;
    let mut found_network = false;
    for _ in 0..12 {
        let event = events
            .recv_timeout(Duration::from_secs(3))
            .expect("credential security event");
        assert_ne!(
            event.identity.process_start_time, 0,
            "credential event identity must include a kernel-derived start time"
        );
        match event.kind {
            SecurityEventKind::FileAction(action) => {
                assert_eq!(action.path, source);
                assert_eq!(action.operation, "open");
                found_source = true;
            }
            SecurityEventKind::TaintTransition(taint) => {
                assert_ne!(taint.source_process_start_time, 0);
                assert_ne!(taint.target_process_start_time, 0);
                found_taint = true;
            }
            SecurityEventKind::NetworkAction(_) => found_network = true,
            SecurityEventKind::EnforcementState(state) => {
                panic!("unexpected runtime state: {state:?}")
            }
            SecurityEventKind::PolicyDecision(decision) => {
                assert!(!decision.blocked);
                assert_eq!(decision.mode, PolicyMode::Audit);
                assert!(found_source && found_taint && found_network);
                return;
            }
        }
    }
    panic!("missing credential decision");
}

fn credentials(read_operation: &str) {
    let files = Files::new("credential-exfiltration");
    let source = files.source();
    let mut worker = Worker::spawn(&source);
    let backend = ActPlaneBackend::open().expect("credential runtime");
    let events = backend.subscribe_security_events();
    let binding_id = Uuid::new_v4();
    backend
        .apply_credential_policy(ApplyCredentialPolicy {
            binding_id,
            agent_id: "inode-test".into(),
            session_id: None,
            root_pid: worker.pid(),
            process_start_time: worker.start_time(),
            policy: CredentialExfiltrationPolicy {
                policy_id: "credential-fixture".into(),
                revision: 1,
                source_patterns: vec![source.clone()],
                trusted_endpoints: vec!["9.9.9.9".into()],
                taint_label: "CREDENTIAL".into(),
                taint_ttl_secs: 900,
                destination_scope: DestinationScope::PublicIpv4,
                mode: PolicyMode::Audit,
            },
        })
        .expect("apply credential policy");
    assert_eq!(worker.run("connect 8.8.8.8"), "ok");
    assert!(events.recv_timeout(Duration::from_millis(250)).is_err());
    {
        let mut unbound = Worker::spawn(&source);
        assert_eq!(unbound.run(read_operation), "ok");
        assert_eq!(unbound.run("connect 8.8.8.8"), "ok");
        assert!(events.recv_timeout(Duration::from_millis(250)).is_err());
    }
    assert_eq!(worker.run(read_operation), "ok");
    assert_eq!(worker.run("connect 9.9.9.9"), "ok");
    assert_eq!(worker.run("connect 127.0.0.1"), "ok");
    assert!(events.recv_timeout(Duration::from_millis(250)).is_err());
    assert_eq!(worker.run("connect 8.8.8.8"), "ok");
    receive_chain(&events, &source);
    backend
        .detach(binding_id)
        .expect("detach credential policy");
    while events.try_recv().is_ok() {}
    assert_eq!(worker.run("read"), "ok");
    assert_eq!(worker.run("connect 8.8.8.8"), "ok");
    assert!(events.recv_timeout(Duration::from_millis(250)).is_err());
    assert_eq!(worker.run("unlink"), "ok");
}

#[test]
#[ignore = "requires root, active BPF LSM, unlimited memlock, and mount namespaces"]
fn private_tmp_credential_binding_on_live_kernel() {
    let files = Files::new("credential-exfiltration");
    let root = files.root.to_str().expect("ASCII fixture root");
    let source = format!("{root}/{}", "s".repeat(63 - root.len() - 1));
    assert_eq!(source.len(), 63);
    let worker = Worker::spawn_private_tmp(&source);
    assert!(!PathBuf::from(&source).exists());

    let backend = ActPlaneBackend::open().expect("credential runtime");
    let binding = backend
        .apply_credential_policy(ApplyCredentialPolicy {
            binding_id: Uuid::new_v4(),
            agent_id: "inode-test".into(),
            session_id: None,
            root_pid: worker.pid(),
            process_start_time: worker.start_time(),
            policy: CredentialExfiltrationPolicy {
                policy_id: "private-tmp-credential-fixture".into(),
                revision: 1,
                source_patterns: vec![source],
                trusted_endpoints: vec![],
                taint_label: "CREDENTIAL".into(),
                taint_ttl_secs: 900,
                destination_scope: DestinationScope::PublicIpv4,
                mode: PolicyMode::Audit,
            },
        })
        .expect("apply credential policy through the target mount namespace");
    assert_eq!(binding.state, BindingState::Enforced);
    backend
        .detach(binding.request.binding_id)
        .expect("detach credential policy");
}

fn private_tmp_file_guard() {
    let files = Files::new("agent-file-guard");
    let root = files.root.to_str().expect("ASCII fixture root");
    let nested = format!("{root}/ns/keep");
    assert!(nested.len() <= 63);
    let mut worker = Worker::spawn_private_tmp(&nested);
    // `files.root` exists in the enforcer's /tmp with a distinct host inode,
    // while `files.root/ns` exists only inside the worker's private /tmp tmpfs.
    assert!(files.root.exists());
    assert!(!files.root.join("ns").exists());

    let backend = ActPlaneBackend::open().expect("file guard runtime");
    let health = backend.health().expect("health");
    assert!(health.capabilities.file_delete_guard);
    let events = backend.subscribe(Uuid::new_v4(), SubscriberClass::Required);
    let binding_id = Uuid::new_v4();
    let binding = backend
        .apply(ApplyPolicy {
            binding_id,
            agent_id: "inode-test".into(),
            session_id: None,
            root_pid: worker.pid(),
            process_start_time: worker.start_time(),
            policy_id: "private-tmp-inode-guard".into(),
            policy_revision: "1".into(),
            policy_dsl: format!(
                "source AGENT = exec \"**\"\nrule protected:\nblock unlink file \"{nested}\" if AGENT\nbecause \"keep private-tmp fixture\"\n"
            ),
            policy_mode: Some(PolicyMode::Enforce),
            file_protection_policy: None,
        })
        .expect("apply file guard through target mount namespace");
    assert_eq!(binding.state, BindingState::Enforced);

    for operation in ["unlink", "rename"] {
        assert_eq!(
            worker.run(operation),
            "errno=1",
            "{operation} must be denied inside target private /tmp mount namespace"
        );
    }
    if health.capabilities.file_delete_guard_mode.as_deref() == Some("inode") {
        for operation in ["renameparent", "renameroot"] {
            assert_eq!(
                worker.run(operation),
                "errno=1",
                "{operation} must be denied on target mount namespace ancestor inode"
            );
        }
    }

    backend
        .detach(binding_id)
        .expect("detach private-tmp guard");
    while events.try_recv().is_ok() {}
    assert_eq!(worker.run("renameparent"), "ok");
}

#[test]
#[ignore = "requires root, active BPF LSM, unlimited memlock, and --test-threads=1"]
fn file_guard_on_live_kernel() {
    file_guard();
    private_tmp_file_guard();
}

#[test]
#[ignore = "requires root, active BPF LSM, unlimited memlock, and --test-threads=1"]
fn credential_events_on_live_kernel() {
    for read_operation in ["read", "readfd", "mmap"] {
        credentials(read_operation);
    }
}

fn tree_read_policy(
    worker: &TreeWorker,
    root: &std::path::Path,
    public: &std::path::Path,
) -> ApplyPolicy {
    ApplyPolicy {
        binding_id: Uuid::new_v4(),
        agent_id: "tree-read-test".into(),
        session_id: None,
        root_pid: worker.pid(),
        process_start_time: worker.start_time(),
        policy_id: "tree-deny-read".into(),
        policy_revision: "1".into(),
        policy_dsl: String::new(),
        policy_mode: Some(PolicyMode::Enforce),
        file_protection_policy: Some(FileProtectionPolicy {
            version: FILE_PROTECTION_POLICY_VERSION,
            topology_mode: FileProtectionTopologyMode::StaticAtApply,
            targets: vec![FileProtectionTarget {
                path: TreeFiles::text(root).into(),
                kind: FileProtectionTargetKind::DirectoryTree,
                protections: FileProtections {
                    delete: false,
                    ordinary_write: false,
                    read: true,
                },
                exclusions: vec![FileProtectionExclusion {
                    path: TreeFiles::text(public).into(),
                    kind: FileProtectionExclusionKind::DirectorySubtree,
                }],
            }],
        }),
    }
}

#[test]
#[ignore = "requires root, active BPF LSM, unlimited memlock, and --test-threads=1"]
fn directory_tree_read_protection_on_live_kernel() {
    let files = TreeFiles::new();
    let public = files.root.join("public");
    fs::create_dir(&public).expect("excluded public subtree");
    fs::write(public.join("readme"), b"public").expect("public entry");
    let existing = files.root.join("existing");
    let nested = files.root.join("nested/child");
    let marker = files.outside.join("marker");
    let mut worker = TreeWorker::spawn_private_mount();
    let bind_alias = files.outside.join("bind-alias");
    assert_eq!(
        worker.run(
            "bind",
            &[TreeFiles::text(&files.root), TreeFiles::text(&bind_alias)]
        ),
        "ok"
    );
    let mount_source = files.outside.join("mount-source");
    let submount = files.root.join("nested/mounted");
    fs::create_dir(&mount_source).expect("submount source");
    fs::write(mount_source.join("entry"), b"mounted").expect("submount entry");
    assert_eq!(
        worker.run(
            "bind",
            &[TreeFiles::text(&mount_source), TreeFiles::text(&submount)]
        ),
        "ok"
    );
    assert_eq!(
        worker.run("openfd", &[TreeFiles::text(&existing)]),
        "ok",
        "the descriptor must predate policy activation"
    );

    let backend = ActPlaneBackend::open().expect("tree read runtime");
    let capabilities = backend.health().expect("tree read health").capabilities;
    assert!(capabilities.file_read_protection);
    assert!(capabilities.directory_tree_read_protection);

    // A second name outside the tree would bypass name-based classification.
    let linked = files.root.join("linked");
    let outside_alias = files.outside.join("linked-alias");
    fs::write(&linked, b"linked").expect("linked fixture");
    fs::hard_link(&linked, &outside_alias).expect("pre-existing outside hard link");
    let error = backend
        .apply(tree_read_policy(&worker, &files.root, &public))
        .expect_err("hard-linked tree entry must reject apply");
    assert!(error.to_string().contains("hard links"), "{error}");
    assert!(backend.bindings().expect("bindings").is_empty());
    fs::remove_file(&outside_alias).expect("drop the outside alias");

    // A mapping made through a bind alias is invisible to prefix matching of
    // /proc/<pid>/maps; the walked file identities must still reject it.
    let alias_existing = bind_alias.join("existing");
    assert_eq!(
        worker.run("holdmap", &[TreeFiles::text(&alias_existing)]),
        "ok"
    );
    let error = backend
        .apply(tree_read_policy(&worker, &files.root, &public))
        .expect_err("a mapping through a bind alias must reject apply");
    assert!(
        error.to_string().contains("pre-existing mapping"),
        "{error}"
    );
    assert!(backend.bindings().expect("bindings").is_empty());
    assert_eq!(
        worker.run("dropmaps", &[TreeFiles::text(&alias_existing)]),
        "ok"
    );

    let events = backend.subscribe(Uuid::new_v4(), SubscriberClass::Required);
    let binding = backend
        .apply(tree_read_policy(&worker, &files.root, &public))
        .expect("apply directory-tree read policy");
    assert_eq!(binding.state, BindingState::Enforced);

    let created = files.root.join("nested/created-after-apply");
    fs::write(&created, b"created").expect("unbound create after apply");
    let moved_in = files.root.join("moved-in");
    let incoming = files.outside.join("incoming");
    fs::write(&incoming, b"incoming").expect("outside entry");
    fs::rename(&incoming, &moved_in).expect("unbound move into the tree");
    let alias_entry = bind_alias.join("existing");
    let submount_entry = submount.join("entry");
    for path in [
        &existing,
        &nested,
        &created,
        &moved_in,
        &alias_entry,
        &submount_entry,
    ] {
        for operation in ["read", "mmap_read"] {
            assert_eq!(
                worker.run(operation, &[TreeFiles::text(path)]),
                "errno=1",
                "{operation} {}",
                path.display()
            );
        }
    }
    assert_eq!(
        worker.run("readfd", &[TreeFiles::text(&existing)]),
        "errno=1",
        "descriptors held before apply are mediated per read"
    );
    let event = events
        .recv_timeout(Duration::from_secs(5))
        .expect("read violation evidence");
    assert_eq!(event.operation, "read");
    assert!(event.blocked);
    assert_eq!(event.binding_id, binding.request.binding_id);
    assert_eq!(event.policy_revision, "1");
    assert_eq!(event.rule_id.as_deref(), Some("file-protection-target-1"));
    let reason = event.reason.expect("reason names the protected root");
    assert!(reason.contains("directory_tree"), "{reason}");
    assert!(reason.contains(TreeFiles::text(&files.root)), "{reason}");

    for path in [public.join("readme"), marker.clone()] {
        assert_eq!(
            worker.run("read", &[TreeFiles::text(&path)]),
            "ok",
            "{}",
            path.display()
        );
    }
    assert_eq!(
        worker.run("write", &[TreeFiles::text(&existing)]),
        "ok",
        "read protection must not deny writes"
    );
    assert!(fs::read(&nested).is_ok(), "unbound processes keep access");
    assert_eq!(
        worker.run(
            "link",
            &[
                TreeFiles::text(&existing),
                TreeFiles::text(&files.outside.join("new-alias"))
            ]
        ),
        "errno=1"
    );
    assert_eq!(
        worker.run(
            "rename",
            &[
                TreeFiles::text(&nested),
                TreeFiles::text(&files.outside.join("escaped"))
            ]
        ),
        "errno=1"
    );

    backend
        .detach(binding.request.binding_id)
        .expect("detach tree read binding");
    assert_eq!(worker.run("read", &[TreeFiles::text(&existing)]), "ok");
    assert_eq!(worker.run("readfd", &[TreeFiles::text(&existing)]), "ok");
    backend.shutdown().expect("shutdown");
}

#[test]
#[ignore = "requires root, active BPF LSM, unlimited memlock, and --test-threads=1"]
fn structured_policy_classifier_on_live_kernel() {
    structured_policy_classifier();
    structured_write_only_policy_allows_deep_deletes();
}

#[path = "inode_runtime/namespace_coverage.rs"]
mod namespace_coverage;

#[path = "inode_runtime/pid_tree_rebind.rs"]
mod pid_tree_rebind;
