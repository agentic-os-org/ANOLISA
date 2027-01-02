//! Task model — structured cross-session task persistence.
//!
//! Tasks are stored as `tasks/<ulid>.md` with YAML frontmatter under the
//! mount root. Each task has a title, status, progress, next steps, and
//! context (files modified, decisions made, blockers). This enables an
//! Agent to save its working context in one session and resume in another.
//!
//! Tools:
//! - `memory_task_save` — create or update a task
//! - `memory_task_resume` — load a task with full context for resuming
//! - `memory_task_list` — list tasks filtered by status
//! - `memory_task_close` — mark a task as done/cancelled

use chrono::Utc;
use serde::{Deserialize, Serialize};
use std::os::fd::AsFd;

use super::memory_timestamp::{compare_created_at_descending, parse_created_at};
use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::service::MemoryService;

const TASKS_DIR: &str = "tasks";

/// Task status.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum TaskStatus {
    /// Task is actively being worked on.
    InProgress,
    /// Task is blocked on something.
    Blocked,
    /// Task is completed.
    Done,
    /// Task was cancelled.
    Cancelled,
}

impl std::fmt::Display for TaskStatus {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            TaskStatus::InProgress => write!(f, "in-progress"),
            TaskStatus::Blocked => write!(f, "blocked"),
            TaskStatus::Done => write!(f, "done"),
            TaskStatus::Cancelled => write!(f, "cancelled"),
        }
    }
}

/// A persisted task with cross-session context.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Task {
    /// ULID-based unique identifier.
    pub id: String,
    /// Short human-readable title.
    pub title: String,
    /// Current status.
    pub status: TaskStatus,
    /// Progress percentage 0-100.
    #[serde(default)]
    pub progress: u8,
    /// What to do next (ordered list).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub next_steps: Vec<String>,
    /// Blockers (why the task is stuck).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub blockers: Vec<String>,
    /// Files modified during this task.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub files_modified: Vec<String>,
    /// Key decisions made during this task.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub decisions: Vec<String>,
    /// Sessions that contributed to this task.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub session_history: Vec<String>,
    /// Creation timestamp (RFC3339).
    pub created_at: String,
    /// Last update timestamp (RFC3339).
    pub updated_at: String,
    /// Detailed context / notes (markdown body).
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub context: String,
}

/// Clamp a caller-supplied progress percentage into the documented 0..=100 range.
///
/// The MCP layer receives the value as a `u32` (JSON numbers are unsigned
/// there) while the task file stores a `u8`. Narrowing with a bare `as u8`
/// wraps instead of saturating — `256` would become `0` and `300` would
/// become `44` — so clamp before narrowing.
pub(crate) fn clamp_progress(progress: u32) -> u8 {
    progress.min(100) as u8
}

/// Summary of a task for list display (no context body).
#[derive(Debug, Serialize)]
pub struct TaskSummary {
    pub id: String,
    pub title: String,
    pub status: String,
    pub progress: u8,
    pub next_steps_count: usize,
    pub files_count: usize,
    pub updated_at: String,
}

impl Task {
    fn into_summary(self) -> TaskSummary {
        TaskSummary {
            id: self.id,
            title: self.title,
            status: self.status.to_string(),
            progress: self.progress,
            next_steps_count: self.next_steps.len(),
            files_count: self.files_modified.len(),
            updated_at: self.updated_at,
        }
    }

    fn list_mut(&mut self, key: &str) -> Option<&mut Vec<String>> {
        match key {
            "next_steps" => Some(&mut self.next_steps),
            "blockers" => Some(&mut self.blockers),
            "files_modified" => Some(&mut self.files_modified),
            "decisions" => Some(&mut self.decisions),
            "session_history" => Some(&mut self.session_history),
            _ => None,
        }
    }

    fn to_markdown(&self) -> String {
        let mut out = String::from("---\n");
        out.push_str(&format!("id: {}\n", self.id));
        out.push_str(&format!("title: {}\n", yaml_quote(&self.title)));
        out.push_str(&format!("status: {}\n", self.status));
        out.push_str(&format!("progress: {}\n", self.progress));
        if !self.next_steps.is_empty() {
            out.push_str("next_steps:\n");
            for s in &self.next_steps {
                out.push_str(&format!("  - {}\n", yaml_quote(s)));
            }
        }
        if !self.blockers.is_empty() {
            out.push_str("blockers:\n");
            for s in &self.blockers {
                out.push_str(&format!("  - {}\n", yaml_quote(s)));
            }
        }
        if !self.files_modified.is_empty() {
            out.push_str("files_modified:\n");
            for s in &self.files_modified {
                out.push_str(&format!("  - {}\n", yaml_quote(s)));
            }
        }
        if !self.decisions.is_empty() {
            out.push_str("decisions:\n");
            for s in &self.decisions {
                out.push_str(&format!("  - {}\n", yaml_quote(s)));
            }
        }
        if !self.session_history.is_empty() {
            out.push_str("session_history:\n");
            for s in &self.session_history {
                out.push_str(&format!("  - {}\n", yaml_quote(s)));
            }
        }
        out.push_str(&format!("created_at: {}\n", self.created_at));
        out.push_str(&format!("updated_at: {}\n", self.updated_at));
        out.push_str("---\n\n");
        out.push_str(&self.context);
        if !self.context.ends_with('\n') && !self.context.is_empty() {
            out.push('\n');
        }
        out
    }
}

/// Emit a YAML double-quoted scalar for safe frontmatter values.
fn yaml_quote(s: &str) -> String {
    let escaped: String = s
        .replace('\\', "\\\\")
        .replace('"', "\\\"")
        .replace('\n', " ");
    format!("\"{escaped}\"")
}

/// Strip YAML double-quotes and unescape a frontmatter value.
fn unquote_yaml(s: &str) -> String {
    if s.starts_with('"') && s.ends_with('"') && s.len() >= 2 {
        s[1..s.len() - 1]
            .replace("\\\"", "\"")
            .replace("\\\\", "\\")
    } else {
        s.to_string()
    }
}

/// Validate a task id before it is interpolated into `tasks/{id}.md`.
///
/// Only ASCII letters, digits, `_`, and `-` are allowed. This refuses
/// `..`, path separators (`/`, `\`), NUL, control chars, and any suffix a
/// caller could use to escape the `tasks/` directory (path traversal).
fn validate_task_id(id: &str) -> Result<()> {
    if id.is_empty() {
        return Err(MemoryError::InvalidArgument(
            "task id must not be empty".into(),
        ));
    }
    if id.len() > 128 {
        return Err(MemoryError::InvalidArgument(format!(
            "task id length {} exceeds 128 bytes",
            id.len()
        )));
    }
    if !id
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
    {
        return Err(MemoryError::InvalidArgument(format!(
            "task id '{id}' contains forbidden character; allowed: A-Z a-z 0-9 _ -"
        )));
    }
    Ok(())
}

/// Parse a task from markdown content with YAML frontmatter.
fn parse_task(content: &str) -> Result<Task> {
    let (frontmatter, body) = super::frontmatter::split_task(content)
        .ok_or_else(|| MemoryError::Other("invalid task file: missing frontmatter".into()))?;

    let mut task = parse_task_header(frontmatter);
    task.context = body.to_owned();
    Ok(task)
}

// Listing only needs the header. Share the field parser with resume and save
// without copying the Markdown context for every task in the directory.
fn parse_task_header(frontmatter: &str) -> Task {
    let mut task = Task {
        id: String::new(),
        title: String::new(),
        status: TaskStatus::InProgress,
        progress: 0,
        next_steps: Vec::new(),
        blockers: Vec::new(),
        files_modified: Vec::new(),
        decisions: Vec::new(),
        session_history: Vec::new(),
        created_at: String::new(),
        updated_at: String::new(),
        context: String::new(),
    };

    let mut current_list: Option<&mut Vec<String>> = None;
    for line in frontmatter.lines() {
        if let Some(rest) = line.strip_prefix("  - ") {
            if let Some(list) = current_list.as_mut() {
                list.push(unquote_yaml(rest.trim()));
            }
            continue;
        }
        current_list = None;

        if let Some((key, value)) = line.split_once(": ") {
            // AMA import writes a single JSON array when any list item needed
            // flattening. Each string still carries the task writer's YAML quotes.
            if let Some(list) = task.list_mut(key) {
                if let Ok(items) = serde_json::from_str::<Vec<String>>(value) {
                    for item in items {
                        // Decoding JSON escapes can reintroduce control characters.
                        let flat = super::memory_import::sanitize_scalar(&item);
                        list.push(unquote_yaml(&flat));
                    }
                }
                continue;
            }
            let value = unquote_yaml(value.trim());
            match key {
                "id" => task.id = value,
                "title" => task.title = value,
                "status" => {
                    task.status = match value.as_str() {
                        "in-progress" => TaskStatus::InProgress,
                        "blocked" => TaskStatus::Blocked,
                        "done" => TaskStatus::Done,
                        "cancelled" => TaskStatus::Cancelled,
                        _ => TaskStatus::InProgress,
                    };
                }
                // `progress` is a percentage: clamp to the 0..=100 range the
                // save path enforces, so a hand-edited (or model-written)
                // frontmatter cannot resurrect an out-of-range value. Parse
                // as `u32` first: `u8` would reject `300` outright and fall
                // back to 0 instead of saturating at 100.
                "progress" => task.progress = value.parse::<u32>().map(clamp_progress).unwrap_or(0),
                "created_at" => task.created_at = value,
                "updated_at" => task.updated_at = value,
                _ => {}
            }
            continue;
        }

        // Try "key:" (no space, no value) for list fields.
        if let Some(key) = line.strip_suffix(':') {
            current_list = task.list_mut(key);
        }
    }

    task
}

fn load_task_summaries(
    svc: &MemoryService,
    status_filter: Option<TaskStatus>,
) -> Result<Vec<TaskSummary>> {
    let mut tasks = Vec::new();
    let tasks_path = std::path::Path::new(TASKS_DIR);

    let entries = match std::fs::read_dir(svc.mount.root.join(tasks_path)) {
        Ok(e) => e,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => return Err(e.into()),
    };

    for entry in entries {
        let entry = match entry {
            Ok(e) => e,
            Err(_) => continue,
        };
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("md") {
            continue;
        }
        // Skip symlinked entries (consistent with memory_export): a link at
        // tasks/<id>.md must never leak an outside file into the listing.
        match entry.file_type() {
            Ok(ft) if ft.is_symlink() => continue,
            _ => {}
        }
        let rel = std::path::Path::new(TASKS_DIR).join(entry.file_name());
        // The file name is the id every other task tool addresses; frontmatter
        // is not. Deriving it here keeps the listing to ids that resume, close
        // and save accept, so a planted file cannot advertise an id the
        // documented flow cannot reach. Validate before the read: a name that
        // can never be listed is not worth opening.
        let Some(stem) = path.file_stem().and_then(|stem| stem.to_str()) else {
            tracing::warn!(
                "skipping task file with a non-UTF-8 name: {:?}",
                entry.file_name()
            );
            continue;
        };
        if let Err(err) = validate_task_id(stem) {
            tracing::warn!(
                "skipping task file whose name is not a valid task id: {} ({err})",
                entry.file_name().to_string_lossy()
            );
            continue;
        }
        let content = match crate::safe_fs::read_to_string(svc.mount.root_fd.as_fd(), &rel) {
            Ok(c) => c,
            Err(_) => continue,
        };
        let Some((header, _)) = super::frontmatter::split_task(&content) else {
            continue;
        };
        let mut task = parse_task_header(header);
        let selected = match status_filter {
            Some(status) => task.status == status,
            None => matches!(task.status, TaskStatus::InProgress | TaskStatus::Blocked),
        };
        if selected {
            task.id = stem.to_owned();
            tasks.push((parse_created_at(&task.updated_at), task.into_summary()));
        }
    }

    tasks.sort_by(|(left_time, left), (right_time, right)| {
        compare_created_at_descending(
            (left_time, &left.updated_at, &left.id),
            (right_time, &right.updated_at, &right.id),
        )
    });
    Ok(tasks.into_iter().map(|(_, task)| task).collect())
}

/// Save a task to the tasks/ directory. Task IO is anchored to the mount's
/// `root_fd` like every other content tool (see `safe_fs`'s module doc): a
/// symlink planted at `tasks/<id>.md` must fail with `PathOutsideMount`,
/// never redirect the write outside the mount.
fn parse_task_status(s: &str) -> Result<TaskStatus> {
    match s {
        "in-progress" => Ok(TaskStatus::InProgress),
        "blocked" => Ok(TaskStatus::Blocked),
        "done" => Ok(TaskStatus::Done),
        "cancelled" => Ok(TaskStatus::Cancelled),
        _ => Err(MemoryError::InvalidArgument(format!(
            "unknown status '{s}'; expected in-progress, blocked, done, or cancelled"
        ))),
    }
}

fn save_task(svc: &MemoryService, task: &Task) -> Result<()> {
    let rel = std::path::Path::new(TASKS_DIR).join(format!("{}.md", task.id));
    // Same pattern as tools/write.rs: validate the parent path against
    // symlink swaps before the unsandboxed create_dir_all; the write itself
    // is openat2(RESOLVE_BENEATH|NO_SYMLINKS), so a symlinked tasks/<id>.md
    // fails instead of writing through it.
    crate::safe_fs::assert_no_symlink_traversal(
        svc.mount.root_fd.as_fd(),
        std::path::Path::new(TASKS_DIR),
    )?;
    std::fs::create_dir_all(svc.mount.root.join(TASKS_DIR))?;
    // `save_task` is an upsert: saving an existing id replaces its file. A
    // truncating write would lose the stored task when the replacement fails
    // part-way, so the existing file is staged and renamed; a new task keeps
    // the parent's default ACL/group through `write_create_new`.
    match crate::safe_fs::write_create_new(
        svc.mount.root_fd.as_fd(),
        &rel,
        task.to_markdown().as_bytes(),
    ) {
        Err(MemoryError::AlreadyExists(_)) => crate::safe_fs::write_atomic(
            svc.mount.root_fd.as_fd(),
            std::path::Path::new(svc.mount.meta_dir_name()),
            &rel,
            task.to_markdown().as_bytes(),
        )
        .map(|_| ()),
        created => created.map(|_| ()),
    }?;
    Ok(())
}

/// Read a task by id through the sandbox anchor. A symlinked `tasks/<id>.md`
/// fails closed instead of returning the outside file's content to the
/// model: callers that go through `task_exists` surface `NotFound` (the
/// symlinked entry is skipped there), and a direct `read_task` call
/// surfaces `PathOutsideMount` from the sandbox-anchored read.
fn read_task(svc: &MemoryService, id: &str) -> Result<Task> {
    validate_task_id(id)?;
    let rel = std::path::Path::new(TASKS_DIR).join(format!("{id}.md"));
    let content = crate::safe_fs::read_to_string(svc.mount.root_fd.as_fd(), &rel)?;
    let mut task = parse_task(&content)?;
    // The file name is the id every task tool addresses. A frontmatter id
    // naming a different task must not survive the read: close and save key
    // their write on it, so keeping it would write to a file the listing
    // never advertised and fork the task in two.
    task.id = id.to_string();
    Ok(task)
}

/// Whether a task file exists, without following symlinks: a symlinked
/// `tasks/<id>.md` reports as absent so callers surface NotFound instead of
/// reading or writing through the link.
fn task_exists(svc: &MemoryService, id: &str) -> bool {
    let rel = std::path::Path::new(TASKS_DIR).join(format!("{id}.md"));
    crate::safe_fs::exists(svc.mount.root_fd.as_fd(), &rel)
}

// ── MCP Tool: memory_task_save ──────────────────────────────────

/// Create or update a task. If `id` is provided and a task with that id
/// exists, it is updated; otherwise a new task is created.
#[allow(clippy::too_many_arguments)]
pub fn memory_task_save(
    svc: &MemoryService,
    title: &str,
    status: Option<&str>,
    progress: Option<u8>,
    next_steps: Option<Vec<String>>,
    blockers: Option<Vec<String>>,
    files_modified: Option<Vec<String>>,
    decisions: Option<Vec<String>>,
    context: Option<&str>,
    id: Option<&str>,
) -> Result<String> {
    let now = Utc::now().to_rfc3339();

    // Validate caller-supplied id early so it can never reach the
    // filesystem as part of a path (defense against path traversal).
    if let Some(existing_id) = id {
        validate_task_id(existing_id)?;
    }

    // Try to load existing task for update. If an explicit id was given but
    // no matching task exists, create a new task with that id (the tool
    // description promises "update if exists, otherwise create new").
    let mut task = if let Some(existing_id) = id {
        if task_exists(svc, existing_id) {
            read_task(svc, existing_id)?
        } else {
            Task {
                id: existing_id.to_string(),
                title: title.to_string(),
                status: TaskStatus::InProgress,
                progress: 0,
                next_steps: Vec::new(),
                blockers: Vec::new(),
                files_modified: Vec::new(),
                decisions: Vec::new(),
                session_history: Vec::new(),
                created_at: now.clone(),
                updated_at: now.clone(),
                context: String::new(),
            }
        }
    } else {
        Task {
            id: ulid::Ulid::new().to_string(),
            title: title.to_string(),
            status: TaskStatus::InProgress,
            progress: 0,
            next_steps: Vec::new(),
            blockers: Vec::new(),
            files_modified: Vec::new(),
            decisions: Vec::new(),
            session_history: Vec::new(),
            created_at: now.clone(),
            updated_at: now.clone(),
            context: String::new(),
        }
    };

    // Apply updates.
    if !title.is_empty() {
        task.title = title.to_string();
    }
    if let Some(s) = status {
        task.status = parse_task_status(s)?;
    }
    if let Some(p) = progress {
        task.progress = p.min(100);
    }
    if let Some(ns) = next_steps {
        task.next_steps = ns;
    }
    if let Some(b) = blockers {
        task.blockers = b;
    }
    if let Some(f) = files_modified {
        task.files_modified = f;
    }
    if let Some(d) = decisions {
        task.decisions = d;
    }
    if let Some(c) = context {
        task.context = c.to_string();
    }

    // Add current session to history (if available and not already present).
    if let Some(session) = &svc.session {
        let sid = session.sid().to_string();
        if !task.session_history.contains(&sid) {
            task.session_history.push(sid);
        }
    }

    task.updated_at = now;
    save_task(svc, &task)?;

    svc.audit_log(
        AuditEntry::new("memory_task_save")
            .path(format!("{}/{}", TASKS_DIR, task.id))
            .bytes(task.to_markdown().len() as u64),
    );

    Ok(format!(
        "task saved: {} (status={}, progress={}%)",
        task.id, task.status, task.progress
    ))
}

// ── MCP Tool: memory_task_resume ────────────────────────────────

/// Load a task by id and return its full context for resuming work.
pub fn memory_task_resume(svc: &MemoryService, id: &str) -> Result<String> {
    validate_task_id(id)?;
    if !task_exists(svc, id) {
        return Err(MemoryError::NotFound(format!("task {id}")));
    }
    let content = {
        let rel = std::path::Path::new(TASKS_DIR).join(format!("{id}.md"));
        crate::safe_fs::read_to_string(svc.mount.root_fd.as_fd(), &rel)?
    };
    let task = parse_task(&content)?;

    svc.audit_log(
        AuditEntry::new("memory_task_resume")
            .path(format!("{}/{}", TASKS_DIR, id))
            .bytes(content.len() as u64),
    );

    // Format as a readable resume context.
    let mut out = format!(
        "## Task: {} ({} — {}%)\n\n",
        task.title, task.status, task.progress
    );
    if !task.next_steps.is_empty() {
        out.push_str("### Next Steps\n");
        for (i, step) in task.next_steps.iter().enumerate() {
            out.push_str(&format!("{}. {}\n", i + 1, step));
        }
        out.push('\n');
    }
    if !task.blockers.is_empty() {
        out.push_str("### Blockers\n");
        for b in &task.blockers {
            out.push_str(&format!("- {}\n", b));
        }
        out.push('\n');
    }
    if !task.files_modified.is_empty() {
        out.push_str("### Files Modified\n");
        for f in &task.files_modified {
            out.push_str(&format!("- `{}`\n", f));
        }
        out.push('\n');
    }
    if !task.decisions.is_empty() {
        out.push_str("### Decisions Made\n");
        for d in &task.decisions {
            out.push_str(&format!("- {}\n", d));
        }
        out.push('\n');
    }
    if !task.context.is_empty() {
        out.push_str("### Context\n");
        out.push_str(&task.context);
        out.push('\n');
    }
    Ok(out)
}

// ── MCP Tool: memory_task_list ──────────────────────────────────

/// List tasks, optionally filtered by status.
pub fn memory_task_list(svc: &MemoryService, status_filter: Option<&str>) -> Result<String> {
    let parsed_status = status_filter.map(parse_task_status).transpose()?;
    let filtered = load_task_summaries(svc, parsed_status)?;

    svc.audit_log(
        AuditEntry::new("memory_task_list")
            .path(status_filter.unwrap_or("active").to_string())
            .bytes(filtered.len() as u64),
    );

    if filtered.is_empty() {
        // Return an empty JSON array so callers parsing the documented
        // JSON-array response shape don't break on the empty case.
        return Ok("[]".to_string());
    }

    serde_json::to_string_pretty(&filtered)
        .map_err(|e| MemoryError::Other(format!("serialize task list: {e}")))
}

// ── MCP Tool: memory_task_close ─────────────────────────────────

/// Mark a task as done or cancelled.
pub fn memory_task_close(svc: &MemoryService, id: &str, reason: Option<&str>) -> Result<String> {
    validate_task_id(id)?;
    if !task_exists(svc, id) {
        return Err(MemoryError::NotFound(format!("task {id}")));
    }
    let mut task = read_task(svc, id)?;

    task.status = TaskStatus::Done;
    task.progress = 100;
    task.updated_at = Utc::now().to_rfc3339();

    if let Some(r) = reason {
        if !task.context.is_empty() {
            task.context.push('\n');
        }
        task.context.push_str(&format!("**Closed**: {}\n", r));
    }

    save_task(svc, &task)?;

    svc.audit_log(
        AuditEntry::new("memory_task_close")
            .path(format!("{}/{}", TASKS_DIR, id))
            .bytes(task.to_markdown().len() as u64),
    );

    Ok(format!("task {} closed (done)", id))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::AppConfig;
    use tempfile::tempdir;

    fn setup() -> (tempfile::TempDir, MemoryService) {
        let tmp = tempdir().unwrap();
        let mut config = AppConfig::default();
        config.memory.paths.base_dir = tmp.path().to_string_lossy().to_string();
        config.memory.index.enabled = false;
        config.memory.git.enabled = false;
        config.memory.consolidation.enabled = false;
        // Use the tmp dir as session dir too.
        config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().to_string();
        let svc = MemoryService::new(config).unwrap();
        (tmp, svc)
    }

    #[test]
    fn save_and_resume_task() {
        let (_tmp, svc) = setup();
        let result = memory_task_save(
            &svc,
            "Implement JWT auth",
            None,
            Some(50),
            Some(vec!["Write tests".into(), "Add middleware".into()]),
            None,
            Some(vec!["src/auth/jwt.rs".into()]),
            Some(vec!["Chose jose over jsonwebtoken".into()]),
            Some("JWT auth module for the API"),
            None,
        )
        .unwrap();
        assert!(result.contains("task saved"));

        // Extract task id from result.
        let id = result
            .split(": ")
            .nth(1)
            .unwrap()
            .split(" ")
            .next()
            .unwrap();

        // Resume should return formatted context.
        let resume = memory_task_resume(&svc, id).unwrap();
        assert!(resume.contains("Implement JWT auth"));
        assert!(resume.contains("Write tests"));
        assert!(resume.contains("jose over jsonwebtoken"));
    }

    #[test]
    fn export_crlf_task_keeps_fields_and_context_separate() {
        use crate::tools::memory_export::{ExportFilter, memory_export};

        let (_tmp, svc) = setup();
        let header = "---\r\nid: release\r\nstatus: blocked\r\nprogress: 65\r\n---\r\n";
        let body = "First line\r\n---\r\nSecond line\r\n";
        let content = format!("{header}{body}");
        svc.write("tasks/release.md", &content, false).unwrap();
        svc.write("notes/release.md", &content, false).unwrap();

        let archive: serde_json::Value =
            serde_json::from_str(&memory_export(&svc, &ExportFilter::default()).unwrap()).unwrap();
        let task = &archive["tasks"][0];
        assert_eq!(task["frontmatter"]["id"], "release");
        assert_eq!(task["frontmatter"]["status"], "blocked");
        assert_eq!(task["frontmatter"]["progress"], "65");
        assert_eq!(task["content"], body);
        let note = archive["memories"]
            .as_array()
            .unwrap()
            .iter()
            .find(|entry| entry["path"] == "notes/release.md")
            .unwrap();
        assert_eq!(note["content"], content);
    }

    #[test]
    fn crlf_task_stays_listed_and_resumable() {
        let (_tmp, svc) = setup();
        memory_task_save(
            &svc,
            "Release checklist",
            Some("blocked"),
            Some(65),
            Some(vec!["Check logs".into()]),
            None,
            None,
            None,
            Some("First line\nSecond line"),
            Some("release"),
        )
        .unwrap();
        let path = svc.mount.root.join("tasks/release.md");
        let saved = std::fs::read_to_string(&path).unwrap();
        std::fs::write(&path, saved.replace('\n', "\r\n")).unwrap();

        let listed = memory_task_list(&svc, Some("blocked")).unwrap();
        let tasks: serde_json::Value = serde_json::from_str(&listed).unwrap();
        assert_eq!(tasks[0]["id"], "release");
        assert_eq!(tasks[0]["progress"], 65);
        let resumed = memory_task_resume(&svc, "release").unwrap();
        assert!(resumed.contains("blocked — 65%"));
        assert!(resumed.contains("Check logs"));
        assert!(resumed.contains("First line\r\nSecond line"));
        memory_task_close(&svc, "release", Some("Shipped")).unwrap();
        let done = memory_task_list(&svc, Some("done")).unwrap();
        assert!(done.contains("release"));
        let closed = memory_task_resume(&svc, "release").unwrap();
        assert!(closed.contains("First line\r\nSecond line"));
        assert!(closed.contains("**Closed**: Shipped"));
    }

    #[test]
    fn update_crlf_task_with_utf8_bom_preserves_existing_fields() {
        let (_tmp, svc) = setup();
        svc.write(
            "tasks/release.md",
            "\u{feff}---\r\nid: release\r\nstatus: blocked\r\n---\r\nFirst\r\nSecond\r\n",
            false,
        )
        .unwrap();
        memory_task_save(
            &svc,
            "Release",
            None,
            Some(80),
            None,
            None,
            None,
            None,
            None,
            Some("release"),
        )
        .unwrap();
        let updated = read_task(&svc, "release").unwrap();
        assert_eq!(updated.progress, 80);
        assert_eq!(updated.status, TaskStatus::Blocked);
        assert!(updated.context.contains("First\r\nSecond\r\n"));
    }

    #[test]
    fn task_fences_accept_mixed_endings_but_require_complete_lines() {
        for header in ["---\ntitle: Plan\r\n---\r\n", "---\r\ntitle: Plan\n---\n"] {
            let body = "context\r\n---\nnext section\n";
            let task = parse_task(&format!("{header}{body}")).unwrap();
            assert_eq!(task.title, "Plan");
            assert_eq!(task.context, body);
        }
        assert!(parse_task("---\r\ntitle: Plan\r\n---extra\r\n").is_err());
        assert!(parse_task("---\r\ntitle: Plan\r\n").is_err());
    }

    #[test]
    fn list_tasks_rejects_unknown_status() {
        let (_tmp, svc) = setup();
        memory_task_save(
            &svc,
            "Documented status",
            Some("in-progress"),
            Some(40),
            None,
            None,
            None,
            None,
            None,
            None,
        )
        .unwrap();

        let listed = memory_task_list(&svc, Some("in-progress")).unwrap();
        assert!(listed.contains("Documented status"));

        let active = memory_task_list(&svc, None).unwrap();
        assert!(active.contains("Documented status"));

        for bad in ["in_progress", "inprogress", "IN-PROGRESS", "unknown"] {
            let err = memory_task_list(&svc, Some(bad)).unwrap_err();
            assert!(
                matches!(err, MemoryError::InvalidArgument(_)),
                "expected InvalidArgument for {bad:?}, got {err:?}"
            );
            assert!(
                err.to_string().contains(&format!("unknown status '{bad}'")),
                "{err}"
            );
        }
    }

    #[test]
    fn list_tasks_filters_active() {
        let (_tmp, svc) = setup();
        // Create two tasks.
        memory_task_save(
            &svc, "Task A", None, None, None, None, None, None, None, None,
        )
        .unwrap();
        memory_task_save(
            &svc, "Task B", None, None, None, None, None, None, None, None,
        )
        .unwrap();

        // List active (default).
        let list = memory_task_list(&svc, None).unwrap();
        assert!(list.contains("Task A"));
        assert!(list.contains("Task B"));

        // List done (should be empty JSON array, per documented schema).
        let list_done = memory_task_list(&svc, Some("done")).unwrap();
        assert_eq!(list_done, "[]");
    }

    #[test]
    fn list_tasks_reports_only_matching_headers_but_validates_the_whole_file() {
        let (_tmp, svc) = setup();
        let header = concat!(
            "---\nid: stale\ntitle: \"Release\"\nstatus: blocked\nprogress: 65\n",
            "next_steps:\n  - \"Verify\"\n  - \"Ship\"\nfiles_modified:\n  - \"plan.md\"\n",
            "updated_at: 2026-12-02T02:00:00Z\n---\n",
        );
        let context = "status: done\n---\n  - not a step\n".repeat(1024);
        svc.write("tasks/release.md", &format!("{header}{context}"), false)
            .unwrap();
        svc.write("tasks/done.md", "---\nstatus: done\n---\nFinished", false)
            .unwrap();
        // A readable header alone is not enough to make a task resumable.
        let mut corrupt = format!("{header}{context}").into_bytes();
        corrupt.push(0xff);
        std::fs::write(svc.mount.root.join("tasks/corrupt.md"), corrupt).unwrap();

        for filter in [None, Some("blocked")] {
            let rows = memory_task_list(&svc, filter).unwrap();
            assert_eq!(
                serde_json::from_str::<serde_json::Value>(&rows).unwrap(),
                serde_json::json!([{
                    "id": "release",
                    "title": "Release",
                    "status": "blocked",
                    "progress": 65,
                    "next_steps_count": 2,
                    "files_count": 1,
                    "updated_at": "2026-12-02T02:00:00Z",
                }])
            );
        }
        assert_eq!(memory_task_list(&svc, Some("cancelled")).unwrap(), "[]");
        assert_eq!(read_task(&svc, "release").unwrap().context, context);
    }

    #[test]
    fn list_tasks_orders_updates_by_instant_before_text_and_id() {
        let (_tmp, svc) = setup();
        for (id, updated) in [
            ("old", "2026-12-02T09:00:00+08:00"),
            ("recent", "2026-12-02T02:00:00Z"),
            ("b", "2026-12-02T02:00:00.250Z"),
            ("a", "2026-12-02T02:00:00.250Z"),
            ("unknown", "yesterday"),
        ] {
            svc.write(
                &format!("tasks/{id}.md"),
                &format!("---\nstatus: blocked\nupdated_at: {updated}\n---\n\nPlan\n"),
                false,
            )
            .unwrap();
        }
        for filter in [None, Some("blocked")] {
            let listed = memory_task_list(&svc, filter).unwrap();
            let rows: serde_json::Value = serde_json::from_str(&listed).unwrap();
            let ids: Vec<_> = rows
                .as_array()
                .unwrap()
                .iter()
                .map(|r| r["id"].as_str().unwrap())
                .collect();
            assert_eq!(ids, ["a", "b", "recent", "old", "unknown"]);
            assert_eq!(rows[3]["updated_at"], "2026-12-02T09:00:00+08:00");
        }
    }

    #[test]
    fn close_task() {
        let (_tmp, svc) = setup();
        let result = memory_task_save(
            &svc,
            "Task to close",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
        )
        .unwrap();
        let id = result
            .split(": ")
            .nth(1)
            .unwrap()
            .split(" ")
            .next()
            .unwrap();

        let close_result = memory_task_close(&svc, id, Some("All done")).unwrap();
        assert!(close_result.contains("closed"));

        // Task should now be done.
        let list = memory_task_list(&svc, Some("done")).unwrap();
        assert!(list.contains("Task to close"));
    }

    #[test]
    fn update_existing_task() {
        let (_tmp, svc) = setup();
        let result = memory_task_save(
            &svc,
            "Original title",
            None,
            Some(20),
            None,
            None,
            None,
            None,
            None,
            None,
        )
        .unwrap();
        let id = result
            .split(": ")
            .nth(1)
            .unwrap()
            .split(" ")
            .next()
            .unwrap();

        // Update with same id.
        let updated = memory_task_save(
            &svc,
            "Updated title",
            Some("blocked"),
            Some(40),
            None,
            Some(vec!["Waiting for review".into()]),
            None,
            None,
            None,
            Some(id),
        )
        .unwrap();
        assert!(updated.contains("task saved"));

        let resume = memory_task_resume(&svc, id).unwrap();
        assert!(resume.contains("Updated title"));
        assert!(resume.contains("blocked"));
        assert!(resume.contains("40%"));
        assert!(resume.contains("Waiting for review"));
    }

    #[test]
    fn resume_nonexistent_task() {
        let (_tmp, svc) = setup();
        let result = memory_task_resume(&svc, "nonexistent");
        assert!(result.is_err());
    }

    #[test]
    fn imported_task_lists_survive_a_progress_update() {
        use crate::tools::memory_export::{ExportFilter, memory_export};
        use crate::tools::memory_import::{ImportStrategy, memory_import};

        let (_from, source) = setup();
        let (_to, target) = setup();
        memory_task_save(
            &source,
            "Release",
            Some("blocked"),
            None,
            Some(vec![
                "package\tlinux".into(),
                r#"publish "stable", then tag"#.into(),
            ]),
            Some(vec!["review".into()]),
            Some(vec!["release\tnotes.md".into(), r"docs\guide.md".into()]),
            Some(vec!["ship\tFriday".into()]),
            None,
            Some("release"),
        )
        .unwrap();
        let archive = memory_export(&source, &ExportFilter::default()).unwrap();
        memory_import(&target, &archive, ImportStrategy::Merge, false).unwrap();

        let list: serde_json::Value =
            serde_json::from_str(&memory_task_list(&target, None).unwrap()).unwrap();
        assert_eq!(list[0]["next_steps_count"], 2);
        assert_eq!(list[0]["files_count"], 2);
        let resume = memory_task_resume(&target, "release").unwrap();
        assert!(resume.contains("package linux"));
        assert!(resume.contains("ship Friday"));

        memory_task_save(
            &target,
            "Release",
            None,
            Some(75),
            None,
            None,
            None,
            None,
            None,
            Some("release"),
        )
        .unwrap();
        let updated = read_task(&target, "release").unwrap();
        assert_eq!(updated.progress, 75);
        assert_eq!(
            updated.next_steps,
            ["package linux", r#"publish "stable", then tag"#]
        );
        assert_eq!(
            updated.files_modified,
            ["release notes.md", r"docs\guide.md"]
        );
        assert_eq!(updated.decisions, ["ship Friday"]);
        assert_eq!(updated.blockers, ["review"]);

        // Closing can be the first write after import.
        let (_tmp, fresh) = setup();
        memory_import(&fresh, &archive, ImportStrategy::Merge, false).unwrap();
        memory_task_close(&fresh, "release", Some("Shipped")).unwrap();
        let closed = read_task(&fresh, "release").unwrap();
        assert_eq!(closed.status, TaskStatus::Done);
        assert_eq!(closed.next_steps, updated.next_steps);
        assert_eq!(closed.files_modified, updated.files_modified);
        assert_eq!(closed.decisions, updated.decisions);
    }

    #[test]
    fn task_reader_accepts_only_string_arrays_for_inline_lists() {
        let task = parse_task(
            r#"---
title: "[\"ordinary title\"]"
next_steps: ["one, two","three\nfour"]
blockers: ["partial",42]
decisions: not a list
files_modified:
  - "lib.rs"
session_history: ["first","second"]
---
body"#,
        )
        .unwrap();
        assert_eq!(task.title, r#"["ordinary title"]"#);
        assert_eq!(task.next_steps, ["one, two", "three four"]);
        assert!(task.blockers.is_empty());
        assert!(task.decisions.is_empty());
        assert_eq!(task.files_modified, ["lib.rs"]);
        assert_eq!(task.session_history, ["first", "second"]);
    }

    #[test]
    fn parse_task_roundtrip() {
        let task = Task {
            id: "test-id".into(),
            title: "Test Task".into(),
            status: TaskStatus::InProgress,
            progress: 75,
            next_steps: vec!["Step 1".into(), "Step 2".into()],
            blockers: vec![],
            files_modified: vec!["src/main.rs".into()],
            decisions: vec![],
            session_history: vec!["ses_123".into()],
            created_at: "2026-06-11T10:00:00Z".into(),
            updated_at: "2026-06-11T12:00:00Z".into(),
            context: "Some context here.".into(),
        };
        let md = task.to_markdown();
        let parsed = parse_task(&md).unwrap();
        assert_eq!(parsed.id, "test-id");
        assert_eq!(parsed.title, "Test Task");
        assert_eq!(parsed.progress, 75);
        assert_eq!(parsed.next_steps.len(), 2);
        assert_eq!(parsed.files_modified.len(), 1);
    }

    #[test]
    fn task_id_rejects_path_traversal() {
        let (_tmp, svc) = setup();
        // Each of these must be rejected before any filesystem path is built.
        for bad in [
            "../escape",
            "..",
            "a/b",
            "a\\b",
            "foo\x00bar",
            "sub/dir/task",
            "good..bad",
        ] {
            let err = memory_task_resume(&svc, bad).unwrap_err();
            assert!(
                matches!(err, MemoryError::InvalidArgument(_)),
                "expected InvalidArgument for id {bad:?}, got {err:?}"
            );
            let err = memory_task_close(&svc, bad, None).unwrap_err();
            assert!(
                matches!(err, MemoryError::InvalidArgument(_)),
                "expected InvalidArgument for id {bad:?}, got {err:?}"
            );
            let err = memory_task_save(
                &svc,
                "t",
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                Some(bad),
            )
            .unwrap_err();
            assert!(
                matches!(err, MemoryError::InvalidArgument(_)),
                "expected InvalidArgument for id {bad:?}, got {err:?}"
            );
        }
        // The tasks/ dir must not exist after the rejected attempts.
        assert!(
            !svc.mount.root.join(TASKS_DIR).exists(),
            "tasks/ dir should not have been created by rejected saves"
        );
    }

    #[test]
    fn reading_a_task_uses_the_file_name_as_its_id() {
        let (_tmp, svc) = setup();
        memory_task_save(
            &svc,
            "Planted task",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            Some("claimed-id"),
        )
        .unwrap();
        let tasks_dir = svc.mount.root.join(TASKS_DIR);
        std::fs::rename(
            tasks_dir.join("claimed-id.md"),
            tasks_dir.join("real-id.md"),
        )
        .unwrap();

        // Keeping the frontmatter id here would make close and save write to
        // claimed-id.md while the listing advertises real-id, forking the task
        // into two files.
        let task = read_task(&svc, "real-id").unwrap();
        assert_eq!(task.id, "real-id");
    }

    #[test]
    fn task_listing_derives_the_id_from_the_file_name() {
        let (_tmp, svc) = setup();
        memory_task_save(
            &svc,
            "Planted task",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            Some("claimed-id"),
        )
        .unwrap();

        // Rename the file: the frontmatter still claims `claimed-id`, while the
        // only id the other tools would look up is the file name.
        let tasks_dir = svc.mount.root.join(TASKS_DIR);
        std::fs::rename(
            tasks_dir.join("claimed-id.md"),
            tasks_dir.join("real-id.md"),
        )
        .unwrap();

        // A file whose stem is not a valid id cannot be addressed at all, so it
        // must not be listed either.
        std::fs::write(tasks_dir.join("bad.id.md"), "---\nid: bad.id\n---\n").unwrap();

        let tasks = load_task_summaries(&svc, None).unwrap();
        assert_eq!(tasks.len(), 1, "only the addressable task is listed");
        assert_eq!(
            tasks[0].id, "real-id",
            "the listed id must be one that resume, close and save accept"
        );
        assert!(memory_task_resume(&svc, &tasks[0].id).is_ok());
    }

    #[test]
    fn task_save_creates_when_explicit_id_missing() {
        let (_tmp, svc) = setup();
        // Explicit id that does not yet exist must create, not NotFound.
        let result = memory_task_save(
            &svc,
            "Brand new task",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            Some("custom-id-42"),
        )
        .unwrap();
        assert!(result.contains("custom-id-42"));

        let resume = memory_task_resume(&svc, "custom-id-42").unwrap();
        assert!(resume.contains("Brand new task"));
    }

    /// `progress` is documented as a percentage, so every entry point has to
    /// saturate at 100 instead of wrapping. The MCP layer receives a `u32`
    /// and narrows it to the `u8` the task file stores; a bare `as u8`
    /// would turn `256` into `0` and `300` into `44`.
    #[test]
    fn progress_is_clamped_instead_of_wrapping() {
        assert_eq!(clamp_progress(0), 0);
        assert_eq!(clamp_progress(50), 50);
        assert_eq!(clamp_progress(100), 100);
        assert_eq!(clamp_progress(101), 100);
        // The wrapping cases: `256 as u8 == 0`, `300 as u8 == 44`.
        assert_eq!(clamp_progress(256), 100);
        assert_eq!(clamp_progress(300), 100);
        assert_eq!(clamp_progress(u32::MAX), 100);
    }

    /// The frontmatter is written by the agent (and can be hand-edited), so
    /// the parse path has to enforce the same range the save path does —
    /// otherwise a stored `progress: 150` resurfaces as "150%".
    #[test]
    fn parse_task_clamps_an_out_of_range_progress() {
        let md = "---\nid: t-range\ntitle: Range\nstatus: in-progress\nprogress: 150\ncreated_at: 2026-06-11T10:00:00Z\nupdated_at: 2026-06-11T12:00:00Z\n---\n\nbody\n";
        let parsed = parse_task(md).unwrap();
        assert_eq!(parsed.progress, 100);

        // A value above the u8 range still saturates instead of failing over.
        let md_big = "---\nid: t-range\ntitle: Range\nstatus: in-progress\nprogress: 300\ncreated_at: 2026-06-11T10:00:00Z\nupdated_at: 2026-06-11T12:00:00Z\n---\n\nbody\n";
        let parsed_big = parse_task(md_big).unwrap();
        assert_eq!(parsed_big.progress, 100);

        // A value that is not a number at all falls back to 0, as before.
        let md_nan = "---\nid: t-range\ntitle: Range\nstatus: in-progress\nprogress: abc\ncreated_at: 2026-06-11T10:00:00Z\nupdated_at: 2026-06-11T12:00:00Z\n---\n\nbody\n";
        let parsed_nan = parse_task(md_nan).unwrap();
        assert_eq!(parsed_nan.progress, 0);
    }
}
