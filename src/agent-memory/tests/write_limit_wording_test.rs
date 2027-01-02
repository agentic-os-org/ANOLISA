//! Write-side size-limit errors name the target path and the documented limit.

use agent_memory::config::AppConfig;
use agent_memory::error::MemoryError;
use agent_memory::mount::MountStrategyKind;
use agent_memory::service::MemoryService;
use tempfile::TempDir;

fn service(write_cap: u64, append_cap: u64, read_cap: u64) -> (TempDir, MemoryService) {
    let tmp = tempfile::tempdir().unwrap();
    let mut config = AppConfig::default();
    config.memory.paths.base_dir = tmp.path().join("data").to_string_lossy().into_owned();
    config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().into_owned();
    config.memory.mount.strategy = MountStrategyKind::Userland;
    config.memory.index.enabled = false;
    config.memory.git.enabled = false;
    config.memory.consolidation.enabled = false;
    config.memory.max_write_bytes = write_cap;
    config.memory.max_append_bytes = append_cap;
    config.memory.max_read_bytes = read_cap;
    (tmp, MemoryService::new(config).unwrap())
}

#[test]
fn write_cap_error_names_the_target_path() {
    let (_tmp, svc) = service(4, 1024, 1024);

    let err = svc.write("notes/over.md", "0123456789", false).unwrap_err();

    assert!(
        matches!(&err, MemoryError::InvalidArgument(msg) if msg.contains("file 'notes/over.md' exceeds write limit")),
        "expected a path-named write-limit error, got {err:?}"
    );
}

#[test]
fn append_cap_error_names_the_target_path() {
    let (_tmp, svc) = service(1024, 4, 1024);

    let err = svc.append("notes/log.md", "0123456789").unwrap_err();

    assert!(
        matches!(&err, MemoryError::InvalidArgument(msg) if msg.contains("file 'notes/log.md' exceeds write limit")),
        "expected a path-named write-limit error, got {err:?}"
    );
}

#[test]
fn edit_replacement_cap_error_names_the_target_path() {
    let (_tmp, svc) = service(16, 1024, 1024);
    svc.write("notes/note.md", "hello world!", false).unwrap();

    let err = svc.edit("notes/note.md", "world", &"x".repeat(20)).unwrap_err();

    assert!(
        matches!(&err, MemoryError::InvalidArgument(msg) if msg.contains("file 'notes/note.md' exceeds write limit")),
        "expected a path-named write-limit error, got {err:?}"
    );
}

#[test]
fn edit_result_cap_error_names_the_target_path() {
    let (_tmp, svc) = service(15, 1024, 1024);
    svc.write("notes/note.md", "hello world!", false).unwrap();

    let err = svc.edit("notes/note.md", "!", "123456").unwrap_err();

    assert!(
        matches!(&err, MemoryError::InvalidArgument(msg) if msg.contains("file 'notes/note.md' exceeds write limit")),
        "expected a path-named write-limit error, got {err:?}"
    );
}

#[test]
fn edit_file_cap_uses_the_read_limit_wording() {
    let (_tmp, svc) = service(1024, 1024, 4);
    svc.write("notes/over.md", "0123456789", false).unwrap();

    let err = svc.edit("notes/over.md", "0", "1").unwrap_err();

    assert!(
        matches!(&err, MemoryError::InvalidArgument(msg) if msg.contains("file 'notes/over.md' exceeds read limit")),
        "expected a read-limit error, got {err:?}"
    );
}
