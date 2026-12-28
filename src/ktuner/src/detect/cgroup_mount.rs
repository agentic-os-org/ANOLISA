//! Translate the unified membership into the view of the cgroup2 mount.

use super::{cgroup_lines, cgroup_v2_relative_path, path_from_bytes};
use std::fs;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

/// A bind mount of /team exposes /team/job as /job. Do this once before
/// the quota, effective cpuset and memory walks so all three start at the
/// same directory. Leave v1 records and unavailable mount data alone.
pub(super) fn read_membership(root: &Path, path: &Path) -> Vec<u8> {
    let raw = fs::read(path).unwrap_or_default();
    let Some(member) = cgroup_v2_relative_path(&raw) else {
        return raw;
    };
    if member == Path::new("/") {
        return raw;
    }
    let Ok(mountinfo) = fs::read(path.with_file_name("mountinfo")) else {
        return raw;
    };
    let Some(subtree) = mounted_subtree(root, &mountinfo) else {
        return raw;
    };
    let Ok(relative) = member.strip_prefix(subtree) else {
        return raw;
    };

    let mut adjusted = Vec::with_capacity(raw.len());
    for line in raw.split_inclusive(|&b| b == b'\n') {
        if line.starts_with(b"0::") {
            adjusted.extend_from_slice(b"0::/");
            adjusted.extend_from_slice(relative.as_os_str().as_bytes());
            adjusted.push(b'\n');
        } else {
            adjusted.extend_from_slice(line);
        }
    }
    adjusted
}

// At a stacked mount point the visible mount is the one that is not
// another mount's parent (proc_pid_mountinfo(5), fields 1 and 2).
fn mounted_subtree(root: &Path, mountinfo: &[u8]) -> Option<PathBuf> {
    let mounts: Vec<_> = cgroup_lines(mountinfo)
        .filter_map(|line| {
            let mut fields = line.split(|&b| b == b' ');
            let id = fields.next()?;
            let parent = fields.next()?;
            let subtree = fields.nth(1)?;
            let point = fields.next()?;
            if point != root.as_os_str().as_bytes() {
                return None;
            }
            fields.find(|&field| field == b"-")?;
            Some((id, parent, subtree, fields.next()?))
        })
        .collect();
    let &(_, _, subtree, kind) = mounts
        .iter()
        .find(|(id, ..)| !mounts.iter().any(|(_, parent, ..)| parent == id))?;
    if kind != b"cgroup2" || subtree == b"/" || !subtree.starts_with(b"/") {
        return None;
    }

    decode_root(subtree)
}

// mountinfo escapes whitespace and backslashes. Membership is raw
// bytes, including names that are not valid UTF-8.
fn decode_root(subtree: &[u8]) -> Option<PathBuf> {
    let mut decoded = Vec::with_capacity(subtree.len());
    let mut bytes = subtree.iter().copied();
    while let Some(byte) = bytes.next() {
        decoded.push(if byte == b'\\' {
            match [bytes.next()?, bytes.next()?, bytes.next()?] {
                [b'0', b'4', b'0'] => b' ',
                [b'0', b'1', b'1'] => b'\t',
                [b'0', b'1', b'2'] => b'\n',
                [b'1', b'3', b'4'] => b'\\',
                _ => return None,
            }
        } else {
            byte
        });
    }
    Some(path_from_bytes(&decoded))
}
