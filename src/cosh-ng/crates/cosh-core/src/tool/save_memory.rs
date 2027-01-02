//! Persistent project or user memory stored in context files.

use std::fs::File;
use std::os::unix::fs::MetadataExt;
use std::path::Path;

use async_trait::async_trait;
use fs2::FileExt;
use rustix::fs::{openat, Mode, OFlags};
use serde_json::Value;

use crate::context::{
    context_path, context_root, open_confined_context_dir, open_confined_context_write,
    ContextScope, CONTEXT_BASENAME, MAX_CONTEXT_FILE_BYTES,
};

use super::atomic_file::{self, FileSnapshot, ReplaceError};
use super::workspace_fs::WorkspaceWriteTarget;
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
        let root = context_root(scope, &ctx.project_root)
            .ok_or_else(|| "cannot resolve home directory for global memory".to_string())?;
        let path = context_path(scope, &ctx.project_root)
            .ok_or_else(|| "cannot resolve home directory for global memory".to_string())?;
        let entry = format!("- {fact}");
        tokio::task::spawn_blocking(move || update_memory_file(&root, &path, &entry))
            .await
            .map_err(|error| format!("Memory update task failed: {error}"))?
    }
}

fn check_context_size(bytes: u64) -> Result<(), String> {
    if bytes > MAX_CONTEXT_FILE_BYTES {
        return Err(format!(
            "Cannot save memory. Sessions skip CONTEXT.md above {MAX_CONTEXT_FILE_BYTES} bytes. \
             Shorten the context or the fact and retry."
        ));
    }
    Ok(())
}

fn update_memory_file(root: &Path, path: &Path, entry: &str) -> Result<ToolResult, String> {
    let target = WorkspaceWriteTarget {
        parent: open_confined_context_dir(root)?,
        name: CONTEXT_BASENAME.into(),
        display_path: path.to_path_buf(),
    };
    // A previous writer may have replaced the inode while we waited for the lock.
    let _lock = lock_memory_target(&target)?;
    let file = open_confined_context_write(&target.parent, path)?;
    let metadata = file
        .metadata()
        .map_err(|error| format!("Failed to inspect {}: {error}", path.display()))?;
    check_context_size(metadata.len())?;
    let snapshot = FileSnapshot::from_file(file)
        .map_err(|error| format!("Failed to read {}: {error}", path.display()))?;
    // An editor outside the memory lock can grow the file during the read.
    check_context_size(snapshot.bytes().len() as u64)?;
    let existing = std::str::from_utf8(snapshot.bytes())
        .map_err(|error| format!("Failed to read {}: {error}", path.display()))?;
    if existing.lines().any(|line| line.trim() == entry) {
        return Ok(ToolResult::success(format!(
            "Memory already exists in {}",
            path.display()
        )));
    }
    if metadata.nlink() > 1 {
        return Err(format!(
            "Cannot atomically update {}: context has multiple hard links; no changes were written",
            path.display()
        ));
    }
    let updated = add_memory(existing, entry);
    // A successful save must still be loadable by the next session, including
    // the Markdown header, separators and UTF-8 bytes of the new entry.
    check_context_size(updated.len() as u64)?;
    let result = atomic_file::replace_blocking(&target, updated.as_bytes(), Some(&snapshot));
    save_result(path, result)
}

fn save_result(path: &Path, result: Result<(), ReplaceError>) -> Result<ToolResult, String> {
    let message = match result {
        Ok(()) => format!("Saved memory to {}", path.display()),
        Err(ReplaceError::Committed { path, source }) => format!(
            "Saved memory to {}. Warning: syncing the parent directory failed: {source}",
            path.display()
        ),
        Err(error) => return Err(format!("Failed to save memory: {error}")),
    };
    Ok(ToolResult::success(message))
}

fn lock_memory_target(target: &WorkspaceWriteTarget) -> Result<File, String> {
    let name = ".cosh-memory.lock";
    let flags = OFlags::RDWR | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::NONBLOCK;
    // Darwin can return ENOENT for concurrent openat(CREATE) of an absent name.
    // Exclusive creation distinguishes the winner from opening its existing lock.
    let lock = match openat(
        &target.parent,
        name,
        flags | OFlags::CREATE | OFlags::EXCL,
        Mode::from_raw_mode(0o600),
    ) {
        Ok(lock) => Ok(lock),
        Err(rustix::io::Errno::EXIST) => openat(&target.parent, name, flags, Mode::empty()),
        Err(error) => Err(error),
    }
    .map(File::from)
    .map_err(|error| {
        format!(
            "Failed to open memory lock for {}: {error}",
            target.display_path.display()
        )
    })?;
    if !lock
        .metadata()
        .map_err(|error| format!("Failed to inspect memory lock: {error}"))?
        .is_file()
    {
        return Err("Memory lock is not a regular file".to_owned());
    }
    // Never unlink this sidecar: waiters must keep coordinating on one inode
    // while successful saves replace the context file itself.
    lock.lock_exclusive()
        .map_err(|error| format!("Failed to lock memory directory: {error}"))?;
    Ok(lock)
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
    // Only a mark that stands alone is a list marker. In `-1`, `--force` and
    // `*.log` it belongs to the fact.
    fact.split_whitespace()
        .skip_while(|word| matches!(*word, "-" | "*"))
        .collect::<Vec<_>>()
        .join(" ")
}

#[cfg(test)]
mod tests;
