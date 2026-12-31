//! `mem_read` and `mem_diff` enforce `max_read_bytes` on the bytes they read.

use agent_memory::config::AppConfig;
use agent_memory::error::MemoryError;
use agent_memory::mount::MountStrategyKind;
use agent_memory::service::MemoryService;
use tempfile::TempDir;

fn service(cap: u64) -> (TempDir, MemoryService) {
    let tmp = tempfile::tempdir().unwrap();
    let mut config = AppConfig::default();
    config.memory.paths.base_dir = tmp.path().join("data").to_string_lossy().into_owned();
    config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().into_owned();
    config.memory.mount.strategy = MountStrategyKind::Userland;
    config.memory.index.enabled = false;
    config.memory.git.enabled = false;
    config.memory.max_read_bytes = cap;
    (tmp, MemoryService::new(config).unwrap())
}

#[test]
fn read_accepts_file_at_exact_read_cap() {
    let (_tmp, svc) = service(10);
    svc.write("notes/cap.md", "0123456789", false).unwrap();

    assert_eq!(svc.read("notes/cap.md").unwrap(), "0123456789");
}

#[test]
fn read_rejects_file_above_read_cap_with_limit_error() {
    let (_tmp, svc) = service(5);
    svc.write("notes/over.md", "0123456789", false).unwrap();

    let err = svc.read("notes/over.md").unwrap_err();

    assert!(
        matches!(err, MemoryError::InvalidArgument(ref msg) if msg.contains("exceeds read limit")),
        "expected read-limit error, got {err:?}"
    );
}

#[test]
fn diff_rejects_either_input_above_read_cap() {
    let (_tmp, svc) = service(5);
    svc.write("notes/small.md", "ok", false).unwrap();
    svc.write("notes/large.md", "0123456789", false).unwrap();

    for (left, right) in [
        ("notes/large.md", "notes/small.md"),
        ("notes/small.md", "notes/large.md"),
    ] {
        let err = svc.diff(left, right).unwrap_err();
        assert!(
            matches!(err, MemoryError::InvalidArgument(ref msg) if msg.contains("exceeds read limit")),
            "expected read-limit error for {left} vs {right}, got {err:?}"
        );
    }
}

#[test]
fn read_zero_cap_still_accepts_empty_file() {
    let (_tmp, svc) = service(0);
    svc.write("notes/empty.md", "", false).unwrap();

    assert_eq!(svc.read("notes/empty.md").unwrap(), "");
}

#[test]
fn read_missing_file_returns_not_found() {
    let (_tmp, svc) = service(32);

    let err = svc.read("notes/missing.md").unwrap_err();

    assert!(
        matches!(err, MemoryError::NotFound(_)),
        "expected NotFound, got {err:?}"
    );
}

#[test]
fn read_directory_is_rejected_as_invalid_argument() {
    let (_tmp, svc) = service(32);
    svc.mkdir("notes").unwrap();

    let err = svc.read("notes").unwrap_err();

    assert!(
        matches!(err, MemoryError::InvalidArgument(ref msg) if msg.contains("not a file")),
        "expected InvalidArgument for directory, got {err:?}"
    );
}

#[test]
fn read_zero_cap_rejects_nonempty_file() {
    let (_tmp, svc) = service(0);
    svc.write("notes/one.md", "x", false).unwrap();

    let err = svc.read("notes/one.md").unwrap_err();

    assert!(
        matches!(err, MemoryError::InvalidArgument(ref msg) if msg.contains("exceeds read limit")),
        "expected read-limit error, got {err:?}"
    );
}

#[test]
fn read_counts_utf8_bytes_for_the_cap() {
    let (_tmp, svc) = service(2);
    svc.write("notes/accent.md", "é", false).unwrap();

    assert_eq!(svc.read("notes/accent.md").unwrap(), "é");
}

#[test]
fn diff_accepts_both_inputs_at_cap() {
    let (_tmp, svc) = service(10);
    svc.write("notes/a.md", "0123456789", false).unwrap();
    svc.write("notes/b.md", "abcdefghij", false).unwrap();

    let patch = svc.diff("notes/a.md", "notes/b.md").unwrap();

    assert!(patch.contains("-0123456789"));
    assert!(patch.contains("+abcdefghij"));
}

#[test]
fn diff_rejects_directory_input_before_reading() {
    let (_tmp, svc) = service(32);
    svc.write("notes/a.md", "line\n", false).unwrap();
    svc.mkdir("folder").unwrap();

    let err = svc.diff("folder", "notes/a.md").unwrap_err();

    assert!(
        matches!(err, MemoryError::InvalidArgument(ref msg) if msg.contains("not a file")),
        "expected InvalidArgument for directory, got {err:?}"
    );
}

#[test]
fn diff_rejects_missing_second_input() {
    let (_tmp, svc) = service(32);
    svc.write("notes/a.md", "line\n", false).unwrap();

    let err = svc.diff("notes/a.md", "notes/missing.md").unwrap_err();

    assert!(
        matches!(err, MemoryError::NotFound(_)),
        "expected NotFound, got {err:?}"
    );
}

#[test]
fn read_rejects_non_utf8_file_with_utf8_wording() {
    let (_tmp, svc) = service(32);
    std::fs::create_dir_all(svc.mount.root.join("notes")).unwrap();
    std::fs::write(svc.mount.root.join("notes/bin.dat"), [0xff, 0xfe, 0x00, b'a']).unwrap();

    let err = svc.read("notes/bin.dat").unwrap_err();

    let message = err.to_string();
    assert!(
        message.contains("UTF-8"),
        "expected the documented UTF-8 wording, got {message}"
    );
    assert!(
        message.contains("notes/bin.dat"),
        "expected the failing path in {message}"
    );
}

#[test]
fn diff_rejects_non_utf8_input_with_utf8_wording() {
    let (_tmp, svc) = service(32);
    svc.write("notes/text.md", "text\n", false).unwrap();
    std::fs::write(svc.mount.root.join("notes/bin.dat"), [0xff, 0xfe, 0x00, b'a']).unwrap();

    for (left, right) in [
        ("notes/bin.dat", "notes/text.md"),
        ("notes/text.md", "notes/bin.dat"),
    ] {
        let err = svc.diff(left, right).unwrap_err();

        let message = err.to_string();
        assert!(
            message.contains("UTF-8"),
            "expected the documented UTF-8 wording for {left} vs {right}, got {message}"
        );
        assert!(
            message.contains("notes/bin.dat"),
            "expected the non-UTF-8 path in {message}"
        );
    }
}
