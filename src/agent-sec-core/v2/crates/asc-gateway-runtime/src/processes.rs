//! Bounded procfs snapshots with pidfd liveness and start-time identity checks.

use std::collections::BTreeSet;
use std::io::Read as _;
use std::path::Path;

use rustix::event::{PollFd, PollFlags, Timespec, poll};
use rustix::fd::OwnedFd;
#[cfg(target_os = "linux")]
use rustix::process::{Pid, PidfdFlags, pidfd_open};

use crate::{GatewayError, GatewayErrorKind};

/// Maximum processes (including the root) captured for one registration.
pub const MAX_PROCESS_TREE: usize = 4096;
const MAX_PROC_BYTES: u64 = 1024 * 1024;

/// Captured process identity; a production snapshot retains a live pidfd.
#[derive(Debug)]
pub struct ProcessIdentity {
    /// Numeric PID used by systemd's attach API.
    pub pid: u32,
    /// Parent PID when captured; used to validate procfs child enumeration.
    pub parent_pid: u32,
    /// Kernel start time in clock ticks since boot.
    pub start_time: u64,
    /// Real, effective, saved and filesystem UIDs, in procfs order.
    pub uids: [u32; 4],
    /// Primary, saved/filesystem and supplementary groups, sorted and deduplicated.
    pub groups: Vec<u32>,
    pub(crate) pidfd: Option<OwnedFd>,
}

impl ProcessIdentity {
    pub(crate) fn verify(&self) -> Result<(), GatewayError> {
        self.verified_parent().map(drop)
    }

    fn verified_parent(&self) -> Result<u32, GatewayError> {
        self.check_live()?;
        let current = read_identity(self.pid)?;
        if current.start_time != self.start_time
            || current.uids != self.uids
            || current.groups != self.groups
        {
            return Err(GatewayError::new(
                GatewayErrorKind::PermissionDenied,
                format!(
                    "process {} changed identity or its PID was reused",
                    self.pid
                ),
            ));
        }
        // Numeric procfs reads can race exit/reuse, even when start times match.
        self.check_live()?;
        Ok(current.parent_pid)
    }

    fn check_live(&self) -> Result<(), GatewayError> {
        let pin = self
            .pidfd
            .as_ref()
            .ok_or_else(|| GatewayError::internal(format!("process {} has no pidfd", self.pid)))?;
        let mut fds = [PollFd::new(pin, PollFlags::IN)];
        let timeout = Timespec {
            tv_sec: 0,
            tv_nsec: 0,
        };
        if poll(&mut fds, Some(&timeout)).map_err(|error| {
            GatewayError::unavailable(format!("cannot check pidfd for {}: {error}", self.pid))
        })? != 0
        {
            return Err(
                if fds[0].revents().intersects(PollFlags::IN | PollFlags::HUP) {
                    GatewayError::process_exited()
                } else {
                    GatewayError::unavailable("pidfd returned unknown liveness evidence")
                },
            );
        }
        Ok(())
    }
}

/// Checks ancestry independently of the non-atomic per-thread children lists.
pub(crate) fn has_ancestor(
    member: &ProcessIdentity,
    root: &ProcessIdentity,
) -> Result<bool, GatewayError> {
    let mut parent = member.verified_parent()?;
    let mut chain = Vec::new();
    while parent != 0 && parent != root.pid {
        if chain.len() == MAX_PROCESS_TREE {
            return Err(capacity());
        }
        let pinned = capture(parent)?;
        parent = pinned.parent_pid;
        chain.push(pinned);
    }

    let expected = chain.iter().map(|pin| pin.pid).chain([parent]);
    for (child, parent) in std::iter::once(member).chain(&chain).zip(expected) {
        if child.verified_parent()? != parent {
            return Err(GatewayError::unavailable(
                "process ancestry changed during verification",
            ));
        }
    }
    root.verify()?;
    Ok(parent == root.pid)
}

/// Snapshots `root` and its live descendants; only the root must survive the snapshot.
pub(crate) fn snapshot(root: u32) -> Result<Vec<ProcessIdentity>, GatewayError> {
    let mut processes = vec![capture(root)?];
    let mut seen = BTreeSet::from([root]);
    let mut thread_count = 0;
    let mut index = 0;
    while index < processes.len() {
        let parent_pid = processes[index].pid;
        // Exited or reparented descendants carry no traffic; cgroup membership checks cover
        // any process that left this tree.
        let children = unless_exited(
            index != 0,
            children_of(&processes[index], &mut thread_count),
        )?;
        for pid in children.unwrap_or_default() {
            if seen.insert(pid) {
                if processes.len() == MAX_PROCESS_TREE {
                    return Err(capacity());
                }
                if let Some(child) = unless_exited(true, capture(pid))?
                    && child.parent_pid == parent_pid
                {
                    processes.push(child);
                }
            }
        }
        index += 1;
    }
    let mut live = Vec::with_capacity(processes.len());
    for (index, process) in processes.into_iter().enumerate() {
        if unless_exited(index != 0, process.verify())?.is_some() {
            live.push(process);
        }
    }
    Ok(live)
}

/// Turns a process exit into `None` when `tolerated`; every other result passes through.
fn unless_exited<T>(
    tolerated: bool,
    result: Result<T, GatewayError>,
) -> Result<Option<T>, GatewayError> {
    match result {
        Err(error) if tolerated && error.is_process_exited() => Ok(None),
        result => result.map(Some),
    }
}

fn children_of(
    process: &ProcessIdentity,
    thread_count: &mut usize,
) -> Result<BTreeSet<u32>, GatewayError> {
    process.verify()?;
    let tasks_path = format!("/proc/{}/task", process.pid);
    let tasks = std::fs::read_dir(&tasks_path).map_err(|error| {
        if process_vanished(&error) {
            GatewayError::process_exited()
        } else {
            GatewayError::io(
                "cannot list process threads",
                Path::new(&tasks_path),
                &error,
            )
        }
    })?;
    let mut children = BTreeSet::new();
    for task in tasks {
        *thread_count += 1;
        if *thread_count > MAX_PROCESS_TREE {
            return Err(capacity());
        }
        let task = task.map_err(|error| {
            GatewayError::io("cannot read process thread", Path::new(&tasks_path), &error)
        })?;
        // A thread may exit mid-enumeration; the final verify proves the process survived.
        let Some(listed) = unless_exited(true, read_proc(&task.path().join("children")))? else {
            continue;
        };
        for child in listed.split_whitespace() {
            let pid = child
                .parse::<u32>()
                .map_err(|_| GatewayError::internal("invalid procfs child PID"))?;
            children.insert(pid);
            if children.len() > MAX_PROCESS_TREE {
                return Err(capacity());
            }
        }
    }
    process.verify()?;
    Ok(children)
}

pub(crate) fn scope_snapshot(path: &str) -> Result<Vec<ProcessIdentity>, GatewayError> {
    if !crate::nft::is_safe_cgroup_path(path) {
        return Err(GatewayError::internal("unsafe scope snapshot path"));
    }
    let root = std::path::PathBuf::from(format!("/sys/fs/cgroup/{path}"));
    match std::fs::symlink_metadata(&root) {
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => return Err(GatewayError::io("cannot inspect scope", &root, &error)),
        Ok(metadata) if !metadata.is_dir() => {
            return Err(GatewayError::internal("scope is not a cgroup directory"));
        }
        Ok(_) => {}
    }
    let mut directories = vec![root];
    let mut pids = BTreeSet::new();
    let mut index = 0;
    while index < directories.len() {
        let directory = &directories[index];
        for pid in read_proc(&directory.join("cgroup.procs"))?.split_whitespace() {
            pids.insert(
                pid.parse::<u32>()
                    .map_err(|_| GatewayError::internal("invalid cgroup PID"))?,
            );
            if pids.len() > MAX_PROCESS_TREE {
                return Err(capacity());
            }
        }
        let entries = std::fs::read_dir(directory)
            .map_err(|error| GatewayError::io("cannot list scope", directory, &error))?;
        let mut children = Vec::new();
        for entry in entries {
            let entry = entry.map_err(|error| {
                GatewayError::io("cannot read scope directory", directory, &error)
            })?;
            if entry
                .file_type()
                .map_err(|error| {
                    GatewayError::io("cannot inspect scope child", &entry.path(), &error)
                })?
                .is_dir()
            {
                if directories.len() + children.len() >= MAX_PROCESS_TREE {
                    return Err(capacity());
                }
                children.push(entry.path());
            }
        }
        children.sort();
        directories.extend(children);
        index += 1;
    }
    // Members that exit between listing and capture carry no traffic.
    pids.into_iter()
        .filter_map(|pid| unless_exited(true, capture(pid)).transpose())
        .collect()
}

#[cfg(not(target_os = "linux"))]
fn capture(_pid: u32) -> Result<ProcessIdentity, GatewayError> {
    Err(GatewayError::unavailable(
        "process registration requires Linux pidfds",
    ))
}

#[cfg(target_os = "linux")]
fn capture(pid: u32) -> Result<ProcessIdentity, GatewayError> {
    let raw = i32::try_from(pid).map_err(|_| GatewayError::invalid("PID is out of range"))?;
    let target = Pid::from_raw(raw).ok_or_else(|| GatewayError::invalid("PID must be positive"))?;
    let pin = pidfd_open(target, PidfdFlags::empty()).map_err(|error| {
        if error == rustix::io::Errno::SRCH {
            GatewayError::process_exited()
        } else if error == rustix::io::Errno::INVAL
            && read_identity(pid).is_err_and(|probe| probe.is_process_exited())
        {
            // A reaped process keeps its PID briefly without a thread-group leader, which
            // pidfd_open reports as EINVAL; procfs confirms the exit instead of guessing.
            GatewayError::process_exited()
        } else {
            GatewayError::unavailable(format!("cannot pin process {pid} with pidfd: {error}"))
        }
    })?;
    let mut identity = read_identity(pid)?;
    identity.pidfd = Some(pin);
    identity.verify()?;
    Ok(identity)
}

fn read_identity(pid: u32) -> Result<ProcessIdentity, GatewayError> {
    let stat = read_proc(Path::new(&format!("/proc/{pid}/stat")))?;
    let fields: Vec<&str> = stat
        .rsplit_once(')')
        .ok_or_else(|| GatewayError::internal("invalid procfs stat"))?
        .1
        .split_whitespace()
        .collect();
    if fields
        .first()
        .is_some_and(|state| matches!(*state, "Z" | "X" | "x"))
    {
        return Err(GatewayError::process_exited());
    }
    let parent_pid = fields
        .get(1)
        .and_then(|value| value.parse().ok())
        .ok_or_else(|| GatewayError::internal("invalid procfs parent PID"))?;
    let start_time = fields
        .get(19)
        .and_then(|value| value.parse().ok())
        .ok_or_else(|| GatewayError::internal("invalid procfs start time"))?;
    let status = read_proc(Path::new(&format!("/proc/{pid}/status")))?;
    let ids = |label: &str| -> Result<Vec<u32>, GatewayError> {
        status
            .lines()
            .find_map(|line| line.strip_prefix(label))
            .ok_or_else(|| GatewayError::internal(format!("process {pid} lacks {label}")))?
            .split_whitespace()
            .map(|value| {
                value.parse::<u32>().map_err(|_| {
                    GatewayError::internal(format!("invalid {label} for process {pid}"))
                })
            })
            .collect()
    };
    let uids = ids("Uid:")?
        .try_into()
        .map_err(|_| GatewayError::internal("invalid procfs UID count"))?;
    let gids = ids("Gid:")?;
    if gids.len() != 4 {
        return Err(GatewayError::internal("invalid procfs GID count"));
    }
    let mut groups = ids("Groups:")?;
    groups.extend(gids);
    groups.sort_unstable();
    groups.dedup();
    Ok(ProcessIdentity {
        pid,
        parent_pid,
        start_time,
        uids,
        groups,
        pidfd: None,
    })
}

fn read_proc(path: &Path) -> Result<String, GatewayError> {
    let mut text = String::new();
    std::fs::File::open(path)
        .and_then(|file| file.take(MAX_PROC_BYTES + 1).read_to_string(&mut text))
        .map_err(|error| {
            if path.starts_with("/proc") && process_vanished(&error) {
                GatewayError::process_exited()
            } else {
                GatewayError::io("cannot read process snapshot", path, &error)
            }
        })?;
    if text.len() as u64 > MAX_PROC_BYTES {
        return Err(capacity());
    }
    Ok(text)
}

/// Whether a procfs access failed because the process is gone: a PID being reaped yields
/// `ESRCH` rather than `ENOENT`, and either only proves exit while procfs is mounted.
pub(crate) fn process_vanished(error: &std::io::Error) -> bool {
    (error.kind() == std::io::ErrorKind::NotFound
        || error.raw_os_error() == Some(rustix::io::Errno::SRCH.raw_os_error()))
        && Path::new("/proc/self/stat").is_file()
}

fn capacity() -> GatewayError {
    GatewayError::new(
        GatewayErrorKind::ResourceExhausted,
        "process snapshot exceeds 4096 processes/threads or the procfs read limit",
    )
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use rustix::io::Errno;

    #[test]
    fn only_missing_or_reaped_pids_count_as_process_exit() {
        let vanished = |errno: Errno| {
            super::process_vanished(&std::io::Error::from_raw_os_error(errno.raw_os_error()))
        };
        assert!(vanished(Errno::NOENT));
        assert!(vanished(Errno::SRCH));
        for unexpected in [Errno::ACCESS, Errno::IO, Errno::PERM, Errno::INVAL] {
            assert!(!vanished(unexpected), "{unexpected:?}");
        }
    }
    #[test]
    fn snapshot_survives_descendants_exiting_mid_enumeration() {
        let mut root = std::process::Command::new("sh")
            .args(["-c", "while :; do /bin/true; done"])
            .spawn()
            .unwrap();
        let snapshots: Vec<_> = (0..200).map(|_| super::snapshot(root.id())).collect();
        root.kill().unwrap();
        root.wait().unwrap();
        for snapshot in snapshots {
            assert_eq!(snapshot.unwrap()[0].pid, root.id());
        }
    }
    #[test]
    fn exited_root_fails_snapshot_as_process_exit() {
        let mut root = std::process::Command::new("/bin/true").spawn().unwrap();
        let pid = root.id();
        root.wait().unwrap();
        assert!(super::snapshot(pid).unwrap_err().is_process_exited());
    }
    #[test]
    fn verifies_ancestry_from_pinned_parent_links() {
        let current = super::capture(std::process::id()).unwrap();
        let parent = super::capture(current.parent_pid).unwrap();
        assert!(super::has_ancestor(&current, &parent).unwrap());
        assert!(!super::has_ancestor(&parent, &current).unwrap());
    }
    #[test]
    fn scope_snapshot_survives_members_exiting_mid_enumeration() {
        let own = std::fs::read_to_string("/proc/self/cgroup").unwrap();
        let path = own
            .lines()
            .find_map(|line| line.strip_prefix("0::/"))
            .unwrap()
            .to_owned();
        if !crate::nft::is_safe_cgroup_path(&path) {
            return;
        }
        assert!(
            super::scope_snapshot("agent-sec-absent.scope")
                .unwrap()
                .is_empty()
        );
        let mut churn = std::process::Command::new("sh")
            .args(["-c", "while :; do /bin/true; done"])
            .spawn()
            .unwrap();
        let snapshots: Vec<_> = (0..100).map(|_| super::scope_snapshot(&path)).collect();
        churn.kill().unwrap();
        churn.wait().unwrap();
        for snapshot in snapshots {
            assert!(
                snapshot
                    .unwrap()
                    .iter()
                    .any(|process| process.pid == churn.id())
            );
        }
    }
}
