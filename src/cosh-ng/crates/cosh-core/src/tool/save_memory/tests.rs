use super::*;
use std::fs;
use std::os::unix::fs::{symlink, MetadataExt, PermissionsExt};
use std::path::Path;

mod subprocess;

fn context(dir: &Path) -> ToolContext {
    ToolContext::new(dir.to_path_buf(), "test".to_string(), dir.to_path_buf())
}

#[tokio::test]
async fn saves_project_memory_once() {
    let dir = tempfile::tempdir().unwrap();
    let params = serde_json::json!({
        "fact": "  - prefer   cargo nextest  ",
        "scope": "project"
    });

    let first = SaveMemoryTool
        .invoke(params.clone(), &context(dir.path()))
        .await
        .unwrap();
    let second = SaveMemoryTool
        .invoke(params, &context(dir.path()))
        .await
        .unwrap();

    assert!(!first.is_error);
    assert!(second.output.contains("already exists"));
    let content = std::fs::read_to_string(dir.path().join(".copilot-shell/CONTEXT.md")).unwrap();
    assert_eq!(content, "## Saved Memories\n- prefer cargo nextest\n");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn preserves_concurrent_memories() {
    let dir = tempfile::tempdir().unwrap();
    let project_root = dir.path().to_path_buf();
    let mut tasks = Vec::new();

    for index in 0..8 {
        let project_root = project_root.clone();
        tasks.push(tokio::spawn(async move {
            SaveMemoryTool
                .invoke(
                    serde_json::json!({
                        "fact": format!("concurrent fact {index}"),
                        "scope": "project"
                    }),
                    &context(&project_root),
                )
                .await
        }));
    }
    let mut outcomes = Vec::new();
    for task in tasks {
        outcomes.push(
            task.await
                .map(|result| result.map(|result| result.is_error)),
        );
    }
    assert!(
        outcomes
            .iter()
            .all(|result| matches!(result, Ok(Ok(false)))),
        "concurrent memory outcomes: {outcomes:?}"
    );

    let content = std::fs::read_to_string(dir.path().join(".copilot-shell/CONTEXT.md")).unwrap();
    for index in 0..8 {
        assert!(content.contains(&format!("- concurrent fact {index}")));
    }
}

#[test]
fn inserts_memory_before_the_next_section() {
    let existing = "# Context\n\n## Saved Memories\n- existing\n\n## Rules\nKeep this.";

    let updated = add_memory(existing, "- new fact");

    assert_eq!(
        updated,
        "# Context\n\n## Saved Memories\n- existing\n- new fact\n\n## Rules\nKeep this."
    );
}

#[test]
fn ignores_saved_memories_text_outside_an_exact_header() {
    let existing = "### Saved Memories\nMention ## Saved Memories inline.";

    let updated = add_memory(existing, "- new fact");

    assert_eq!(
        updated,
        "### Saved Memories\nMention ## Saved Memories inline.\n\n\
         ## Saved Memories\n- new fact\n"
    );
}

#[tokio::test]
async fn preserves_existing_context_and_permissions() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join(".copilot-shell/CONTEXT.md");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let original = "# Project rules\nKeep the existing instructions.\n";
    fs::write(&path, original).unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o640)).unwrap();

    let result = SaveMemoryTool
        .invoke(
            serde_json::json!({"fact": "Remember the new decision"}),
            &context(directory.path()),
        )
        .await
        .unwrap();

    assert!(!result.is_error, "{}", result.output);
    assert_eq!(
        fs::read_to_string(&path).unwrap(),
        format!("{original}\n## Saved Memories\n- Remember the new decision\n")
    );
    assert_eq!(
        fs::metadata(&path).unwrap().permissions().mode() & 0o7777,
        0o640
    );
}

#[tokio::test]
async fn duplicate_memory_does_not_replace_the_context() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join(".copilot-shell/CONTEXT.md");
    let params = serde_json::json!({"fact": "Keep the chosen release branch"});
    SaveMemoryTool
        .invoke(params.clone(), &context(directory.path()))
        .await
        .unwrap();
    let before = fs::read(&path).unwrap();
    let inode = fs::metadata(&path).unwrap().ino();

    let result = SaveMemoryTool
        .invoke(params, &context(directory.path()))
        .await
        .unwrap();

    assert!(!result.is_error);
    assert!(result.output.contains("already exists"));
    assert_eq!(fs::read(&path).unwrap(), before);
    assert_eq!(fs::metadata(&path).unwrap().ino(), inode);
}

#[tokio::test]
async fn preserves_final_symlink_and_updates_its_target() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join(".copilot-shell/CONTEXT.md");
    let target = directory.path().join("shared/context.md");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::create_dir_all(target.parent().unwrap()).unwrap();
    fs::write(&target, "# Shared instructions\nKeep these.\n").unwrap();
    let link = Path::new("../shared/context.md");
    symlink(link, &path).unwrap();

    let result = SaveMemoryTool
        .invoke(
            serde_json::json!({"fact": "Follow the shared decision"}),
            &context(directory.path()),
        )
        .await
        .unwrap();

    assert!(!result.is_error, "{}", result.output);
    assert_eq!(fs::read_link(&path).unwrap(), link);
    assert_eq!(
        fs::read_to_string(&target).unwrap(),
        "# Shared instructions\nKeep these.\n\n## Saved Memories\n- Follow the shared decision\n"
    );
    assert_eq!(fs::read(&path).unwrap(), fs::read(&target).unwrap());
}

#[tokio::test]
async fn creates_dangling_final_symlink_target_without_replacing_the_link() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join(".copilot-shell/CONTEXT.md");
    let target = directory.path().join("shared/new-context.md");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::create_dir_all(target.parent().unwrap()).unwrap();
    let link = Path::new("../shared/new-context.md");
    symlink(link, &path).unwrap();
    assert!(!target.exists());

    let result = SaveMemoryTool
        .invoke(
            serde_json::json!({"fact": "First shared fact"}),
            &context(directory.path()),
        )
        .await
        .unwrap();

    assert!(!result.is_error, "{}", result.output);
    assert_eq!(fs::read_link(&path).unwrap(), link);
    assert_eq!(
        fs::read_to_string(&target).unwrap(),
        "## Saved Memories\n- First shared fact\n"
    );
}

#[tokio::test]
async fn refuses_hard_linked_context_without_changing_any_alias() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join(".copilot-shell/CONTEXT.md");
    let alias = directory.path().join("shared-context.md");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let original = b"# Shared instructions\nPreserve both hard links.\n";
    fs::write(&path, original).unwrap();
    fs::hard_link(&path, &alias).unwrap();
    let metadata = fs::metadata(&path).unwrap();

    let result = SaveMemoryTool
        .invoke(
            serde_json::json!({"fact": "New fact"}),
            &context(directory.path()),
        )
        .await;
    let error = match result {
        Err(error) => error,
        Ok(result) if result.is_error => result.output,
        Ok(result) => panic!(
            "hard-linked context update unexpectedly succeeded: {}",
            result.output
        ),
    };

    assert!(error.contains("multiple hard links"), "{error}");
    for each in [&path, &alias] {
        assert_eq!(fs::read(each).unwrap(), original);
        let after = fs::metadata(each).unwrap();
        assert_eq!(after.ino(), metadata.ino());
        assert_eq!(after.nlink(), 2);
    }
}

#[tokio::test]
async fn invalid_utf8_context_is_preserved() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join(".copilot-shell/CONTEXT.md");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let original = b"existing bytes\xff\xfe\n";
    fs::write(&path, original).unwrap();

    let result = SaveMemoryTool
        .invoke(
            serde_json::json!({"fact": "New fact"}),
            &context(directory.path()),
        )
        .await;

    assert!(result.map_or(true, |result| result.is_error));
    assert_eq!(fs::read(&path).unwrap(), original);
}

#[test]
fn independent_context_targets_do_not_share_a_memory_lock() {
    use std::sync::mpsc;
    use std::thread;
    use std::time::Duration;

    let directory = tempfile::tempdir().unwrap();
    let shared = directory.path().join("shared");
    let project_a = directory.path().join("project-a");
    let project_b = directory.path().join("project-b");
    fs::create_dir_all(&shared).unwrap();
    for each in [&project_a, &project_b] {
        fs::create_dir_all(each.join(".copilot-shell")).unwrap();
    }
    let first = shared.join("A.md");
    let second = shared.join("B.md");
    fs::write(&first, "# First context\n").unwrap();
    fs::write(&second, "# Second context\n").unwrap();
    symlink(&first, project_a.join(".copilot-shell/CONTEXT.md")).unwrap();
    symlink(&second, project_b.join(".copilot-shell/CONTEXT.md")).unwrap();
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let saved = runtime
        .block_on(SaveMemoryTool.invoke(
            serde_json::json!({"fact": "First project's decision"}),
            &context(&project_a),
        ))
        .unwrap();
    assert!(!saved.is_error, "{}", saved.output);
    let first_saved = fs::read(&first).unwrap();
    // Discover the actual coordinator rather than reproducing its naming scheme.
    let locks: Vec<_> = fs::read_dir(&shared)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| {
            let name = path.file_name().unwrap().to_string_lossy();
            name == ".cosh-memory.lock" || name.starts_with(".cosh-memory-")
        })
        .collect();
    assert_eq!(locks.len(), 1, "{locks:?}");
    let held = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(&locks[0])
        .unwrap();
    fs2::FileExt::lock_exclusive(&held).unwrap();
    let (completed_tx, completed_rx) = mpsc::channel();
    let worker = thread::spawn(move || {
        let result = runtime
            .block_on(SaveMemoryTool.invoke(
                serde_json::json!({"fact": "Second project's decision"}),
                &context(&project_b),
            ))
            .map(|result| (result.is_error, result.output));
        completed_tx.send(result).unwrap();
    });

    let completed = completed_rx.recv_timeout(Duration::from_secs(10));
    // Release the first target even on timeout before joining the Tokio worker.
    // Otherwise a failed independence assertion would strand its blocking task.
    drop(held);
    worker.join().expect("second memory worker exited");

    let (is_error, output) = completed
        .expect("saving an independent context waited for the first context's lock")
        .expect("save the second project's memory");
    assert!(!is_error, "{output}");
    assert_eq!(fs::read(&first).unwrap(), first_saved);
    assert_eq!(
        fs::read_to_string(&second).unwrap(),
        "# Second context\n\n## Saved Memories\n- Second project's decision\n"
    );
}
