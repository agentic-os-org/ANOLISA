//! Bounded tail reads for diagnostic sources.

use std::io::{self, Read, Seek, SeekFrom};

/// Reads at most `max` bytes from the end of a source of `len` bytes. When the
/// source is longer, the read starts one byte before the cut: a partial first
/// line, which may hold only part of a secret's key name, is dropped, while a
/// line that starts exactly at the cut is kept. The read is anchored at `len`,
/// so bytes appended after `len` was taken are ignored.
pub(super) fn read_tail(file: &mut (impl Read + Seek), len: u64, max: u64) -> io::Result<Vec<u8>> {
    let truncated = len > max;
    let window = len.min(max + u64::from(truncated));
    file.seek(SeekFrom::Start(len - window))?;
    let mut bytes = Vec::with_capacity(window as usize);
    file.take(window).read_to_end(&mut bytes)?;
    if truncated {
        let cut = bytes.iter().position(|&byte| byte == b'\n');
        bytes.drain(..cut.map_or(bytes.len(), |index| index + 1));
    }
    Ok(bytes)
}
