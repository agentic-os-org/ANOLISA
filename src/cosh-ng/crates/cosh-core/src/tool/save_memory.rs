//! Persistent project or user memory stored in context files.

use std::fs::{File, OpenOptions};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::Path;

use async_trait::async_trait;
use fs2::FileExt;
use rustix::fs::{openat, Mode, OFlags};
use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::context::{context_path, ContextScope};

use super::atomic_file::{self, FileSnapshot};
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
    let target = memory_target(path)?;
    let _lock = lock_memory_target(&target)?;
    // Reopen after acquiring the stable lock: a previous save may have replaced
    // the inode that existed while this caller was resolving its target.
    let file = openat(
        &target.parent,
        &target.name,
        OFlags::RDWR | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::NONBLOCK,
        Mode::empty(),
    )
    .map(File::from)
    .map_err(|error| format!("Failed to open {}: {error}", path.display()))?;
    let metadata = file
        .metadata()
        .map_err(|error| format!("Failed to inspect {}: {error}", path.display()))?;
    if !metadata.is_file() {
        return Err(format!(
            "Memory context is not a regular file: {}",
            path.display()
        ));
    }
    let snapshot = FileSnapshot::read(&target)
        .map_err(|error| format!("Failed to read {}: {error}", path.display()))?;
    let existing = std::str::from_utf8(snapshot.bytes())
        .map_err(|error| format!("Failed to read {}: {error}", path.display()))?;
    if existing.lines().any(|line| line.trim() == entry) {
        return Ok(SaveOutcome::AlreadyExists);
    }
    if metadata.nlink() > 1 {
        return Err(format!(
            "Cannot atomically update {}: context has multiple hard links; no changes were written",
            path.display()
        ));
    }
    let updated = add_memory(existing, entry);
    atomic_file::replace_blocking(&target, updated.as_bytes(), Some(&snapshot))
        .map_err(|error| format!("Failed to save memory: {error}"))?;
    Ok(SaveOutcome::Saved)
}

fn memory_target(path: &Path) -> Result<WorkspaceWriteTarget, String> {
    // Keep the existing creation and final-symlink behavior, including a dangling
    // link whose target can be created. The replacement updates its referent.
    OpenOptions::new()
        .create(true)
        .read(true)
        .write(true)
        .truncate(false)
        .open(path)
        .map_err(|error| format!("Failed to open {}: {error}", path.display()))?;
    let resolved = std::fs::canonicalize(path)
        .map_err(|error| format!("Failed to resolve {}: {error}", path.display()))?;
    let parent = resolved
        .parent()
        .ok_or_else(|| format!("Memory context has no parent: {}", path.display()))?;
    let name = resolved
        .file_name()
        .ok_or_else(|| format!("Memory context has no filename: {}", path.display()))?
        .to_owned();
    let parent = File::open(parent).map_err(|error| {
        format!(
            "Failed to open memory directory for {}: {error}",
            path.display()
        )
    })?;
    Ok(WorkspaceWriteTarget {
        parent,
        name,
        display_path: resolved,
    })
}

fn lock_memory_target(target: &WorkspaceWriteTarget) -> Result<File, String> {
    // Aliases to one target share a lock; unrelated files in a shared directory
    // must not inherit each other's private locks. Hashing keeps long names valid.
    let name = format!(
        ".cosh-memory-{:x}.lock",
        Sha256::digest(target.name.as_bytes())
    );
    let flags = OFlags::RDWR | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::NONBLOCK;
    // Darwin can return ENOENT for concurrent openat(CREATE) of an absent name.
    // Exclusive creation distinguishes the winner from opening its existing lock.
    let lock = match openat(
        &target.parent,
        name.as_str(),
        flags | OFlags::CREATE | OFlags::EXCL,
        Mode::from_raw_mode(0o600),
    ) {
        Ok(lock) => Ok(lock),
        Err(rustix::io::Errno::EXIST) => {
            openat(&target.parent, name.as_str(), flags, Mode::empty())
        }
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
    fact.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .trim_start_matches(['-', '*'])
        .trim()
        .to_string()
}

#[cfg(test)]
mod tests;
