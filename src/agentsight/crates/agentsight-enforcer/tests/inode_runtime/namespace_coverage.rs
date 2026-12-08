//! 命名空间保护回归：仅绑定专用 helper，使用独立 BPF pin 目录。

use super::*;

const AGENT: &str = r#"
import ctypes, os, subprocess, sys
script, outer, private = sys.argv[1:]
if private == '1':
    assert ctypes.CDLL(None).mount(b'tmpfs', outer.encode(), b'tmpfs', 0, None) == 0
    os.makedirs(outer + '/protected/nested')
    os.makedirs(outer + '/outside')
    for name in ('protected/existing', 'protected/nested/child', 'outside/marker'):
        with open(outer + '/' + name, 'wb') as f: f.write(b'fixture')
os.makedirs(outer + '/protected/cache', exist_ok=True)
with open(outer + '/protected/cache/public', 'wb') as f: f.write(b'public')
os.makedirs(outer + '/outside/alias', exist_ok=True)
workers = {}
def worker(name):
    if name not in workers:
        workers[name] = subprocess.Popen(['python3', '-u', '-c', script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, universal_newlines=True)
    return workers[name]
p = worker('pre')
p.stdin.write('read\t' + outer + '/outside/marker\n'); p.stdin.flush()
assert p.stdout.readline().strip() == 'ok'
print('ready', flush=True)
for line in sys.stdin:
    if line.strip() == 'exit': break
    name, command = line.rstrip('\n').split('\t', 1)
    p = worker(name)
    p.stdin.write(command + '\n'); p.stdin.flush()
    print(p.stdout.readline().strip(), flush=True)
for p in workers.values():
    p.stdin.write('exit\n'); p.stdin.flush(); p.wait()
"#;

fn agent(files: &TreeFiles, private: bool) -> Worker {
    let mut command = Command::new("unshare");
    command.args([
        "--mount",
        "--propagation",
        "private",
        "python3",
        "-u",
        "-c",
        AGENT,
        TREE_WORKER,
    ]);
    command
        .arg(&files.outer)
        .arg(if private { "1" } else { "0" });
    Worker::spawn_command(&mut command)
}

fn operation(worker: &mut Worker, tool: &str, op: &str, path: &std::path::Path) -> String {
    worker.run(&format!("{tool}\t{op}\t{}", path.display()))
}

fn policy(worker: &Worker, files: &TreeFiles, tree: bool, read: bool) -> ApplyPolicy {
    let path = if tree {
        files.root.clone()
    } else {
        files.root.join("nested/child")
    };
    let mut request = read_policy(worker, TreeFiles::text(&path));
    let target = &mut request.file_protection_policy.as_mut().unwrap().targets[0];
    target.kind = if tree {
        FileProtectionTargetKind::DirectoryTree
    } else {
        FileProtectionTargetKind::ExactFile
    };
    target.protections = FileProtections {
        read,
        ordinary_write: true,
        delete: true,
    };
    if tree {
        target.exclusions = vec![FileProtectionExclusion {
            path: TreeFiles::text(&files.root.join("cache")).into(),
            kind: FileProtectionExclusionKind::DirectorySubtree,
        }];
    }
    request
}

fn adoption_coverage() {
    let files = TreeFiles::new();
    let mut worker = agent(&files, false);
    let mut unrelated = TreeWorker::spawn_private_mount();
    let mut other_command = Command::new("unshare");
    other_command.args(["--pid", "--fork", "--mount-proc", "python3"]);
    let mut other_pod = TreeWorker::spawn_command(&mut other_command);
    let backend = ActPlaneBackend::open().expect("isolated real kernel backend");
    let path = files.root.join("nested/child");
    let control = files.outside.join("marker");
    let mut latency = Vec::new();
    // 四次绑定足以覆盖精确文件与目录树，不执行全量或大数据压测。
    for tree in [false, true, false, true] {
        assert_eq!(operation(&mut worker, "pre", "read", &path), "ok");
        let request = policy(&worker, &files, tree, true);
        let begin = std::time::Instant::now();
        let binding = backend.apply(request).expect("bind existing process tree");
        latency.push(begin.elapsed().as_micros());
        assert_eq!(
            binding.state,
            BindingState::Enforced,
            "{:?}",
            binding.message
        );
        for tool in ["pre", "post"] {
            for op in ["read", "write", "unlink"] {
                assert_eq!(
                    operation(&mut worker, tool, op, &path),
                    "errno=1",
                    "{tool} {op}, tree={tree}"
                );
                assert_eq!(
                    operation(&mut worker, tool, op, &control),
                    "ok",
                    "unprotected {tool} {op}"
                );
                if op == "unlink" {
                    fs::write(&control, b"control").unwrap();
                }
            }
            if tree {
                assert_eq!(
                    operation(&mut worker, tool, "write", &files.root.join("cache/public")),
                    "ok"
                );
            }
        }
        assert_eq!(unrelated.run("read", &[TreeFiles::text(&path)]), "ok");
        assert_eq!(other_pod.run("read", &[TreeFiles::text(&path)]), "ok");
        backend
            .detach(binding.request.binding_id)
            .expect("remove policy");
        for tool in ["pre", "post"] {
            assert_eq!(operation(&mut worker, tool, "read", &path), "ok");
            assert_eq!(operation(&mut worker, tool, "write", &path), "ok");
        }
    }
    latency.sort_unstable();
    eprintln!(
        "bounded bind samples_us={latency:?}, p95_us={}",
        latency[latency.len() - 1]
    );
}

#[test]
#[ignore = "requires root, BPF LSM, private pins, and --test-threads=1"]
fn host_existing_and_new_tools_are_protected() {
    adoption_coverage();
}

#[test]
#[ignore = "requires root, BPF LSM, private pins, and --test-threads=1"]
fn pod_existing_and_new_tools_are_protected() {
    const CHILD: &str = "ACTPLANE_TEST_ADOPTION_COVERAGE_PIDNS";
    if std::env::var_os(CHILD).is_none() {
        let status = Command::new("unshare")
            .args(["--pid", "--fork", "--mount-proc"])
            .arg(std::env::current_exe().unwrap())
            .args([
                "namespace_coverage::pod_existing_and_new_tools_are_protected",
                "--exact",
                "--ignored",
                "--nocapture",
                "--test-threads=1",
            ])
            .env(CHILD, "1")
            .status()
            .unwrap();
        assert!(status.success(), "Pod process-tree enforcement failed");
        return;
    }
    adoption_coverage();
}

#[test]
#[ignore = "requires root, BPF LSM, private mount namespaces, and --test-threads=1"]
fn private_mount_write_preflight_and_alias_exclusions() {
    for missing in [true, false] {
        let files = TreeFiles::new();
        let mut worker = agent(&files, true);
        let private = format!("/proc/{}/root{}", worker.pid(), files.root.display());
        assert_ne!(
            fs::metadata(&files.root).unwrap().ino(),
            fs::metadata(&private).unwrap().ino()
        );
        if missing {
            fs::remove_dir_all(&files.root).unwrap();
        }
        let backend = ActPlaneBackend::open().expect("isolated real kernel backend");
        let path = files.root.join("nested/child");
        let control = files.outside.join("marker");
        for tree in [false, true] {
            let binding = backend
                .apply(policy(&worker, &files, tree, false))
                .expect("apply in target mount view");
            assert_eq!(
                binding.state,
                BindingState::Enforced,
                "{:?}",
                binding.message
            );
            assert_eq!(operation(&mut worker, "pre", "write", &path), "errno=1");
            assert_eq!(operation(&mut worker, "pre", "write", &control), "ok");
            if tree {
                let new = files.root.join("nested/added-after-bind");
                assert_eq!(operation(&mut worker, "pre", "create_empty", &new), "ok");
                assert_eq!(operation(&mut worker, "pre", "write", &new), "errno=1");
                assert_eq!(
                    operation(
                        &mut worker,
                        "pre",
                        "write",
                        &files.root.join("cache/public")
                    ),
                    "ok"
                );
            }
            backend.detach(binding.request.binding_id).unwrap();
        }
        let alias = files.outside.join("alias");
        assert_eq!(
            worker.run(&format!(
                "pre\tbind\t{}\t{}",
                files.root.display(),
                alias.display()
            )),
            "ok"
        );
        let alias_file = alias.join("nested/child");
        assert_eq!(operation(&mut worker, "pre", "openfd", &alias_file), "ok");
        assert!(matches!(
            backend.apply(policy(&worker, &files, true, false)),
            Err(BackendError::PreexistingWritableFd { .. })
        ));
        assert_eq!(operation(&mut worker, "pre", "closefd", &alias_file), "ok");
        let excluded = alias.join("cache/public");
        assert_eq!(operation(&mut worker, "pre", "openfd", &excluded), "ok");
        let binding = backend
            .apply(policy(&worker, &files, true, false))
            .expect("excluded alias fd must not block apply");
        assert_eq!(binding.state, BindingState::Enforced);
        assert_eq!(operation(&mut worker, "pre", "writefd", &excluded), "ok");
        assert_eq!(
            operation(&mut worker, "pre", "write", &alias_file),
            "errno=1"
        );
        backend.detach(binding.request.binding_id).unwrap();
        assert_eq!(operation(&mut worker, "pre", "closefd", &excluded), "ok");
    }
}
