//! Bounded tail reads for oversized diagnostic sources.

use std::fs::{self, File};
use std::io::{self, Read, Seek, SeekFrom};

use super::{
    redact, system_time_ms, CollectedFile, MAX_SOURCE_BYTES, TRUNCATION_LINE_LOOKBACK_BYTES,
};

pub(super) struct OpenedSource {
    pub(super) name: String,
    pub(super) file: File,
    pub(super) metadata: fs::Metadata,
}

pub(super) fn read_opened_source(mut source: OpenedSource) -> io::Result<CollectedFile> {
    let file_len = source.metadata.len();
    let truncated = file_len > MAX_SOURCE_BYTES;
    let bytes = if truncated {
        let tail_start = file_len - MAX_SOURCE_BYTES;
        let read_start = tail_start.saturating_sub(TRUNCATION_LINE_LOOKBACK_BYTES);
        let read_len = file_len - read_start;
        source.file.seek(SeekFrom::Start(read_start))?;
        let mut window = Vec::with_capacity(read_len as usize);
        source.file.take(read_len).read_to_end(&mut window)?;
        // Metadata can go stale between stat and read (for example on log
        // rotation), so never slice past the bytes actually read.
        let cut = (tail_start - read_start) as usize;
        let cut = cut.min(window.len());
        // Keep a complete BEGIN line when the cut falls inside a private-key
        // block: the redactor must see the header to enter key-block mode.
        // Otherwise start at the line containing the cut so a marker whose
        // BEGIN line straddles the truncation boundary is still visible.
        // If read_start is 0 the whole prefix is one line and is kept; if the
        // lookback starts mid-file without a newline, keep a straddling BEGIN
        // marker when present and otherwise drop the partial first line: its
        // start is beyond the lookback, so it may hold only part of a secret
        // key name that the redactor cannot recognise.
        let start = if cut == 0 {
            0
        } else if let Some(marker_start) = private_key_block_start_before(&window[..cut]) {
            marker_start
        } else {
            match window[..cut].iter().rposition(|byte| *byte == b'\n') {
                Some(index) => index + 1,
                None if read_start == 0 => 0,
                None => match last_begin_marker_before(&window[..cut]) {
                    Some(marker_start) => marker_start,
                    None => window[cut..]
                        .iter()
                        .position(|byte| *byte == b'\n')
                        .map_or(window.len(), |index| cut + index + 1),
                },
            }
        };
        window.split_off(start)
    } else {
        source.file.seek(SeekFrom::Start(0))?;
        let mut bytes = Vec::with_capacity(file_len as usize);
        source.file.take(MAX_SOURCE_BYTES).read_to_end(&mut bytes)?;
        bytes
    };
    let content = String::from_utf8_lossy(&bytes).into_owned();
    Ok(CollectedFile {
        path: source.name,
        modified_at_ms: source.metadata.modified().ok().map(system_time_ms),
        content: redact(&content),
        truncated,
    })
}

/// Returns the start offset of an unclosed `BEGIN ... PRIVATE KEY-----` line
/// when `bytes` ends inside that private-key block.
fn private_key_block_start_before(bytes: &[u8]) -> Option<usize> {
    let mut block_start = None;
    let mut line_start = 0;
    while line_start < bytes.len() {
        let line_end = bytes[line_start..]
            .iter()
            .position(|byte| *byte == b'\n')
            .map(|offset| line_start + offset)
            .unwrap_or(bytes.len());
        let line = &bytes[line_start..line_end];
        let line = line.strip_suffix(b"\r").unwrap_or(line);
        if block_start.is_none() && is_private_key_marker(line, b"-----BEGIN ") {
            block_start = Some(line_start);
        } else if block_start.is_some() && is_private_key_marker(line, b"-----END ") {
            block_start = None;
        }
        line_start = line_end.saturating_add(1);
    }
    block_start
}

fn is_private_key_marker(line: &[u8], marker: &[u8]) -> bool {
    let upper = line.to_ascii_uppercase();
    let Some(start) = upper
        .windows(marker.len())
        .position(|window| window == marker)
    else {
        return false;
    };
    upper[start + marker.len()..]
        .windows(b"PRIVATE KEY-----".len())
        .any(|window| window == b"PRIVATE KEY-----")
}

fn last_begin_marker_before(bytes: &[u8]) -> Option<usize> {
    const BEGIN: &[u8] = b"-----BEGIN ";
    let search_start = bytes.len().saturating_sub(256);
    (search_start..bytes.len()).find(|&index| {
        let tail = &bytes[index..];
        if !tail.starts_with(b"-") {
            return false;
        }
        if tail.len() <= BEGIN.len() {
            BEGIN.starts_with(tail)
        } else {
            tail.starts_with(BEGIN)
        }
    })
}
