//! Decoding of `/proc/mounts` path fields.
//!
//! The kernel octal-escapes exactly four bytes in the mount paths it
//! renders — space (`\040`), tab (`\011`), newline (`\012`) and backslash
//! (`\134`; see `mangle_path` in `fs/proc_namespace.c`) — and passes
//! everything else, including non-UTF-8 bytes, through raw. Comparing the
//! rendered field verbatim against a real path therefore misses every
//! mountpoint containing one of the four (e.g. `/mnt/my skills`), blinding
//! stale-mount cleanup and force-unmount retry loops.
//!
//! All matching happens on raw bytes: a lossy UTF-8 view would conflate a
//! mounted invalid-byte path (`/mnt/\xff`) with a different valid-UTF-8
//! query (`/mnt/\u{FFFD}`), reporting a plain directory as mounted.
//! Pure byte logic; the callers stay platform-gated.

use std::borrow::Cow;

/// Kernel mount reached by an open descriptor, including a detached mount
/// returned by `open_tree` before publishing a backing bind.
pub fn fd_mount_id(fd: std::os::fd::BorrowedFd<'_>) -> std::io::Result<u64> {
    use std::os::fd::AsRawFd;
    let fields = std::fs::read_to_string(format!("/proc/self/fdinfo/{}", fd.as_raw_fd()))?;
    fields
        .lines()
        .find_map(|line| line.strip_prefix("mnt_id:"))
        .and_then(|value| value.trim().parse().ok())
        .ok_or_else(|| std::io::Error::other("descriptor mount ID unavailable"))
}

/// Whether the raw bytes of `/proc/mounts` list `target` (raw OS-string
/// bytes of a path, e.g. via `OsStrExt::as_bytes`) as a mountpoint.
pub fn mounts_contain_target(mounts: &[u8], target: &[u8]) -> bool {
    mounts
        .split(|&b| b == b'\n')
        .any(|line| line_mounts_target(line, target))
}

/// Sources and filesystem types at one exact mountpoint, including overmounts.
/// A managed FUSE session publishes its instance name in the source field.
pub fn sources_at<'a>(
    mounts: &'a [u8],
    target: &'a [u8],
) -> impl Iterator<Item = (&'a [u8], &'a [u8])> {
    mounts
        .split(|&b| b == b'\n')
        .filter(move |line| line_mounts_target(line, target))
        .filter_map(|line| Some((nth_field(line, 0)?, nth_field(line, 2)?)))
}

/// The mount ID of the entry mounting `target` in `/proc/self/mountinfo`.
///
/// Field 0 is the mount ID and field 4 the mountpoint, escape-rendered
/// exactly as in `/proc/mounts`. The mount ID identifies one mount
/// instance, so a caller can tell its own mount from a later mount placed
/// on the same path — which a path comparison alone cannot do.
///
/// When several entries share the path (over-mounts), the last one is the
/// topmost, i.e. the mount a caller addressing that path actually reaches.
pub fn mountinfo_id_for_target(mountinfo: &[u8], target: &[u8]) -> Option<u64> {
    mountinfo
        .split(|&b| b == b'\n')
        .filter_map(|line| {
            let path = nth_field(line, 4)?;
            if &*unescape_mount_field(path) != target {
                return None;
            }
            let id = nth_field(line, 0)?;
            std::str::from_utf8(id).ok()?.parse().ok()
        })
        .next_back()
}

/// Whether one `/proc/mounts` line mounts `target`: the second
/// whitespace-delimited field, escape-decoded, equals the target bytes.
/// Splitting the raw line on whitespace is safe — the escaped rendering
/// never contains literal whitespace inside a field.
fn line_mounts_target(line: &[u8], target: &[u8]) -> bool {
    match nth_field(line, 1) {
        Some(field) => &*unescape_mount_field(field) == target,
        None => false,
    }
}

/// The `idx`-th non-empty whitespace-delimited field of `line`.
fn nth_field(line: &[u8], idx: usize) -> Option<&[u8]> {
    line.split(|b: &u8| b.is_ascii_whitespace())
        .filter(|field| !field.is_empty())
        .nth(idx)
}

/// Decode one whitespace-delimited `/proc/mounts` path field at the byte
/// level.
///
/// A backslash not followed by three octal digits is kept verbatim — the
/// kernel never emits one, and guessing at malformed input would invent
/// paths.
fn unescape_mount_field(field: &[u8]) -> Cow<'_, [u8]> {
    if !field.contains(&b'\\') {
        return Cow::Borrowed(field);
    }
    let mut out = Vec::with_capacity(field.len());
    let mut i = 0;
    while i < field.len() {
        if field[i] == b'\\'
            && i + 3 < field.len()
            // \ooo encodes a single byte: the leading digit must be <= 3
            // (3*64 + 7*8 + 7 == 255), otherwise \400..\777 would wrap when
            // narrowed to u8 and invent unrelated bytes. The kernel never
            // emits those, so keep them verbatim like any other malformed
            // escape (see the malformed-escape test below).
            && field[i + 1] <= b'3'
            && field[i + 1..i + 4]
                .iter()
                .all(|b| (b'0'..=b'7').contains(b))
        {
            let digit = |b: u8| (b - b'0') as u32;
            let decoded = digit(field[i + 1]) * 64 + digit(field[i + 2]) * 8 + digit(field[i + 3]);
            out.push(decoded as u8);
            i += 4;
        } else {
            out.push(field[i]);
            i += 1;
        }
    }
    Cow::Owned(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plain_field_is_borrowed_unchanged() {
        assert!(matches!(
            unescape_mount_field(b"/mnt/plain"),
            Cow::Borrowed(_)
        ));
        // Non-ASCII passes through raw — the kernel does not escape it.
        assert_eq!(
            unescape_mount_field("/中文挂载点".as_bytes()).as_ref(),
            "/中文挂载点".as_bytes()
        );
    }

    #[test]
    fn kernel_escapes_decode_to_the_real_bytes() {
        assert_eq!(
            unescape_mount_field(br"/mnt/my\040skills").as_ref(),
            b"/mnt/my skills"
        );
        assert_eq!(unescape_mount_field(br"/a\011b").as_ref(), b"/a\tb");
        assert_eq!(unescape_mount_field(br"/a\012b").as_ref(), b"/a\nb");
        assert_eq!(unescape_mount_field(br"/a\134b").as_ref(), b"/a\\b");
        assert_eq!(
            unescape_mount_field(br"/\040a\134b\011c\040").as_ref(),
            b"/ a\\b\tc "
        );
    }

    #[test]
    fn malformed_escapes_are_kept_verbatim() {
        assert_eq!(
            unescape_mount_field(br"/trailing\").as_ref(),
            b"/trailing\\"
        );
        assert_eq!(
            unescape_mount_field(br"/short\04x").as_ref(),
            b"/short\\04x"
        );
        assert_eq!(
            unescape_mount_field(br"/non-octal\890").as_ref(),
            b"/non-octal\\890"
        );
    }

    #[test]
    fn octal_escapes_above_377_stay_verbatim() {
        // \400..\777 would wrap when narrowed to u8 and invent unrelated
        // bytes (\400 -> NUL, \500 -> '@', \777 -> \xff colliding with \377);
        // the kernel never emits them, so keep them verbatim.
        assert_eq!(unescape_mount_field(br"/x\400y").as_ref(), br"/x\400y");
        assert_eq!(unescape_mount_field(br"/x\500y").as_ref(), br"/x\500y");
        assert_eq!(unescape_mount_field(br"/x\777y").as_ref(), br"/x\777y");
        // \377 is still a real byte, and the guard must not disturb it or
        // the values below it.
        assert_eq!(unescape_mount_field(br"/x\377y").as_ref(), b"/x\xffy");
        assert_eq!(unescape_mount_field(br"/x\300y").as_ref(), b"/x\xc0y");
    }

    #[test]
    fn a_wrapping_escape_cannot_fabricate_a_mount_match() {
        // Decoding \400 to a NUL byte would make a mounted malformed field
        // match a target containing NUL, misleading stale-mount cleanup.
        let mounts = b"/dev/vda1 /mnt/x\\400end ext4 rw 0 0\n";
        assert!(!mounts_contain_target(mounts, b"/mnt/x\0end"));
        // The real escaped path still matches.
        assert!(mounts_contain_target(
            b"/dev/vda1 /mnt/my\\040skills ext4 rw 0 0\n",
            b"/mnt/my skills"
        ));
    }

    #[test]
    fn line_match_uses_the_unescaped_second_field() {
        let line = b"/dev/vda3 /mnt/my\\040skills ext4 rw,relatime 0 0";
        assert!(line_mounts_target(line, b"/mnt/my skills"));
        assert!(!line_mounts_target(line, br"/mnt/my\040skills"));
        assert!(!line_mounts_target(line, b"/mnt/other"));
        // Lines without a second field never match.
        assert!(!line_mounts_target(b"/dev/vda3", b"/dev/vda3"));
        assert!(!line_mounts_target(b"", b"/"));
    }

    #[test]
    fn invalid_bytes_do_not_collide_with_the_replacement_char() {
        // Regression for the lossy-comparison conflation: a mounted
        // invalid-byte path and a queried U+FFFD path are different
        // mountpoints and must never match each other.
        let mounts = b"fuse.skillfs /mnt/\xff fuse.skillfs rw,nosuid 0 0\n";
        let replacement = "/mnt/\u{FFFD}".as_bytes();
        assert!(!mounts_contain_target(mounts, replacement));
        assert!(mounts_contain_target(mounts, b"/mnt/\xff"));
        // The valid-UTF-8 side matches only its own mount.
        let mounts = "fuse.skillfs /mnt/\u{FFFD} fuse.skillfs rw,nosuid 0 0\n".as_bytes();
        assert!(mounts_contain_target(mounts, replacement));
        assert!(!mounts_contain_target(mounts, b"/mnt/\xff"));
    }

    #[test]
    fn multi_line_table_scans_every_line() {
        let mounts = b"proc /proc proc rw 0 0\n/dev/vda3 /mnt/my\\040skills ext4 rw 0 0\ntmpfs /tmp tmpfs rw 0 0\n";
        assert!(mounts_contain_target(mounts, b"/mnt/my skills"));
        assert!(mounts_contain_target(mounts, b"/tmp"));
        assert!(!mounts_contain_target(mounts, b"/mnt/absent"));
    }

    #[test]
    fn mountinfo_id_reads_the_first_field_of_the_matching_entry() {
        let table = b"22 97 0:21 / /sys rw,relatime shared:2 - sysfs sysfs rw\n\
                      431 25 0:57 / /mnt/skills rw,nosuid shared:9 - fuse.skillfs skillfs rw\n";
        assert_eq!(mountinfo_id_for_target(table, b"/mnt/skills"), Some(431));
        assert_eq!(mountinfo_id_for_target(table, b"/sys"), Some(22));
        assert_eq!(mountinfo_id_for_target(table, b"/mnt/absent"), None);
    }

    #[test]
    fn mountinfo_id_unescapes_the_mountpoint_field() {
        let table = b"77 25 0:57 / /mnt/my\\040skills rw - fuse.skillfs skillfs rw\n";
        assert_eq!(mountinfo_id_for_target(table, b"/mnt/my skills"), Some(77));
        assert_eq!(mountinfo_id_for_target(table, br"/mnt/my\040skills"), None);
    }

    #[test]
    fn mountinfo_id_of_an_over_mount_is_the_topmost_entry() {
        // Two mounts on one path: the later entry is the one a caller
        // addressing that path reaches, so cleanup must compare against it.
        let table = b"77 25 0:57 / /mnt/skills rw - fuse.skillfs skillfs rw\n\
                      88 25 0:58 / /mnt/skills rw - fuse.skillfs skillfs rw\n";
        assert_eq!(mountinfo_id_for_target(table, b"/mnt/skills"), Some(88));
    }

    #[test]
    fn mountinfo_id_matches_invalid_bytes_without_colliding() {
        let table = b"77 25 0:57 / /mnt/\xff rw - fuse.skillfs skillfs rw\n";
        assert_eq!(mountinfo_id_for_target(table, b"/mnt/\xff"), Some(77));
        assert_eq!(
            mountinfo_id_for_target(table, "/mnt/\u{FFFD}".as_bytes()),
            None
        );
    }

    #[test]
    fn mountinfo_id_rejects_a_malformed_id_field() {
        let table = b"not-an-id 25 0:57 / /mnt/skills rw - fuse.skillfs skillfs rw\n";
        assert_eq!(mountinfo_id_for_target(table, b"/mnt/skills"), None);
        // A line too short to carry a mountpoint field never matches.
        assert_eq!(
            mountinfo_id_for_target(b"77 25 0:57 /", b"/mnt/skills"),
            None
        );
    }
}
