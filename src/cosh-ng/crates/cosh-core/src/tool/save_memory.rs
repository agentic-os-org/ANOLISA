//! Persistent project or user memory stored in context files.

use std::fs::{File, OpenOptions, Permissions};
use std::io::{ErrorKind, Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;

use async_trait::async_trait;
use fs2::FileExt;
use serde_json::Value;

use crate::context::{context_path, ContextScope};

use super::{Tool, ToolContext, ToolKind, ToolResult};

const MEMORY_HEADER: &str = "## Saved Memories";

pub(super) struct SaveMemoryTool;

#[async_trait]
impl Tool for SaveMemoryTool {
    fn name(&self) -> &str {
        "save_memory"
    }

    fn description(&self) -> &str {
        "Save a concise fact to persistent project or global context for future sessions."
    }

    fn parameters_schema(&self) -> Value {
        serde_json::json!({
            "type": "object",
            "properties": {
                "fact": {
                    "type": "string",
                    "description": "A concise, self-contained fact to remember"
                },
                "scope": {
                    "type": "string",
                    "enum": ["project", "global"],
                    "description": "Storage scope (default: project)"
                }
            },
            "required": ["fact"]
        })
    }

    fn kind(&self) -> ToolKind {
        ToolKind::FileEdit
    }

    async fn invoke(&self, params: Value, ctx: &ToolContext) -> Result<ToolResult, String> {
        let fact = params
            .get("fact")
            .and_then(Value::as_str)
            .ok_or("missing 'fact' parameter")?;
        let fact = normalize_fact(fact);
        if fact.is_empty() {
            return Ok(ToolResult::error("'fact' must not be empty"));
        }

        let scope = params
            .get("scope")
            .and_then(Value::as_str)
            .unwrap_or("project");
        let scope = ContextScope::parse(scope)
            .ok_or_else(|| "'scope' must be 'project' or 'global'".to_string())?;
        let path = context_path(scope, &ctx.project_root)
            .ok_or_else(|| "cannot resolve home directory for global memory".to_string())?;
        if let Some(parent) = path.parent() {
            tokio::fs::create_dir_all(parent)
                .await
                .map_err(|error| format!("Failed to create {}: {error}", parent.display()))?;
        }
        let update_path = path.clone();
        let entry = format!("- {fact}");
        let outcome = tokio::task::spawn_blocking(move || update_memory_file(&update_path, &entry))
            .await
            .map_err(|error| format!("Memory update task failed: {error}"))??;

        let message = match outcome {
            SaveOutcome::Saved => format!("Saved memory to {}", path.display()),
            SaveOutcome::AlreadyExists => {
                format!("Memory already exists in {}", path.display())
            }
        };
        Ok(ToolResult::success(message))
    }
}

enum SaveOutcome {
    Saved,
    AlreadyExists,
}

fn update_memory_file(path: &Path, entry: &str) -> Result<SaveOutcome, String> {
    let parent = path.parent().ok_or("Missing context directory")?;
    // A lock on CONTEXT.md would stay with the old inode after replacement.
    // Lock its directory before opening the current generation, through sync.
    let directory = File::open(parent)
        .map_err(|error| format!("Failed to open {}: {error}", parent.display()))?;
    directory
        .lock_exclusive()
        .map_err(|error| format!("Failed to lock {}: {error}", parent.display()))?;

    let (existing, permissions) = read_for_update(path)?;
    if existing.lines().any(|line| line.trim() == entry) {
        return Ok(SaveOutcome::AlreadyExists);
    }

    let updated = add_memory(&existing, entry);
    let mut staged = tempfile::NamedTempFile::new_in(parent)
        .map_err(|error| format!("Failed to stage {}: {error}", path.display()))?;
    staged
        .write_all(updated.as_bytes())
        .map_err(|error| format!("Failed to write {}: {error}", path.display()))?;
    if let Some(mode) = permissions {
        staged.as_file().set_permissions(mode).map_err(|error| {
            format!(
                "Failed to preserve permissions on {}: {error}",
                path.display()
            )
        })?;
    }
    staged
        .as_file()
        .sync_all()
        .map_err(|error| format!("Failed to sync staged {}: {error}", path.display()))?;
    staged
        .persist(path)
        .map_err(|error| format!("Failed to replace {}: {error}", path.display()))?;
    directory.sync_all().map_err(|error| {
        format!(
            "Saved memory to {}, but directory sync failed and durability is uncertain: {error}",
            path.display()
        )
    })?;
    Ok(SaveOutcome::Saved)
}

fn read_for_update(path: &Path) -> Result<(String, Option<Permissions>), String> {
    // Require the same write access as an in-place update. A missing file
    // stays absent until the staged copy is complete.
    let mut file = match OpenOptions::new()
        .read(true)
        .write(true)
        .custom_flags(nix::libc::O_NOFOLLOW | nix::libc::O_NONBLOCK)
        .open(path)
    {
        Ok(file) => file,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok((String::new(), None)),
        Err(error) => return Err(format!("Failed to open {}: {error}", path.display())),
    };
    let metadata = file
        .metadata()
        .map_err(|error| format!("Failed to inspect {}: {error}", path.display()))?;
    if !metadata.is_file() {
        return Err(format!("{} is not a regular file", path.display()));
    }
    if metadata.nlink() != 1 {
        return Err(format!(
            "Cannot replace {} with multiple hard links",
            path.display()
        ));
    }
    let mut existing = String::new();
    file.read_to_string(&mut existing)
        .map_err(|error| format!("Failed to read {}: {error}", path.display()))?;
    Ok((existing, Some(metadata.permissions())))
}

fn add_memory(existing: &str, entry: &str) -> String {
    let Some(header_index) = memory_header_index(existing) else {
        let separator = if existing.is_empty() || existing.ends_with("\n\n") {
            ""
        } else if existing.ends_with('\n') {
            "\n"
        } else {
            "\n\n"
        };
        return format!("{existing}{separator}{MEMORY_HEADER}\n{entry}\n");
    };

    let section_start = header_index + MEMORY_HEADER.len();
    let section_end = existing[section_start..]
        .find("\n## ")
        .map(|offset| section_start + offset)
        .unwrap_or(existing.len());
    let before = existing[..section_end].trim_end();
    let after = &existing[section_end..];
    if after.is_empty() {
        format!("{before}\n{entry}\n")
    } else {
        format!("{before}\n{entry}\n{after}")
    }
}

fn memory_header_index(existing: &str) -> Option<usize> {
    let mut offset = 0;
    for line in existing.split_inclusive('\n') {
        let content = line.trim_end_matches(['\r', '\n']);
        if content.trim() == MEMORY_HEADER {
            return content.find(MEMORY_HEADER).map(|index| offset + index);
        }
        offset += line.len();
    }
    None
}

fn normalize_fact(fact: &str) -> String {
    fact.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .trim_start_matches(['-', '*'])
        .trim()
        .to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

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
        let content =
            std::fs::read_to_string(dir.path().join(".copilot-shell/CONTEXT.md")).unwrap();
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
                    .unwrap()
            }));
        }
        for task in tasks {
            assert!(!task.await.unwrap().is_error);
        }

        let content =
            std::fs::read_to_string(dir.path().join(".copilot-shell/CONTEXT.md")).unwrap();
        for index in 0..8 {
            assert!(content.contains(&format!("- concurrent fact {index}")));
        }
    }

    #[test]
    fn replacement_keeps_mode_and_open_readers_see_the_original() {
        use std::os::unix::fs::PermissionsExt;

        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("CONTEXT.md");
        std::fs::write(&path, "project rules\n").unwrap();
        std::fs::set_permissions(&path, Permissions::from_mode(0o640)).unwrap();
        let mut reader = File::open(&path).unwrap();
        update_memory_file(&path, "- fact").unwrap();

        let mut prior = String::new();
        reader.read_to_string(&mut prior).unwrap();
        assert_eq!(prior, "project rules\n");
        assert_eq!(path.metadata().unwrap().mode() & 0o777, 0o640);
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            "project rules\n\n## Saved Memories\n- fact\n"
        );
    }

    #[test]
    fn refuses_to_split_hard_linked_context() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("CONTEXT.md");
        let alias = dir.path().join("shared");
        std::fs::write(&path, "project rules").unwrap();
        std::fs::hard_link(&path, &alias).unwrap();

        let error = update_memory_file(&path, "- fact").err().unwrap();
        assert!(error.contains("hard links"), "{error}");
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "project rules");
        assert_eq!(
            path.metadata().unwrap().ino(),
            alias.metadata().unwrap().ino()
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
}
