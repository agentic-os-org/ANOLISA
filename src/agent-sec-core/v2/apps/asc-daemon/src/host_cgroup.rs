//! Resolve a numeric selector against the host memory hierarchy. Never infer a
//! Kubernetes target or a cgroup depth from a container-relative path.
use std::fs;
use std::io;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use asc_agentsight_client::CgroupRegistration;
use asc_pap::{PapError, ScopeBindingSink};
use asc_policy_types::binding::{CgroupAttributes, CgroupHierarchy, CgroupIdentity};
use asc_policy_types::identifiers::ResourceId;
use rustix::fs::{Dir, FileType, Mode, OFlags, fstat, fstatfs, open, openat};

const FLAGS: OFlags = OFlags::RDONLY
    .union(OFlags::DIRECTORY)
    .union(OFlags::CLOEXEC)
    .union(OFlags::NOFOLLOW);

pub(super) fn check_environment() -> io::Result<()> {
    if ["AGENT_CONTAINER_NAME", "POD_UID", "KUBERNETES_SERVICE_HOST"]
        .iter()
        .any(|key| std::env::var_os(key).is_some())
    {
        return Err(io::Error::other(
            "a Pod must select its configured Kubernetes container",
        ));
    }
    Ok(())
}

fn hierarchy(mountinfo: &str) -> io::Result<(CgroupHierarchy, &'static str, u64)> {
    let mut unified = false;
    let mut memory = false;
    for line in mountinfo.lines() {
        let Some((mount, fs)) = line.split_once(" - ") else {
            continue;
        };
        let mut fields = mount.split_ascii_whitespace().skip(3);
        let (root, path) = (fields.next(), fields.next());
        let mut info = fs.split_ascii_whitespace();
        match info.next() {
            Some("cgroup")
                if info
                    .nth(1)
                    .is_some_and(|opts| opts.split(',').any(|c| c == "memory")) =>
            {
                if root == Some("/") && path == Some("/sys/fs/cgroup/memory") {
                    return Ok((
                        CgroupHierarchy::MemoryV1,
                        "/sys/fs/cgroup/memory",
                        0x0027_e0eb,
                    ));
                }
                memory = true;
            }
            Some("cgroup2") if root == Some("/") && path == Some("/sys/fs/cgroup") => {
                unified = true;
            }
            _ => {}
        }
    }
    if unified && !memory {
        Ok((CgroupHierarchy::UnifiedV2, "/sys/fs/cgroup", 0x6367_7270))
    } else {
        Err(io::Error::other("no supported host cgroup mount"))
    }
}

// A missing object is authoritative only after a complete traversal. A racing
// deletion, an unreadable subtree or a nested mount must not retire a live pin.
fn find_level(root: &rustix::fd::OwnedFd, id: u64) -> io::Result<Option<u32>> {
    let dev = fstat(root)?.st_dev;
    let mut stack = vec![(Dir::read_from(root)?, 0_u32)];
    while let Some((entries, depth)) = stack.last_mut() {
        let Some(entry) = entries.next() else {
            stack.pop();
            continue;
        };
        let entry = entry?;
        if entry.file_type() != FileType::Directory
            || matches!(entry.file_name().to_bytes(), b"." | b"..")
        {
            continue;
        }
        let child = openat(entries.fd()?, entry.file_name(), FLAGS, Mode::empty())?;
        let stat = fstat(&child)?;
        if stat.st_dev != dev || stat.st_ino != entry.ino() || *depth >= 4095 {
            return Err(io::Error::other("incomplete cgroup hierarchy"));
        }
        let level = *depth + 1;
        if stat.st_ino == id {
            return Ok(Some(level));
        }
        stack.push((Dir::new(child)?, level));
    }
    Ok(None)
}

fn observe(cgroup_id: u64) -> io::Result<Option<(CgroupIdentity, u32)>> {
    check_environment()?;
    let (hierarchy, path, magic) = hierarchy(&fs::read_to_string("/proc/self/mountinfo")?)?;
    let root = open(path, FLAGS, Mode::empty())?;
    // An overmount or a private cgroup namespace can hide the hierarchy root.
    // The host root is kernfs ID 1, and is never itself a selectable target.
    if u64::try_from(fstatfs(&root)?.f_type) != Ok(magic) || fstat(&root)?.st_ino != 1 {
        return Err(io::Error::other("unexpected cgroup filesystem"));
    }
    let Some(level) = find_level(&root, cgroup_id)? else {
        return Ok(None);
    };
    let boot_id = fs::read_to_string("/proc/sys/kernel/random/boot_id")?
        .trim()
        .to_owned();
    Ok(Some((
        CgroupIdentity {
            attributes: CgroupAttributes::Host {},
            boot_id,
            hierarchy,
            cgroup_id,
        },
        level,
    )))
}

pub(super) fn resolve_current(expected: &CgroupIdentity) -> io::Result<Option<CgroupRegistration>> {
    Ok(
        observe(expected.cgroup_id)?.and_then(|(current, root_level)| {
            (&current == expected).then_some(CgroupRegistration::Observed { root_level })
        }),
    )
}

pub(super) fn run(
    id: u64,
    scope: &ResourceId,
    sink: &dyn ScopeBindingSink,
    stop: &AtomicBool,
    interval: Duration,
) {
    while !stop.load(Ordering::Acquire) {
        let result = sink
            .automatic_scope_generation(scope)
            .and_then(|generation| {
                let observed = observe(id).map_err(|error| {
                    tracing::warn!(scope_id=%scope, %error, "host cgroup observation failed");
                    PapError::Unavailable
                })?;
                if stop.load(Ordering::Acquire) {
                    return Ok(());
                }
                sink.sync_cgroup_instance(
                    scope,
                    observed.as_ref().map(|(target, _)| target),
                    generation,
                    false,
                )
            });
        match result {
            Err(PapError::NotFound | PapError::OperationInProgress) => break,
            Err(error) => {
                tracing::warn!(scope_id=%scope, %error, "host cgroup discovery unavailable");
            }
            Ok(()) => {}
        }
        std::thread::park_timeout(interval);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn requires_a_whole_host_hierarchy_and_prefers_memory_in_hybrid_mode() {
        let v1 = "1 2 0:1 / /sys/fs/cgroup/memory ro - cgroup cgroup rw,memory";
        let v2 = "3 2 0:2 / /sys/fs/cgroup ro - cgroup2 cgroup rw";
        assert_eq!(hierarchy(v2).unwrap().0, CgroupHierarchy::UnifiedV2);
        assert_eq!(
            hierarchy(&format!("{v2}\n{v1}")).unwrap().0,
            CgroupHierarchy::MemoryV1
        );
        let partial = v1.replace(" / ", " /pod ");
        assert_eq!(
            hierarchy(&format!("{partial}\n{v1}")).unwrap().0,
            CgroupHierarchy::MemoryV1
        );
        assert!(hierarchy(&format!("{partial}\n{v2}")).is_err());
        for bad in [
            v1.replace(" / ", " /pod "),
            v2.replace("cgroup2", "tmpfs"),
            v1.replace("rw,memory", "rw,pids"),
        ] {
            assert!(hierarchy(&bad).is_err());
        }
    }

    #[test]
    fn resolves_inode_and_depth_together_without_following_symlinks() {
        use std::os::unix::fs::{MetadataExt, symlink};
        let dir = tempfile::tempdir().unwrap();
        let nested = dir.path().join("parent/agent");
        let other = dir.path().join("outside");
        fs::create_dir_all(&nested).unwrap();
        fs::create_dir(&other).unwrap();
        symlink(&other, nested.join("link")).unwrap();
        let root = open(dir.path().join("parent"), FLAGS, Mode::empty()).unwrap();
        assert_eq!(
            find_level(&root, nested.metadata().unwrap().ino()).unwrap(),
            Some(1)
        );
        let deeper = nested.join("child");
        fs::create_dir(&deeper).unwrap();
        assert_eq!(
            find_level(&root, deeper.metadata().unwrap().ino()).unwrap(),
            Some(2)
        );
        assert_eq!(
            find_level(&root, other.metadata().unwrap().ino()).unwrap(),
            None
        );
        assert_eq!(
            find_level(&root, fstat(&root).unwrap().st_ino).unwrap(),
            None
        );
    }
}
