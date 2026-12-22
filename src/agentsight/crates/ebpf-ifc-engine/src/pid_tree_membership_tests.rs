//! 使用未固定的独立内核表验证进程树归属；不加载 ActPlane 文件拦截程序。

use std::io::{BufRead, BufReader, Write};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::time::{Duration, Instant};

use libbpf_rs::{Map, MapFlags, ObjectBuilder};

use super::{read_procfs_start_time, resolve_process_identity, Path, ProcessIdentity};

const ACTOR: &str = r#"
import os, sys, threading
child = None
print(os.getpid(), flush=True)
for line in sys.stdin:
    command = line.strip()
    if command in ('fork', 'fork-tree'):
        def spawn():
            global child, grandchild
            r, w = os.pipe()
            reply, notify = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(w)
                os.close(reply)
                descendant = 0
                if command == 'fork-tree':
                    descendant = os.fork()
                    if descendant == 0:
                        os.close(notify)
                        os.read(r, 1)
                        os._exit(0)
                os.write(notify, str(descendant).encode())
                os.close(notify)
                os.read(r, 1)
                if descendant:
                    os.waitpid(descendant, 0)
                os._exit(0)
            os.close(r)
            os.close(notify)
            grandchild = int(os.read(reply, 32))
            os.close(reply)
            child = (pid, w)
        thread = threading.Thread(target=spawn)
        thread.start()
        thread.join()
        if grandchild:
            print(child[0], grandchild, flush=True)
        else:
            print(child[0], flush=True)
    elif command == 'reap':
        os.close(child[1])
        _, status = os.waitpid(child[0], 0)
        assert status == 0
        child = None
        print('reaped', flush=True)
    elif command == 'exec':
        thread = threading.Thread(target=lambda: os.execv(sys.executable,
            [sys.executable, '-u', '-c', 'import os,sys; print(os.getpid(), flush=True); sys.stdin.readline()']))
        thread.start()
        thread.join()
    elif command == 'leader-exit':
        import ctypes, time
        def hold_after_leader_exit():
            for _ in range(250):
                with open('/proc/self/stat') as stat:
                    if stat.read().rsplit(') ', 1)[1].split()[0] == 'Z':
                        print('leader-exited', flush=True)
                        sys.stdin.readline()
                        os._exit(0)
                time.sleep(.02)
            os._exit(2)
        threading.Thread(target=hold_after_leader_exit).start()
        libc = ctypes.CDLL(None)
        libc.pthread_exit.argtypes = [ctypes.c_void_p]
        libc.pthread_exit(None)
    else:
        raise ValueError(command)
"#;

struct Actor {
    child: Child,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
}

impl Actor {
    fn spawn() -> Self {
        let mut child = Command::new("python3")
            .args(["-u", "-c", ACTOR])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .expect("spawn fixture");
        let input = child.stdin.take().expect("fixture stdin");
        let output = BufReader::new(child.stdout.take().expect("fixture stdout"));
        Self {
            child,
            input,
            output,
        }
    }

    fn read(&mut self) -> String {
        let mut line = String::new();
        assert_ne!(self.output.read_line(&mut line).expect("fixture output"), 0);
        line.trim().to_owned()
    }

    fn command(&mut self, command: &str) -> String {
        writeln!(self.input, "{command}").expect("fixture command");
        self.input.flush().expect("flush fixture command");
        self.read()
    }
}

impl Drop for Actor {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn identity(pid: i32) -> ProcessIdentity {
    let path = format!("/proc/{pid}/stat");
    let start = read_procfs_start_time(Path::new(&path)).expect("fixture procfs identity");
    resolve_process_identity(pid, start).expect("fixture kernel identity")
}

fn key(tgid: i32, start: u64) -> [u8; 16] {
    let mut key = [0; 16];
    key[..8].copy_from_slice(&start.to_ne_bytes());
    key[8..12].copy_from_slice(&tgid.to_ne_bytes());
    key
}

fn lookup(map: &Map, key: &[u8]) -> Option<u64> {
    map.lookup(key, MapFlags::ANY)
        .expect("query membership")
        .map(|bytes| u64::from_ne_bytes(bytes.try_into().expect("tree ID size")))
}

fn expect_reclaimed(map: &Map, key: &[u8]) {
    let deadline = Instant::now() + Duration::from_secs(5);
    while lookup(map, key).is_some() {
        assert!(Instant::now() < deadline, "task identity was not reclaimed");
        std::thread::sleep(Duration::from_millis(20));
    }
}

#[test]
#[ignore = "requires root, kernel BTF, and ACTPLANE_PID_MEMBERSHIP_OBJECT; no pins are used"]
fn live_pid_membership_inherits_and_reclaims_exact_identity() {
    let path = std::env::var_os("ACTPLANE_PID_MEMBERSHIP_OBJECT").expect("compiled probe object");
    let mut open = ObjectBuilder::default()
        .open_file(path)
        .expect("open probe object");
    for program in open.progs_iter_mut() {
        let name = program.name().expect("program name");
        let membership_hook =
            matches!(name, "pid_tree_fork" | "pid_tree_free" | "pid_tree_reserve");
        program
            .set_autoload(membership_hook)
            .expect("filter probes");
    }
    for map in open.maps_iter_mut() {
        let name = map.name().expect("map name");
        let membership_map = name == "te_pid_members";
        let read_only_data = name.contains(".rodata");
        map.set_autocreate(
            membership_map
                || read_only_data
                || matches!(name, "te_pid_tree_loss" | "te_pid_reserved"),
        )
        .expect("filter maps");
        if membership_map {
            map.set_max_entries(3).expect("bound fixture capacity");
        }
    }
    let mut object = open.load().expect("verify and load two raw tracepoints");
    let _fork = object
        .prog_mut("pid_tree_fork")
        .expect("fork program")
        .attach_raw_tracepoint("sched_process_fork")
        .expect("attach fork");
    let _free = object
        .prog_mut("pid_tree_free")
        .expect("free program")
        .attach_raw_tracepoint("sched_process_free")
        .expect("attach deferred task free");
    let _reserve = object.prog_mut("pid_tree_reserve").map(|program| {
        program
            .attach_lsm()
            .expect("attach pre-fork reservation probe")
    });
    let map = object.map("te_pid_members").expect("membership map");
    let mut actor = Actor::spawn();
    let root: i32 = actor.read().parse().expect("root PID");
    let root_id = identity(root);
    let root_key = key(root_id.kernel_pid, root_id.start_boottime);
    let tree = 77u64;
    map.update(&root_key, &tree.to_ne_bytes(), MapFlags::NO_EXIST)
        .expect("seed fixture root");

    let child = identity(actor.command("fork").parse().expect("child PID"));
    let child_key = key(child.kernel_pid, child.start_boottime);
    assert_eq!(lookup(map, &child_key), Some(tree));
    assert_eq!(map.keys().count(), 2, "threads are not separate members");
    let different_lifetime = key(child.kernel_pid, child.start_boottime + 1);
    map.update(
        &different_lifetime,
        &88u64.to_ne_bytes(),
        MapFlags::NO_EXIST,
    )
    .expect("seed a distinct synthetic identity");
    assert_eq!(actor.command("reap"), "reaped");
    expect_reclaimed(map, &child_key);
    assert_eq!(lookup(map, &different_lifetime), Some(88));

    let loss = object.map("te_pid_tree_loss").expect("loss counters");
    for id in [tree, 88] {
        loss.update(&id.to_ne_bytes(), &0u64.to_ne_bytes(), MapFlags::NO_EXIST)
            .expect("seed loss counter");
    }
    let mut peer = Actor::spawn();
    let peer_id = identity(peer.read().parse().expect("peer PID"));
    let peer_key = key(peer_id.kernel_pid, peer_id.start_boottime);
    map.update(&peer_key, &88u64.to_ne_bytes(), MapFlags::NO_EXIST)
        .expect("fill fixture with a second tree");
    let reservations = object.map("te_pid_reserved");
    let command = if reservations.is_some() {
        "fork-tree"
    } else {
        "fork"
    };
    let pids = actor.command(command);
    let pids: Vec<i32> = pids
        .split_whitespace()
        .map(|pid| pid.parse().unwrap())
        .collect();
    assert_eq!(pids.len(), if reservations.is_some() { 2 } else { 1 });
    for pid in pids {
        let excess = identity(pid);
        assert_eq!(
            lookup(map, &key(excess.kernel_pid, excess.start_boottime)),
            None
        );
        if let Some(reservations) = reservations {
            // SAFETY: the fixture descendant is held alive; pidfd_open returns a new descriptor.
            let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, pid, 0) };
            assert!(
                fd >= 0,
                "open fixture pidfd: {}",
                std::io::Error::last_os_error()
            );
            // SAFETY: the successful descriptor has not been transferred.
            let fd = unsafe { OwnedFd::from_raw_fd(fd as i32) };
            assert_eq!(
                lookup(reservations, &fd.as_raw_fd().to_ne_bytes()),
                Some(tree)
            );
        }
    }
    assert_eq!(lookup(loss, &tree.to_ne_bytes()), Some(1));
    assert_eq!(lookup(loss, &88u64.to_ne_bytes()), Some(0));
    assert_eq!(lookup(map, &peer_key), Some(88));
    assert_eq!(lookup(map, &root_key), Some(tree));
    assert_eq!(actor.command("reap"), "reaped");
    drop(peer);
    expect_reclaimed(map, &peer_key);
    let retried = identity(actor.command("fork").parse().expect("retry child PID"));
    assert_eq!(
        lookup(map, &key(retried.kernel_pid, retried.start_boottime)),
        Some(tree)
    );
    assert_eq!(actor.command("reap"), "reaped");

    assert_eq!(actor.command("exec").parse::<i32>().unwrap(), root);
    assert_eq!(
        identity(root),
        root_id,
        "non-leader exec preserves identity"
    );
    assert_eq!(lookup(map, &root_key), Some(tree));
    drop(actor);
    expect_reclaimed(map, &root_key);
    assert_eq!(lookup(map, &different_lifetime), Some(88));

    let mut actor = Actor::spawn();
    let leader = identity(actor.read().parse().expect("leader PID"));
    let leader_key = key(leader.kernel_pid, leader.start_boottime);
    map.update(&leader_key, &tree.to_ne_bytes(), MapFlags::NO_EXIST)
        .expect("seed multithreaded fixture");
    assert_eq!(actor.command("leader-exit"), "leader-exited");
    assert_eq!(lookup(map, &leader_key), Some(tree));
    writeln!(actor.input, "stop").expect("release remaining thread");
    actor.input.flush().expect("flush fixture command");
    assert!(actor.child.wait().expect("wait for fixture").success());
    expect_reclaimed(map, &leader_key);
}

#[test]
#[ignore = "requires root, BPF LSM, and ACTPLANE_PID_MEMBERSHIP_OBJECT built with allocation probe"]
fn active_domain_switches_only_one_trees_file_protection() {
    use crate::file_protection_delete_tests::{identity as file_identity, Fixture, Worker};
    use crate::{
        InodeGuardVal, PolicyDomainVal, INODE_GUARD_READ, INODE_GUARD_UNLINK, INODE_GUARD_WRITE,
    };

    fn bytes<T: aya::Pod>(value: &T) -> &[u8] {
        // SAFETY: Pod 描述的是可读取全部字节的 BPF map 布局。
        unsafe {
            std::slice::from_raw_parts(std::ptr::from_ref(value).cast(), std::mem::size_of::<T>())
        }
    }

    let path = std::env::var_os("ACTPLANE_PID_MEMBERSHIP_OBJECT").expect("compiled probe object");
    let mut open = ObjectBuilder::default()
        .open_file(path)
        .expect("open probe object");
    for program in open.progs_iter_mut() {
        let name = program.name().expect("program name");
        let enable = matches!(
            name,
            "enforce_file_open" | "enforce_file_permission" | "enforce_path_unlink"
        );
        program.set_autoload(enable).expect("filter hooks");
    }
    open.maps_iter_mut()
        .find(|map| map.name().is_ok_and(|name| name.ends_with(".rodata")))
        .expect("read-only config")
        .initial_value_mut()
        .expect("initial config")[..4]
        .copy_from_slice(&1u32.to_ne_bytes());
    let mut object = open.load().expect("verify and load file hooks");
    let _links: Vec<_> = [
        "enforce_file_open",
        "enforce_file_permission",
        "enforce_path_unlink",
    ]
    .iter()
    .map(|name| {
        object
            .prog_mut(name)
            .unwrap()
            .attach_lsm()
            .expect("attach LSM")
    })
    .collect();
    let members = object.map("te_pid_members").unwrap();
    let active = object.map("te_pid_tree_active").unwrap();
    let domains = object.map("te_policy_domains").unwrap();
    let guards = object.map("te_inode_guard").unwrap();
    let fixture = Fixture::new("pid-active-policy");
    let a_file = fixture.root.join("first");
    let b_file = fixture.root.join("second");
    let a_next = fixture.root.join("replacement");
    for path in [&a_file, &b_file, &a_next] {
        std::fs::write(path, b"fixture").unwrap();
    }
    let (mut a, mut b) = (Worker::new(), Worker::new());
    for (worker, tree) in [(&a, 11u64), (&b, 22)] {
        let id = identity(worker.pid());
        members
            .update(
                &key(id.kernel_pid, id.start_boottime),
                &tree.to_ne_bytes(),
                MapFlags::NO_EXIST,
            )
            .unwrap();
    }
    for (path, domain_id, flags) in [
        (&a_file, 101, INODE_GUARD_READ),
        (&b_file, 102, INODE_GUARD_READ),
        (&a_next, 103, INODE_GUARD_WRITE | INODE_GUARD_UNLINK),
    ] {
        let guard = InodeGuardVal {
            flags,
            domain_id,
            rule_id: 1,
            _pad: 0,
        };
        let id = file_identity(path);
        let file = crate::FileId {
            ino: id.ino,
            dev: id.dev,
            _pad: 0,
        };
        guards
            .update(bytes(&file), bytes(&guard), MapFlags::NO_EXIST)
            .unwrap();
        let domain = PolicyDomainVal {
            generation: 1,
            target_count: 1,
            tree_mask: 0,
            delete_mask: 0,
            ordinary_write_mask: 0,
            read_mask: 0,
            protection_set_id: u64::from(domain_id),
            guard,
        };
        domains
            .update(&domain_id.to_ne_bytes(), bytes(&domain), MapFlags::NO_EXIST)
            .unwrap();
    }
    let selector = crate::PidTreePolicySelector::new(active).unwrap();
    let tree_a = 11u64.try_into().unwrap();
    let tree_b = 22u64.try_into().unwrap();
    let first = 101u32.try_into().unwrap();
    let peer = 102u32.try_into().unwrap();
    let replacement = 103u32.try_into().unwrap();
    assert_eq!(a.run("read", &a_file), "ok", "staged guard is not active");
    selector.publish(tree_a, first).unwrap();
    selector.publish(tree_b, peer).unwrap();
    assert!(selector.publish(tree_a, replacement).is_err());
    assert_eq!(a.run("read", &a_file), "errno=1");
    assert_eq!(b.run("read", &b_file), "errno=1");
    assert_eq!(a.run("read", &b_file), "ok", "peer policy is not selected");
    assert_eq!(b.run("read", &a_file), "ok", "peer policy is not selected");

    assert!(selector.withdraw(tree_a, first).unwrap());
    assert_eq!(
        a.run("read", &a_file),
        "ok",
        "detach does not require clearing staged guards"
    );
    assert_eq!(b.run("read", &b_file), "errno=1");
    selector.publish(tree_a, replacement).unwrap();
    assert!(!selector.withdraw(tree_a, first).unwrap());
    assert_eq!(a.run("read", &a_file), "ok");
    assert_eq!(a.run("write", &a_next), "errno=1");
    assert_eq!(a.run("unlink", &a_next), "errno=1");
    assert_eq!(b.run("read", &b_file), "errno=1");
}
