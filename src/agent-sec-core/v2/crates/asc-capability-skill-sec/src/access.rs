//! Caller-side POSIX access evaluation for opt-in ownership isolation.
//!
//! The daemon runs as root, so a caller's own kernel checks never happen for it. This module
//! re-evaluates the caller's effective identity: primary and supplementary groups from the local
//! account database, mode bits, and a POSIX access ACL. Every uncertainty denies access.

use crate::ledger::storage::Directory;
use crate::{SkillSecError, check_deadline, io_error};
use rustix::fs::{Mode, OFlags, open, openat};
use std::fs::File;
use std::os::unix::fs::MetadataExt as _;
use std::path::Component;
use std::time::Instant;

const EXEC: u32 = 0o1;
const READ: u32 = 0o4;
const RANK: u32 = 0o7;

/// Authenticated caller identity plus the group set used for access decisions.
#[derive(Debug, Clone)]
pub(crate) struct Caller {
    pub(crate) uid: u32,
    groups: Vec<u32>,
}

impl Caller {
    /// `resolve_groups` performs an NSS lookup; callers pass false unless a shared verdict is possible.
    pub(crate) fn new(uid: u32, gid: u32, resolve_groups: bool) -> Self {
        Self {
            uid,
            groups: if resolve_groups {
                groups(uid, gid)
            } else {
                vec![gid]
            },
        }
    }

    fn in_group(&self, gid: u32) -> bool {
        self.groups.contains(&gid)
    }
}

/// Checks read access to a Skill directory exactly as the caller would traverse it.
///
/// Every ancestor requires search permission and the Skill root itself read and search
/// permission. Symbolic links are never followed: the verified root path is canonical.
///
/// # Errors
/// Propagates descriptor failures and deadline expiry; an unreadable parent denies access.
pub(crate) fn readable(
    directory: &Directory,
    caller: &Caller,
    deadline: Instant,
) -> Result<bool, SkillSecError> {
    let path = directory.path.as_path();
    let parent = path
        .parent()
        .ok_or_else(|| SkillSecError::Invalid("Skill path has no parent".into()))?;
    let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let mut current = File::from(open("/", flags, Mode::empty()).map_err(|e| io_error(path, e))?);
    if !permits(&current, path, caller, EXEC)? {
        return Ok(false);
    }
    for part in parent.components() {
        match part {
            Component::RootDir => {}
            Component::Normal(name) => {
                check_deadline(deadline)?;
                current = File::from(
                    openat(&current, name, flags, Mode::empty()).map_err(|e| io_error(path, e))?,
                );
                if !permits(&current, path, caller, EXEC)? {
                    return Ok(false);
                }
            }
            _ => return Ok(false),
        }
    }
    permits(&directory.file, path, caller, READ | EXEC)
}

fn permits(
    file: &File,
    path: &std::path::Path,
    caller: &Caller,
    required: u32,
) -> Result<bool, SkillSecError> {
    if caller.uid == 0 {
        return Ok(true);
    }
    let metadata = file.metadata().map_err(|e| io_error(path, e))?;
    let (owner, group) = (metadata.uid(), metadata.gid());
    let granted = match access_acl(file) {
        Some(acl) => match acl_granted(&acl, caller, owner, group) {
            Some(granted) => granted,
            None => return Ok(false),
        },
        None => mode_granted(metadata.mode(), owner, group, caller),
    };
    Ok(granted & required == required)
}

fn mode_granted(mode: u32, owner: u32, group: u32, caller: &Caller) -> u32 {
    if caller.uid == owner {
        (mode >> 6) & RANK
    } else if caller.in_group(group) {
        (mode >> 3) & RANK
    } else {
        mode & RANK
    }
}

/// Retrieves the access ACL, or `None` only when the filesystem confirms there is none.
///
/// Every other outcome — an oversized or racing entry, `ERANGE`, or any other retrieval
/// failure — returns a malformed byte string, which [`acl_granted`] denies rather than
/// falling back to mode bits.
fn access_acl(file: &File) -> Option<Vec<u8>> {
    const NAME: &str = "system.posix_acl_access";
    const MAX_BYTES: usize = 64 * 1024;
    let mut probe = [0u8; 0];
    match rustix::fs::fgetxattr(file, NAME, &mut probe) {
        Ok(size) if size == 0 || size > MAX_BYTES => Some(Vec::new()),
        Ok(size) => {
            let mut buffer = vec![0u8; size];
            match rustix::fs::fgetxattr(file, NAME, buffer.as_mut_slice()) {
                Ok(read) if read == size => {
                    buffer.truncate(read);
                    Some(buffer)
                }
                // A size race or short read leaves an untrustworthy entry.
                Ok(_) | Err(_) => Some(Vec::new()),
            }
        }
        Err(error) if absent(error) => None,
        Err(_) => Some(Vec::new()),
    }
}

/// Whether `error` confirms the entry does not exist on this platform.
fn absent(error: rustix::io::Errno) -> bool {
    use rustix::io::Errno;
    if error == Errno::NODATA || error == Errno::NOTSUP {
        return true;
    }
    #[cfg(any(
        target_vendor = "apple",
        target_os = "freebsd",
        target_os = "netbsd",
        target_os = "openbsd",
        target_os = "dragonfly",
        target_os = "haiku"
    ))]
    if error == Errno::NOATTR {
        return true;
    }
    false
}

const ACL_VERSION: u32 = 2;
const ACL_USER_OBJ: u16 = 0x01;
const ACL_USER: u16 = 0x02;
const ACL_GROUP_OBJ: u16 = 0x04;
const ACL_GROUP: u16 = 0x08;
const ACL_MASK: u16 = 0x10;
const ACL_OTHER: u16 = 0x20;

/// Returns the caller's granted permission bits, or `None` for a malformed ACL.
fn acl_granted(acl: &[u8], caller: &Caller, owner: u32, group: u32) -> Option<u32> {
    if acl.len() < 4
        || u32::from_le_bytes(acl.get(..4)?.try_into().ok()?) != ACL_VERSION
        || !(acl.len() - 4).is_multiple_of(8)
    {
        return None;
    }
    let (mut user_obj, mut group_obj, mut other) = (None, None, None);
    let (mut mask, mut named_user, mut has_named) = (None, None, false);
    let mut named_groups = Vec::new();
    for entry in acl[4..].as_chunks::<8>().0 {
        let tag = u16::from_le_bytes([entry[0], entry[1]]);
        let perm = u32::from(u16::from_le_bytes([entry[2], entry[3]])) & RANK;
        let id = u32::from_le_bytes([entry[4], entry[5], entry[6], entry[7]]);
        match tag {
            ACL_USER_OBJ => user_obj = Some(perm),
            ACL_GROUP_OBJ => group_obj = Some(perm),
            ACL_OTHER => other = Some(perm),
            ACL_MASK => mask = Some(perm),
            ACL_USER => {
                has_named = true;
                if id == caller.uid {
                    named_user = Some(perm);
                }
            }
            ACL_GROUP => {
                has_named = true;
                if caller.in_group(id) {
                    named_groups.push(perm);
                }
            }
            _ => return None,
        }
    }
    let (user_obj, group_obj, other) = (user_obj?, group_obj?, other?);
    if caller.uid == owner {
        return Some(user_obj);
    }
    if let Some(perm) = named_user {
        return Some(perm & mask?);
    }
    let mut granted = 0;
    let mut group_class = false;
    if caller.in_group(group) {
        granted |= group_obj;
        group_class = true;
    }
    for perm in named_groups {
        granted |= perm;
        group_class = true;
    }
    if group_class {
        return Some(granted & mask?);
    }
    if has_named && mask.is_none() {
        // The kernel requires a mask entry beside named entries; refuse an inconsistent ACL.
        return None;
    }
    Some(other)
}

/// Supplementary groups from the local account database; an unknown caller gets its primary GID.
#[cfg(target_os = "linux")]
fn groups(uid: u32, gid: u32) -> Vec<u32> {
    use std::collections::BTreeSet;
    let mut groups = BTreeSet::from([gid]);
    let user = nix::unistd::User::from_uid(nix::unistd::Uid::from_raw(uid));
    if let Ok(Some(user)) = user
        && let Ok(name) = std::ffi::CString::new(user.name)
        && let Ok(list) = nix::unistd::getgrouplist(&name, nix::unistd::Gid::from_raw(gid))
    {
        groups.extend(list.into_iter().map(nix::unistd::Gid::as_raw));
    }
    groups.into_iter().collect()
}

/// Apple has no `getgrouplist`; undeclared supplementary groups stay unprivileged here.
#[cfg(not(target_os = "linux"))]
fn groups(_uid: u32, gid: u32) -> Vec<u32> {
    vec![gid]
}

#[cfg(test)]
mod tests {
    use super::*;

    fn caller(uid: u32, groups: &[u32]) -> Caller {
        Caller {
            uid,
            groups: groups.to_vec(),
        }
    }

    #[test]
    fn oversized_acl_is_read_in_full_and_named_user_denial_applies() {
        use std::os::unix::fs::{MetadataExt as _, PermissionsExt as _};
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("entry");
        std::fs::write(&path, b"x").unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
        let mut entries = vec![(ACL_USER_OBJ, 0o7, u32::MAX), (ACL_USER, 0o0, 4242)];
        entries.push((ACL_GROUP_OBJ, 0o0, u32::MAX));
        for id in 100_000..100_600_u32 {
            entries.push((ACL_GROUP, 0o4, id));
        }
        entries.push((ACL_MASK, 0o7, u32::MAX));
        entries.push((ACL_OTHER, 0o4, u32::MAX));
        let bytes = acl(&entries);
        // Larger than any fixed retrieval buffer: a short read must not fall back to modes.
        assert!(bytes.len() > 4096);
        let file = File::open(&path).unwrap();
        if rustix::fs::fsetxattr(
            &file,
            "system.posix_acl_access",
            &bytes,
            rustix::fs::XattrFlags::empty(),
        )
        .is_err()
        {
            return;
        }
        assert_eq!(access_acl(&file).expect("ACL present"), bytes);
        let metadata = file.metadata().unwrap();
        let caller = caller(4242, &[]);
        assert_eq!(
            mode_granted(metadata.mode(), metadata.uid(), metadata.gid(), &caller) & READ,
            READ
        );
        assert!(!permits(&file, &path, &caller, READ).unwrap());
    }

    #[test]
    fn mode_bits_follow_owner_group_and_other_classes() {
        assert_eq!(mode_granted(0o640, 1000, 100, &caller(1000, &[1])), 0o6);
        assert_eq!(mode_granted(0o640, 1000, 100, &caller(1001, &[100])), 0o4);
        assert_eq!(mode_granted(0o640, 1000, 100, &caller(1001, &[200])), 0);
        assert_eq!(mode_granted(0o750, 1000, 100, &caller(1001, &[100])), 0o5);
        assert_eq!(mode_granted(0o705, 1000, 100, &caller(1001, &[100])), 0o0);
        assert_eq!(mode_granted(0o705, 1000, 100, &caller(1001, &[200])), 0o5);
    }

    fn acl(entries: &[(u16, u32, u32)]) -> Vec<u8> {
        let mut bytes = ACL_VERSION.to_le_bytes().to_vec();
        for (tag, perm, id) in entries {
            bytes.extend_from_slice(&tag.to_le_bytes());
            bytes.extend_from_slice(&u16::try_from(*perm).unwrap_or(u16::MAX).to_le_bytes());
            bytes.extend_from_slice(&id.to_le_bytes());
        }
        bytes
    }

    #[test]
    fn acl_named_entries_are_masked_and_malformed_acl_denies() {
        let entries = [
            (ACL_USER_OBJ, 0o7, u32::MAX),
            (ACL_USER, 0o7, 4242),
            (ACL_GROUP_OBJ, 0o0, u32::MAX),
            (ACL_MASK, 0o4, u32::MAX),
            (ACL_OTHER, 0o0, u32::MAX),
        ];
        let bytes = acl(&entries);
        assert_eq!(
            acl_granted(&bytes, &caller(1000, &[100]), 1000, 100),
            Some(0o7)
        );
        assert_eq!(
            acl_granted(&bytes, &caller(4242, &[100]), 1000, 100),
            Some(0o4)
        );
        assert_eq!(
            acl_granted(&bytes, &caller(1001, &[100]), 1000, 100),
            Some(0o0)
        );
        let unmasked = acl(&entries[..4]);
        assert_eq!(
            acl_granted(&unmasked, &caller(4242, &[100]), 1000, 100),
            None
        );
        assert_eq!(acl_granted(&[2, 0, 0, 0, 1], &caller(1, &[1]), 1, 1), None);
    }

    #[test]
    fn acl_group_class_unions_base_and_named_groups() {
        let bytes = acl(&[
            (ACL_USER_OBJ, 0o7, u32::MAX),
            (ACL_GROUP_OBJ, 0o1, u32::MAX),
            (ACL_GROUP, 0o4, 200),
            (ACL_MASK, 0o7, u32::MAX),
            (ACL_OTHER, 0o0, u32::MAX),
        ]);
        assert_eq!(
            acl_granted(&bytes, &caller(1000, &[100]), 999, 100),
            Some(0o1)
        );
        assert_eq!(
            acl_granted(&bytes, &caller(1000, &[200]), 999, 100),
            Some(0o4)
        );
        assert_eq!(
            acl_granted(&bytes, &caller(1000, &[100, 200]), 999, 100),
            Some(0o5)
        );
    }
}
