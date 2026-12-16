//! Fail-closed preflight for pre-existing shared file mappings.
//!
//! A shared mapping created before a binding bypasses content mediation:
//! stores through a writable mapping never reach `file_permission`, and a
//! read-only shared mapping can still be escalated with `mprotect` in
//! profiles that do not attach the mapping hooks. The kernel cannot revoke
//! such mappings retroactively, so apply rejects a target process tree that
//! already holds one over a protected path instead of silently claiming
//! content protection it cannot enforce.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::os::unix::fs::MetadataExt;

use crate::BackendError;

use super::inode_policy::userspace_dev_to_kernel;

/// One protected path matched against `/proc/<pid>/maps` entries.
pub(super) struct ProtectedEntry {
    /// Protected path as authored; reported in the rejection error.
    pub(super) path: String,
    /// How map entries are matched against this target.
    pub(super) scope: ProtectedScope,
}

/// Matching strategy for one protected target.
pub(super) enum ProtectedScope {
    /// Matches map entries by device and inode identity.
    Exact {
        /// Kernel-encoded device id of the protected file.
        dev: u32,
        /// Inode number of the protected file.
        ino: u64,
    },
    /// Matches map entries whose path lies under the target tree, except the
    /// authored exclusions.
    Tree {
        /// Lexical directory-subtree exclusion prefixes inside the tree.
        subtree_prefixes: Vec<String>,
        /// Exact entry paths excluded from the tree scope.
        exact_entries: Vec<String>,
    },
    /// Matches entries by any of the identities found while walking a tree,
    /// so mappings made through bind aliases or symlinked paths are caught.
    Identities {
        /// Kernel-encoded `(dev, ino)` pairs of the in-scope regular files.
        files: HashSet<(u32, u64)>,
    },
}

/// 从目标视图中的固定根构造写入预检身份；别名不能绕过目录排除规则。
pub(super) fn structured_write_entries(
    target: &super::file_protection_policy::NormalizedFileProtectionTarget,
    root: &super::file_protection_resolver::HeldPath,
) -> Result<Vec<ProtectedEntry>, BackendError> {
    use agentsight_enforcement_protocol::FileProtectionTargetKind;

    if !target.ordinary_write {
        return Ok(Vec::new());
    }
    let scope = match target.kind {
        FileProtectionTargetKind::ExactFile => ProtectedScope::Exact {
            dev: root.identity.dev,
            ino: root.identity.ino,
        },
        FileProtectionTargetKind::DirectoryTree => ProtectedScope::Identities {
            files: super::file_protection_tree_scan::scan_write_tree(target, root)?,
        },
    };
    let mut entries = vec![ProtectedEntry {
        path: target.path.clone(),
        scope,
    }];
    if target.kind == FileProtectionTargetKind::DirectoryTree {
        // 保留词法匹配以覆盖扫描前已 unlink、但仍被映射或打开的文件。
        entries.push(ProtectedEntry {
            path: target.path.clone(),
            scope: super::tree_scope(target),
        });
    }
    Ok(entries)
}

struct Mapping {
    dev: u32,
    ino: u64,
    path: Vec<u8>,
}

/// Rejects the apply when any process in the `root_pid` tree already holds
/// write access to a protected path: a shared mapping (stores bypass every
/// hook, and read-only shared mappings can be escalated) or a writable file
/// descriptor (which can be mapped shared-writable after binding without any
/// further open).
///
/// # Errors
///
/// Returns [`BackendError::PreexistingWritableMap`] or
/// [`BackendError::PreexistingWritableFd`] naming the first offending process
/// and path. Unreadable `/proc` entries are skipped: a process that hides its
/// maps or descriptors from the enforcer's own UID cannot be bound anyway.
pub(super) fn reject_preexisting_write_access(
    root_pid: i32,
    protected: &[ProtectedEntry],
) -> Result<(), BackendError> {
    if protected.is_empty() {
        return Ok(());
    }
    for pid in process_tree(root_pid) {
        reject_writable_shared_mappings(pid, protected)?;
        reject_writable_file_descriptors(pid, protected)?;
    }
    Ok(())
}

/// Rejects existing file mappings: private and `PROT_NONE` mappings can expose the secret later.
pub(super) fn reject_preexisting_read_mappings(
    root_pid: i32,
    protected: &[ProtectedEntry],
) -> Result<(), BackendError> {
    if protected.is_empty() {
        return Ok(());
    }
    for pid in process_tree(root_pid) {
        let maps = match fs::read(format!("/proc/{pid}/maps")) {
            Ok(maps) => maps,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound && pid != root_pid => {
                continue;
            }
            Err(error) => {
                return Err(BackendError::CompileFailure(format!(
                    "cannot inspect read protection mappings for process {pid}: {error}"
                )));
            }
        };
        for line in maps.split(|&byte| byte == b'\n') {
            if let Some(mapping) = parse_file_mapping(line, false)
                && protected.iter().any(|entry| matches_entry(&mapping, entry))
            {
                return Err(BackendError::CompileFailure(format!(
                    "process {pid} holds a pre-existing mapping of {}; restart it without the mapping before applying read protection",
                    String::from_utf8_lossy(&mapping.path)
                )));
            }
        }
    }
    Ok(())
}

fn reject_writable_shared_mappings(
    pid: i32,
    protected: &[ProtectedEntry],
) -> Result<(), BackendError> {
    let Ok(maps) = fs::read(format!("/proc/{pid}/maps")) else {
        return Ok(());
    };
    for line in maps.split(|&byte| byte == b'\n') {
        let Some(mapping) = parse_shared_mapping(line) else {
            continue;
        };
        for entry in protected {
            if matches_entry(&mapping, entry) {
                return Err(BackendError::PreexistingWritableMap {
                    pid,
                    path: String::from_utf8_lossy(&mapping.path).into_owned(),
                });
            }
        }
    }
    Ok(())
}

fn reject_writable_file_descriptors(
    pid: i32,
    protected: &[ProtectedEntry],
) -> Result<(), BackendError> {
    let Ok(fds) = fs::read_dir(format!("/proc/{pid}/fd")) else {
        return Ok(());
    };
    for fd in fds.flatten() {
        let name = fd.file_name();
        let Some(number) = name.to_str() else {
            continue;
        };
        let link = format!("/proc/{pid}/fd/{number}");
        let Ok(metadata) = fs::metadata(&link) else {
            continue;
        };
        if !metadata.is_file() {
            continue;
        }
        let dev = userspace_dev_to_kernel(metadata.dev());
        let ino = metadata.ino();
        let Ok(linked) = fs::read_link(&link) else {
            continue;
        };
        let resolved: String = linked.to_string_lossy().into_owned();
        let matched = protected.iter().any(|target| match &target.scope {
            ProtectedScope::Exact {
                dev: tdev,
                ino: tino,
            } => *tdev == dev && *tino == ino,
            ProtectedScope::Identities { files } => files.contains(&(dev, ino)),
            ProtectedScope::Tree {
                subtree_prefixes,
                exact_entries,
            } => {
                let under_tree = target.path == "/"
                    || resolved == target.path
                    || resolved.starts_with(&format!("{}/", target.path));
                under_tree
                    && !exact_entries.contains(&resolved)
                    && !subtree_prefixes
                        .iter()
                        .any(|prefix| resolved.starts_with(prefix))
            }
        });
        if !matched {
            continue;
        }
        let Ok(info) = fs::read_to_string(format!("/proc/{pid}/fdinfo/{number}")) else {
            continue;
        };
        if fd_flags_are_writable(&info) {
            return Err(BackendError::PreexistingWritableFd {
                pid,
                path: resolved,
            });
        }
    }
    Ok(())
}

/// Reads the octal `flags:` field of `/proc/<pid>/fdinfo` and reports a
/// write-capable access mode (O_WRONLY or O_RDWR).
fn fd_flags_are_writable(fdinfo: &str) -> bool {
    let Some(flags) = fdinfo.lines().find_map(|line| line.strip_prefix("flags:")) else {
        return false;
    };
    let Ok(flags) = u32::from_str_radix(flags.trim(), 8) else {
        return false;
    };
    flags & 0o3 != 0
}

fn matches_entry(mapping: &Mapping, entry: &ProtectedEntry) -> bool {
    match &entry.scope {
        ProtectedScope::Exact { dev, ino } => mapping.dev == *dev && mapping.ino == *ino,
        ProtectedScope::Identities { files } => files.contains(&(mapping.dev, mapping.ino)),
        ProtectedScope::Tree {
            subtree_prefixes,
            exact_entries,
        } => {
            let path = mapping.path.as_slice();
            let under_tree = entry.path == "/"
                || path
                    .strip_prefix(entry.path.as_bytes())
                    .is_some_and(|suffix| suffix.is_empty() || suffix.starts_with(b"/"));
            // Compare raw bytes so replacement characters cannot conflate paths.
            // ExactEntry exclusions match one entry only; a prefix match
            // would silently fail open for siblings such as "<name>2".
            under_tree
                && !exact_entries
                    .iter()
                    .any(|excluded| path == excluded.as_bytes())
                && !subtree_prefixes
                    .iter()
                    .any(|prefix| path.starts_with(prefix.as_bytes()))
        }
    }
}

/// Parses one shared (`*-s`) file map line; private mappings cannot damage
/// file content, and read-only shared ones can still be escalated later.
///
/// The pathname is taken as the remainder of the line: `/proc/<pid>/maps`
/// does not escape spaces, so whitespace-splitting it would truncate paths
/// and fail open on tree-prefix matches. The four kernel octal escapes are
/// reversed by `unescape_maps_path`.
fn parse_shared_mapping(line: &[u8]) -> Option<Mapping> {
    parse_file_mapping(line, true)
}

fn parse_file_mapping(line: &[u8], shared_only: bool) -> Option<Mapping> {
    let mut fields = line.splitn(6, |&byte| byte == b' ');
    let _range = fields.next()?;
    let perms = fields.next()?;
    let _offset = fields.next()?;
    let dev = std::str::from_utf8(fields.next()?).ok()?;
    let ino = std::str::from_utf8(fields.next()?).ok()?;
    let path = fields.next()?.trim_ascii_start();
    if perms.len() < 4 || (shared_only && perms[3] != b's') {
        return None;
    }
    if path.is_empty() || path.starts_with(b"[") {
        return None;
    }
    let (major, minor) = dev.split_once(':')?;
    let major = u32::from_str_radix(major, 16).ok()?;
    let minor = u32::from_str_radix(minor, 16).ok()?;
    Some(Mapping {
        dev: (major << 20) | minor,
        ino: ino.parse().ok()?,
        path: unescape_maps_path(path),
    })
}

/// Reverses the kernel's octal escapes for space, tab, newline and backslash.
fn unescape_maps_path(bytes: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] == b'\\' && index + 4 <= bytes.len() {
            match &bytes[index + 1..index + 4] {
                b"040" => {
                    out.push(b' ');
                    index += 4;
                    continue;
                }
                b"011" => {
                    out.push(b'\t');
                    index += 4;
                    continue;
                }
                b"012" => {
                    out.push(b'\n');
                    index += 4;
                    continue;
                }
                b"134" => {
                    out.push(b'\\');
                    index += 4;
                    continue;
                }
                _ => {}
            }
        }
        out.push(bytes[index]);
        index += 1;
    }
    out
}

/// Collects `root_pid` and every descendant via `/proc` parent links.
fn process_tree(root_pid: i32) -> Vec<i32> {
    let mut children: HashMap<i32, Vec<i32>> = HashMap::new();
    let Ok(proc_dir) = fs::read_dir("/proc") else {
        return vec![root_pid];
    };
    for entry in proc_dir.flatten() {
        let name = entry.file_name();
        let Some(pid) = name.to_str().and_then(|name| name.parse::<i32>().ok()) else {
            continue;
        };
        let Some(ppid) = parent_of(pid) else {
            continue;
        };
        children.entry(ppid).or_default().push(pid);
    }
    walk_tree(root_pid, &children)
}

/// Breadth-first descent over a parent/child snapshot. The visited set is
/// mandatory: `/proc` is read non-atomically, so PID reuse during the scan
/// can produce parent cycles that would otherwise loop forever while the
/// caller holds the binding lock.
fn walk_tree(root_pid: i32, children: &HashMap<i32, Vec<i32>>) -> Vec<i32> {
    let mut visited = std::collections::HashSet::new();
    let mut tree = Vec::new();
    let mut queue = vec![root_pid];
    while let Some(pid) = queue.pop() {
        if !visited.insert(pid) {
            continue;
        }
        tree.push(pid);
        if let Some(kids) = children.get(&pid) {
            queue.extend(kids.iter().copied());
        }
    }
    tree
}

fn parent_of(pid: i32) -> Option<i32> {
    let bytes = fs::read(format!("/proc/{pid}/stat")).ok()?;
    let stat = String::from_utf8_lossy(&bytes);
    let rest = stat.rsplit_once(')')?.1;
    // Fields after comm: state, ppid, ...
    rest.split_whitespace().nth(1)?.parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::{OsStr, OsString};
    use std::os::fd::AsRawFd;
    use std::os::unix::ffi::OsStrExt;
    use std::path::PathBuf;

    #[test]
    fn only_shared_file_lines_parse() {
        let line = b"7f0000000000-7f0000001000 rw-s 00000000 103:02 1234567 /srv/data/keep.txt";
        let mapping = parse_shared_mapping(line).expect("shared writable file line");
        assert_eq!(mapping.dev, (0x103 << 20) | 0x02);
        assert_eq!(mapping.ino, 1234567);
        assert_eq!(mapping.path, b"/srv/data/keep.txt");
        assert!(
            parse_shared_mapping(
                b"7f0000000000-7f0000001000 r--s 00000000 103:02 1 /srv/data/keep.txt"
            )
            .is_some(),
            "read-only shared mappings can be escalated"
        );
        for denied in [
            "7f0000000000-7f0000001000 rw-p 00000000 103:02 1 /srv/data/keep.txt",
            "7f0000000000-7f0000001000 rw-s 00000000 00:00 0 [anon_shm]",
        ] {
            assert!(
                parse_shared_mapping(denied.as_bytes()).is_none(),
                "{denied}"
            );
        }
    }

    #[test]
    fn tree_scope_honors_exclusions() {
        let entry = ProtectedEntry {
            path: "/srv/data".into(),
            scope: ProtectedScope::Tree {
                subtree_prefixes: vec!["/srv/data/cache/".into()],
                exact_entries: vec!["/srv/data/keep2.txt".into()],
            },
        };
        let inside = Mapping {
            dev: 1,
            ino: 2,
            path: b"/srv/data/keep.txt".to_vec(),
        };
        let excluded = Mapping {
            dev: 1,
            ino: 3,
            path: b"/srv/data/cache/tmp.bin".to_vec(),
        };
        let exact_excluded = Mapping {
            dev: 1,
            ino: 6,
            path: b"/srv/data/keep2.txt".to_vec(),
        };
        let sibling_of_subtree = Mapping {
            dev: 1,
            ino: 7,
            path: b"/srv/data/cache2/tmp.bin".to_vec(),
        };
        let outside = Mapping {
            dev: 1,
            ino: 4,
            path: b"/srv/database.txt".to_vec(),
        };
        assert!(matches_entry(&inside, &entry));
        assert!(!matches_entry(&excluded, &entry));
        assert!(!matches_entry(&exact_excluded, &entry));
        assert!(
            matches_entry(&sibling_of_subtree, &entry),
            "a subtree exclusion must not swallow sibling directories"
        );
        assert!(!matches_entry(&outside, &entry));
    }

    #[test]
    fn identity_scope_matches_aliased_mapping_paths() {
        let entry = ProtectedEntry {
            path: "/srv/secrets".into(),
            scope: ProtectedScope::Identities {
                files: [(1, 2)].into(),
            },
        };
        let alias = Mapping {
            dev: 1,
            ino: 2,
            path: b"/mnt/alias/token".to_vec(),
        };
        let other = Mapping {
            dev: 1,
            ino: 3,
            path: b"/srv/secrets/other".to_vec(),
        };
        assert!(
            matches_entry(&alias, &entry),
            "alias path of a scanned file"
        );
        assert!(
            !matches_entry(&other, &entry),
            "identity scope must not fall back to path matching"
        );
    }

    #[test]
    fn root_tree_scope_matches_every_absolute_path() {
        let entry = ProtectedEntry {
            path: "/".into(),
            scope: ProtectedScope::Tree {
                subtree_prefixes: Vec::new(),
                exact_entries: Vec::new(),
            },
        };
        let mapping = Mapping {
            dev: 1,
            ino: 2,
            path: b"/etc/somewhere/keep.txt".to_vec(),
        };
        assert!(
            matches_entry(&mapping, &entry),
            "a root tree target must not fail open through prefix spelling"
        );
    }

    #[test]
    fn maps_paths_with_spaces_and_escapes_parse_whole() {
        let mapping = parse_shared_mapping(
            b"7f0000000000-7f0000001000 rw-s 00000000 103:02 1 /srv/my data/keep\\040name.txt",
        )
        .expect("space-bearing path stays intact");
        assert_eq!(mapping.path, b"/srv/my data/keep name.txt");
    }

    #[test]
    fn maps_paths_preserve_non_utf8_bytes_and_trailing_whitespace() {
        let mapping = parse_shared_mapping(
            b"7f0000000000-7f0000001000 rw-s 00000000 103:02 1 /srv/data/\xff\\012name ",
        )
        .expect("path bytes do not affect map fields");
        assert_eq!(mapping.path, b"/srv/data/\xff\nname ");
    }

    #[test]
    fn current_process_is_in_its_own_tree() {
        let pid = std::process::id() as i32;
        assert!(process_tree(pid).contains(&pid));
    }

    #[test]
    fn walk_tree_terminates_on_pid_reuse_cycles() {
        // Snapshot artifact: 100 and 200 claim each other as parent.
        let children: HashMap<i32, Vec<i32>> = HashMap::from([
            (1, vec![100]),
            (100, vec![200]),
            (200, vec![100, 300]),
            (300, vec![200]),
        ]);
        let mut tree = walk_tree(100, &children);
        tree.sort_unstable();
        assert_eq!(tree, vec![100, 200, 300]);
    }

    #[test]
    fn read_protection_also_detects_private_and_inaccessible_mappings() {
        for perms in ["r--p", "rw-p", "---p", "--xp", "r--s"] {
            let line =
                format!("7f0000000000-7f0000001000 {perms} 00000000 103:02 1 /srv/secret.key");
            assert!(
                parse_file_mapping(line.as_bytes(), false).is_some(),
                "{perms}"
            );
        }
    }

    #[test]
    fn fdinfo_flags_parse_write_modes_only() {
        assert!(fd_flags_are_writable("pos:\t0\nflags:\t0100002\n"));
        assert!(fd_flags_are_writable("flags: 01"));
        assert!(!fd_flags_are_writable("flags: 00"));
        assert!(!fd_flags_are_writable("pos: 0\n"));
    }

    #[test]
    fn held_writable_descriptor_of_protected_file_is_rejected() {
        let dir = std::env::temp_dir().join(format!("fg-fd-{}", std::process::id()));
        std::fs::create_dir_all(&dir).expect("fixture dir");
        let path = dir.join("keep.txt");
        std::fs::write(&path, b"fixture").expect("fixture file");
        let metadata = std::fs::metadata(&path).expect("fixture identity");
        let protected = vec![ProtectedEntry {
            path: path.to_string_lossy().into_owned(),
            scope: ProtectedScope::Exact {
                dev: userspace_dev_to_kernel(metadata.dev()),
                ino: metadata.ino(),
            },
        }];
        let pid = std::process::id() as i32;
        let held = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(&path)
            .expect("held writable descriptor");
        let rejection = reject_preexisting_write_access(pid, &protected)
            .expect_err("held writable descriptor must reject the apply");
        let BackendError::PreexistingWritableFd { path, .. } = &rejection else {
            panic!("unexpected rejection {rejection}");
        };
        assert!(
            path.ends_with("keep.txt"),
            "the rejection must name the resolved descriptor path: {path}"
        );
        drop(held);
        reject_preexisting_write_access(pid, &protected).expect("clean tree applies");
        std::fs::remove_dir_all(&dir).expect("cleanup fixture");
    }

    #[test]
    fn parse_file_mapping_handles_kernel_column_padding() {
        let dir_mapping = parse_file_mapping(
            b"7f0000000000-7f0000001000 rw-s 00000000 103:02 1234567                      /srv/data/keep.txt",
            true,
        )
        .expect("padded writable shared mapping must parse");
        assert_eq!(dir_mapping.path, b"/srv/data/keep.txt");
        assert_eq!(dir_mapping.ino, 1234567);

        assert!(
            parse_file_mapping(
                b"7fff00000000-7fff00021000 rw-s 00000000 00:00 0                          [anon_shm]",
                true,
            )
            .is_none(),
            "padded pseudo-mappings must be ignored"
        );
    }

    #[test]
    fn real_proc_maps_mmap_is_rejected_under_directory_tree_scope() {
        let dir = std::env::temp_dir().join(format!(
            "agentsight-preexisting-maps-mmap-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("fixture dir");
        let path = dir.join("mapped.bin");
        std::fs::write(&path, vec![0x41u8; 4096]).expect("fixture payload");

        let file = std::fs::File::open(&path).expect("open fixture");
        // SAFETY: maps one valid page of `file` read-only and unmaps before returning.
        let addr = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                4096,
                libc::PROT_READ,
                libc::MAP_PRIVATE,
                file.as_raw_fd(),
                0,
            )
        };
        assert_ne!(addr, libc::MAP_FAILED, "mmap fixture");

        let canonical_dir = std::fs::canonicalize(&dir).expect("canonical dir");
        let protected = vec![ProtectedEntry {
            path: canonical_dir.to_string_lossy().into_owned(),
            scope: ProtectedScope::Tree {
                subtree_prefixes: Vec::new(),
                exact_entries: Vec::new(),
            },
        }];

        let result = reject_preexisting_read_mappings(std::process::id() as i32, &protected);

        // SAFETY: `addr` was returned by the matching 4096-byte `mmap` above.
        unsafe {
            libc::munmap(addr, 4096);
        }
        let _ = std::fs::remove_dir_all(&dir);

        let err = result.expect_err("real kernel /proc/self/maps mmap must be rejected");
        assert!(
            matches!(err, BackendError::CompileFailure(_)),
            "unexpected error variant: {err}"
        );
    }

    #[test]
    fn non_utf8_mapping_does_not_hide_writable_shared_mapping() {
        let _unrelated = MappedFixture::new(
            fixture_path("write", b"nonutf8-\xff\xfe.bin"),
            libc::PROT_READ,
            libc::MAP_PRIVATE,
        );
        let path = fixture_path("write", b"protected.bin");
        let _shared = MappedFixture::new(
            path.clone(),
            libc::PROT_READ | libc::PROT_WRITE,
            libc::MAP_SHARED,
        );
        let metadata = fs::metadata(&path).expect("fixture identity");
        let protected = [ProtectedEntry {
            path: path.to_str().expect("UTF-8 path").into(),
            scope: ProtectedScope::Exact {
                dev: userspace_dev_to_kernel(metadata.dev()),
                ino: metadata.ino(),
            },
        }];
        let pid = std::process::id() as i32;

        let result = reject_writable_shared_mappings(pid, &protected);

        assert!(
            matches!(&result, Err(BackendError::PreexistingWritableMap { pid: rejected_pid, path })
                if *rejected_pid == pid && *path == protected[0].path),
            "expected rejection for the protected shared mapping, got {result:?}"
        );
    }

    #[test]
    fn non_utf8_mapping_does_not_abort_read_preflight() {
        let _unrelated = MappedFixture::new(
            fixture_path("read", b"nonutf8-\xff\xfe.bin"),
            libc::PROT_READ,
            libc::MAP_PRIVATE,
        );
        let path = fixture_path("read", b"protected.bin");
        let protected = [ProtectedEntry {
            path: path.to_str().expect("UTF-8 path").into(),
            scope: ProtectedScope::Tree {
                subtree_prefixes: Vec::new(),
                exact_entries: Vec::new(),
            },
        }];
        let pid = std::process::id() as i32;
        let clean = reject_preexisting_read_mappings(pid, &protected);
        let _private = MappedFixture::new(path, libc::PROT_READ, libc::MAP_PRIVATE);
        let rejection = reject_preexisting_read_mappings(pid, &protected);

        let expected = format!("holds a pre-existing mapping of {};", protected[0].path);
        assert!(
            clean.is_ok()
                && matches!(&rejection, Err(BackendError::CompileFailure(message))
                    if message.contains(&expected)),
            "expected success before mapping the protected file and a path-specific rejection afterward, got {clean:?} and {rejection:?}"
        );
    }

    #[test]
    fn parent_of_handles_non_utf8_comm() {
        std::thread::spawn(|| {
            // PR_SET_NAME changes only this thread, whose stat is available at /proc/<tid>/stat.
            // SAFETY: the name is NUL-terminated and fits the kernel's 16-byte buffer.
            let result = unsafe { libc::prctl(libc::PR_SET_NAME, c"bad-\xff)comm".as_ptr()) };
            assert_eq!(result, 0, "set fixture comm");
            // SAFETY: these calls take no arguments.
            let (tid, expected) = unsafe { (libc::gettid(), libc::getppid()) };
            assert_eq!(parent_of(tid), Some(expected));
        })
        .join()
        .expect("check parent PID of thread with non-UTF-8 comm");
    }

    fn fixture_path(case: &str, name: &[u8]) -> PathBuf {
        let mut filename =
            OsString::from(format!("agentsight-maps-{case}-{}-", std::process::id()));
        filename.push(OsStr::from_bytes(name));
        fs::canonicalize(std::env::temp_dir())
            .expect("canonical fixture directory")
            .join(filename)
    }

    struct MappedFixture {
        path: PathBuf,
        addr: *mut libc::c_void,
    }

    impl MappedFixture {
        const LEN: usize = 4096;

        fn new(path: PathBuf, prot: libc::c_int, flags: libc::c_int) -> Self {
            let file = fs::OpenOptions::new()
                .read(true)
                .write(true)
                .create_new(true)
                .open(&path)
                .expect("create mmap fixture");
            file.set_len(Self::LEN as u64).expect("size mmap fixture");
            // SAFETY: the file covers the requested range and the mapping is released in Drop.
            let addr = unsafe {
                libc::mmap(
                    std::ptr::null_mut(),
                    Self::LEN,
                    prot,
                    flags,
                    file.as_raw_fd(),
                    0,
                )
            };
            assert_ne!(addr, libc::MAP_FAILED, "mmap fixture");
            // Leave the mapping alive after closing its file descriptor.
            Self { path, addr }
        }
    }

    impl Drop for MappedFixture {
        fn drop(&mut self) {
            // SAFETY: addr and LEN are the original successful mmap address and length.
            unsafe { libc::munmap(self.addr, Self::LEN) };
            let _ = fs::remove_file(&self.path);
        }
    }
}
