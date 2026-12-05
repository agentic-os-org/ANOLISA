//! The actual parser read must be bounded even when metadata understates its size.

#![cfg(unix)]

use skillfs_core::parser::{ParseError, parse_skill_file_with_limit};
use std::ffi::CString;
use std::io::Write;
use std::os::unix::ffi::OsStrExt;

const SKILL: &[u8] = b"---\nname: example\ndescription: Example skill\n---\n\nBody\n";

fn parse_stream(content: &[u8], limit: usize) -> Result<skillfs_core::SkillEntry, ParseError> {
    let root = tempfile::tempdir().expect("temporary skill directory");
    let path = root.path().join("SKILL.md");
    let c_path = CString::new(path.as_os_str().as_bytes()).expect("path without NUL");
    // A FIFO gives a deterministic zero-length metadata snapshot. A regular
    // skill being edited can likewise supply more bytes than its earlier stat.
    // SAFETY: c_path is NUL-terminated and remains valid for the call.
    assert_eq!(unsafe { libc::mkfifo(c_path.as_ptr(), 0o600) }, 0);
    let writer_path = path.clone();
    let bytes = content.to_vec();
    let writer = std::thread::spawn(move || {
        let mut file = std::fs::OpenOptions::new()
            .write(true)
            .open(writer_path)
            .expect("open stream writer");
        if let Err(error) = file.write_all(&bytes) {
            // A bounded reader may close before the writer finishes.
            assert_eq!(error.kind(), std::io::ErrorKind::BrokenPipe);
        }
    });
    let result = parse_skill_file_with_limit(&path, limit);
    writer.join().expect("stream writer completed");
    result
}

#[test]
fn actual_read_rejects_content_larger_than_the_metadata_length() {
    let limit = SKILL.len() - 1;
    let error = parse_stream(SKILL, limit).expect_err("the actual read exceeds the limit");
    assert!(
        matches!(error, ParseError::FileTooLarge { size, max } if size == limit + 1 && max == limit)
    );
}

#[test]
fn actual_read_checks_size_before_decoding_utf8() {
    let limit = 8;
    let error = parse_stream(&[0xff; 32], limit).expect_err("oversize input is rejected first");
    assert!(matches!(
        error,
        ParseError::FileTooLarge { size: 9, max: 8 }
    ));
}

#[test]
fn actual_read_accepts_a_skill_exactly_at_the_limit() {
    for limit in [SKILL.len(), usize::MAX] {
        let entry = parse_stream(SKILL, limit).expect("the limit is inclusive");
        assert_eq!(entry.metadata.name, "example");
        assert!(entry.parse_status.is_ok());
    }
}
