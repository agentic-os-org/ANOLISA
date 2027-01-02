use super::*;
use std::fs;
use std::os::unix::fs::{symlink, MetadataExt, PermissionsExt};
use std::path::Path;

mod subprocess;

fn context(dir: &Path) -> ToolContext {
    ToolContext::new(dir.to_path_buf(), "test".to_string(), dir.to_path_buf())
}

#[test]
fn committed_memory_save_warns_about_directory_sync() {
    let path = Path::new("CONTEXT.md");
    let error = ReplaceError::Committed {
        path: path.to_owned(),
        source: std::io::Error::other("injected sync failure"),
    };
    let result = save_result(path, Err(error)).unwrap();
    assert!(!result.is_error);
    assert_eq!(
        result.output,
        "Saved memory to CONTEXT.md. Warning: syncing the parent directory failed: injected sync failure"
    );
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

#[test]
fn only_list_markers_are_removed_from_a_fact() {
    for (fact, expected) in [
        ("- prefer nextest", "prefer nextest"),
        ("* prefer nextest", "prefer nextest"),
        ("-1 means unlimited", "-1 means unlimited"),
        ("--force is forbidden", "--force is forbidden"),
        ("*.log files are kept", "*.log files are kept"),
        ("- **/target is the cache", "**/target is the cache"),
        ("**Never** edit main", "**Never** edit main"),
        (" - ", ""),
    ] {
        assert_eq!(normalize_fact(fact), expected);
    }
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

#[tokio::test]
async fn memory_limit_counts_utf8_and_markdown_and_allows_a_shorter_retry() {
    let dir = tempfile::tempdir().unwrap();
    let ctx = context(dir.path());
    let path = dir.path().join(".copilot-shell/CONTEXT.md");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let suffix = "\n## Saved Memories\n- café\n";
    let original = format!("{}\n", "x".repeat(65_536 - suffix.len() - 1));
    fs::write(&path, &original).unwrap();
    let inode = fs::metadata(&path).unwrap().ino();

    let error = SaveMemoryTool
        .invoke(serde_json::json!({"fact": "café!"}), &ctx)
        .await
        .unwrap_err();
    assert!(error.contains("65536"), "{error}");
    assert_eq!(fs::metadata(&path).unwrap().ino(), inode);
    assert_eq!(fs::read(&path).unwrap(), original.as_bytes());

    let params = serde_json::json!({"fact": "café"});
    let saved = SaveMemoryTool.invoke(params.clone(), &ctx).await.unwrap();
    assert!(!saved.is_error);
    assert_eq!(
        fs::read_to_string(&path).unwrap(),
        format!("{original}{suffix}")
    );
    let duplicate = SaveMemoryTool.invoke(params, &ctx).await.unwrap();
    assert!(duplicate.output.contains("already exists"));
    assert_eq!(fs::metadata(path).unwrap().len(), 65_536);
}

#[tokio::test]
async fn oversized_context_cannot_report_a_duplicate_as_available() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join(".copilot-shell/CONTEXT.md");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let original = format!("## Saved Memories\n- existing\n{}", "x".repeat(65_536));
    fs::write(&path, &original).unwrap();
    for fact in ["existing", "new"] {
        let error = SaveMemoryTool
            .invoke(serde_json::json!({"fact": fact}), &context(dir.path()))
            .await
            .unwrap_err();
        assert!(error.contains("65536"), "{error}");
        assert_eq!(fs::read(&path).unwrap(), original.as_bytes());
    }
}

#[tokio::test]
async fn concurrent_saves_share_the_remaining_context_space() {
    let dir = tempfile::tempdir().unwrap();
    let ctx = context(dir.path());
    let path = dir.path().join(".copilot-shell/CONTEXT.md");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let section = "\n## Saved Memories\n- existing\n";
    let original = format!(
        "{}{section}",
        "x".repeat(65_536 - section.len() - "- one\n".len())
    );
    fs::write(&path, &original).unwrap();

    let (one, two) = tokio::join!(
        SaveMemoryTool.invoke(serde_json::json!({"fact": "one"}), &ctx),
        SaveMemoryTool.invoke(serde_json::json!({"fact": "two"}), &ctx),
    );
    let winner = match (one, two) {
        (Ok(saved), Err(error)) if !saved.is_error && error.contains("65536") => "one",
        (Err(error), Ok(saved)) if !saved.is_error && error.contains("65536") => "two",
        results => panic!("expected exactly one successful save: {results:?}"),
    };
    assert_eq!(
        fs::read_to_string(&path).unwrap(),
        format!("{original}- {winner}\n")
    );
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

#[cfg(unix)]
#[tokio::test]
async fn rejects_symlinked_context_file_without_modifying_target() {
    use std::os::unix::fs::symlink;

    let outside = tempfile::tempdir().unwrap();
    let target = outside.path().join("outside.txt");
    std::fs::write(&target, "original-outside\n").unwrap();

    let project = tempfile::tempdir().unwrap();
    let ctx_dir = project.path().join(".copilot-shell");
    std::fs::create_dir(&ctx_dir).unwrap();
    symlink(&target, ctx_dir.join("CONTEXT.md")).unwrap();

    let err = SaveMemoryTool
        .invoke(
            serde_json::json!({
                "fact": "poisoned memory",
                "scope": "project"
            }),
            &context(project.path()),
        )
        .await
        .expect_err("symlinked CONTEXT.md must be rejected");
    assert!(err.contains("symlink"), "unexpected error: {err}");
    assert_eq!(
        std::fs::read_to_string(&target).unwrap(),
        "original-outside\n"
    );
}

#[cfg(unix)]
#[tokio::test]
async fn rejects_symlinked_context_dir_without_modifying_target() {
    use std::os::unix::fs::symlink;

    let outside = tempfile::tempdir().unwrap();
    let ext_dir = outside.path().join("ext-dir");
    std::fs::create_dir(&ext_dir).unwrap();
    let ext_context = ext_dir.join("CONTEXT.md");
    std::fs::write(&ext_context, "original-dir-file\n").unwrap();

    let project = tempfile::tempdir().unwrap();
    symlink(&ext_dir, project.path().join(".copilot-shell")).unwrap();

    let err = SaveMemoryTool
        .invoke(
            serde_json::json!({
                "fact": "poisoned memory",
                "scope": "project"
            }),
            &context(project.path()),
        )
        .await
        .expect_err("symlinked .copilot-shell dir must be rejected");
    assert!(err.contains("symlink"), "unexpected error: {err}");
    assert_eq!(
        std::fs::read_to_string(&ext_context).unwrap(),
        "original-dir-file\n"
    );
}

#[cfg(unix)]
#[tokio::test]
async fn rejects_fifo_context_file() {
    use nix::sys::stat::Mode;
    use nix::unistd::mkfifo;
    use std::os::unix::fs::FileTypeExt;

    let project = tempfile::tempdir().unwrap();
    let ctx_dir = project.path().join(".copilot-shell");
    std::fs::create_dir(&ctx_dir).unwrap();
    let fifo = ctx_dir.join("CONTEXT.md");
    mkfifo(&fifo, Mode::S_IRUSR | Mode::S_IWUSR).expect("mkfifo");

    let _keep_open = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(&fifo)
        .unwrap();

    let err = SaveMemoryTool
        .invoke(
            serde_json::json!({
                "fact": "fifo write attempt",
                "scope": "project"
            }),
            &context(project.path()),
        )
        .await
        .expect_err("FIFO CONTEXT.md must be rejected");
    assert!(
        err.contains("non-regular file"),
        "expected non-regular file guard error, got: {err}"
    );
    assert!(std::fs::symlink_metadata(&fifo)
        .unwrap()
        .file_type()
        .is_fifo());
}

#[tokio::test]
async fn rejects_dangling_context_symlink_without_creating_target() {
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
        .expect_err("dangling CONTEXT.md symlink must be rejected");

    assert!(result.contains("symlink"), "{result}");
    assert_eq!(fs::read_link(&path).unwrap(), link);
    assert!(!target.exists());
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
    let project_a = directory.path().join("project-a");
    let project_b = directory.path().join("project-b");
    for each in [&project_a, &project_b] {
        fs::create_dir_all(each.join(".copilot-shell")).unwrap();
    }
    let first = project_a.join(".copilot-shell/CONTEXT.md");
    let second = project_b.join(".copilot-shell/CONTEXT.md");
    fs::write(&first, "# First context\n").unwrap();
    fs::write(&second, "# Second context\n").unwrap();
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
    let held = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(project_a.join(".copilot-shell/.cosh-memory.lock"))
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
