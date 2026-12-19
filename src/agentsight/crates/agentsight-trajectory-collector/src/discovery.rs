//! Local agent session file discovery.
//!
//! Scans known local AI agent session roots for JSONL and legacy Gemini JSON
//! files to convert into ATIF. Qoder/QoderWork/Claude Code share the JSONL
//! schema; Codex/Cursor/Gemini CLI roots are discovered here so converter
//! support can be added without changing the API surface.

use std::collections::HashSet;
use std::path::{Path, PathBuf};

use crate::qwen;

/// Session file storage layout.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Layout {
    /// `<root>/<project>/<session>.jsonl`, optionally with `transcript/` and
    /// `<session>/subagents/agent-*.jsonl` children.
    PerProject,
    /// `<root>/<session>.jsonl`.
    Flat,
    /// Gemini CLI and Qwen Code sessions under `<root>/<project>/chats/`.
    Chats,
    /// Cline API histories under `tasks/<task-id>/`.
    ClineTasks,
}

/// Known local session roots relative to a home directory.
struct SessionRoot {
    rel_dir: &'static str,
    source: &'static str,
    layout: Layout,
    scan_subdirs: &'static [&'static str],
}

/// Maximum recursion below an explicit scan root when looking for SDK-owned
/// `.claude/projects` trees. This covers per-session workspaces without turning
/// a broad mount into an unbounded filesystem walk.
const MAX_CLAUDE_ROOT_DEPTH: usize = 4;
const MAX_CLAUDE_ROOT_DIRECTORIES: usize = 4096;

pub const QWEN_PROJECTS: &str = ".qwen/projects";

const SESSION_ROOTS: &[SessionRoot] = &[
    SessionRoot {
        rel_dir: ".claude/projects",
        source: "claude-code",
        layout: Layout::PerProject,
        scan_subdirs: &[],
    },
    SessionRoot {
        rel_dir: ".qoderwork/projects",
        source: "qoderwork",
        layout: Layout::PerProject,
        scan_subdirs: &["transcript"],
    },
    SessionRoot {
        rel_dir: ".qoder/projects",
        source: "qoder",
        layout: Layout::PerProject,
        scan_subdirs: &["transcript"],
    },
    SessionRoot {
        rel_dir: ".codex/sessions",
        source: "codex",
        layout: Layout::Flat,
        scan_subdirs: &[],
    },
    SessionRoot {
        rel_dir: ".codex/archived_sessions",
        source: "codex",
        layout: Layout::Flat,
        scan_subdirs: &[],
    },
    SessionRoot {
        rel_dir: ".cursor/projects",
        source: "cursor",
        layout: Layout::PerProject,
        scan_subdirs: &[],
    },
    SessionRoot {
        rel_dir: ".gemini/tmp",
        source: "gemini-cli",
        layout: Layout::Chats,
        scan_subdirs: &[],
    },
    SessionRoot {
        rel_dir: QWEN_PROJECTS,
        source: qwen::SOURCE,
        layout: Layout::Chats,
        scan_subdirs: &[],
    },
    SessionRoot {
        rel_dir: crate::cline::LINUX_TASKS_ROOT,
        source: "cline",
        layout: Layout::ClineTasks,
        scan_subdirs: &[],
    },
    SessionRoot {
        rel_dir: crate::cline::MACOS_TASKS_ROOT,
        source: "cline",
        layout: Layout::ClineTasks,
        scan_subdirs: &[],
    },
];

/// A discovered session file.
#[derive(Debug, Clone)]
pub struct DiscoveredSession {
    /// Path to the JSONL file.
    pub path: PathBuf,
    /// Decoded project name (e.g., "data-skillopt").
    pub project: String,
    /// Session identifier (filename UUID; subagents use
    /// `<parent>:subagent:<uuid>` to stay unique per file).
    pub session_id: String,
    /// Whether this is a sub-agent session.
    pub is_subagent: bool,
    /// Which product wrote the file: "qoder" or "qoderwork".
    pub source: String,
}

/// Discover all supported local sessions.
///
/// `scan_dirs` overrides the default scan roots. Each entry is interpreted by
/// path (`.qoderwork`, `.qoder`, `.claude`, `.codex`, `.cursor`) to choose the
/// source label and layout. When `None`, standard homes and the inherited
/// `CLAUDE_CONFIG_DIR` are probed. Explicit roots may also contain nested
/// `.claude/projects` directories.
pub fn discover_sessions(scan_dirs: Option<&[PathBuf]>) -> Vec<DiscoveredSession> {
    let roots = match scan_dirs {
        Some(list) => list
            .iter()
            .flat_map(|dir| configured_scan_roots(dir))
            .collect(),
        None => default_scan_roots(),
    };

    let mut sessions = Vec::new();
    for root in roots {
        if !root.dir.exists() {
            log::debug!(
                "Trajectory scan: skipping non-existent dir {}",
                root.dir.display()
            );
            continue;
        }
        sessions.extend(discover_in_root(&root));
    }

    // Sort and deduplicate because a standard home root and
    // `CLAUDE_CONFIG_DIR` may resolve to the same projects directory.
    sessions.sort_by(|a, b| a.path.cmp(&b.path));
    sessions.dedup_by(|left, right| left.path == right.path);
    sessions
}

struct ScanRoot {
    dir: PathBuf,
    source: String,
    layout: Layout,
    scan_subdirs: &'static [&'static str],
    expected_uid: Option<u32>,
}

const MAX_PROJECT_ROOT_BYTES: u64 = 4096;

/// Verify `path` is an actual directory (never a symlink) and, on Unix when
/// `expected_uid` is set, is owned by that UID.
pub(crate) fn is_safe_dir_for_owner(path: &Path, expected_uid: Option<u32>) -> bool {
    let Ok(meta) = std::fs::symlink_metadata(path) else {
        return false;
    };
    if meta.file_type().is_symlink() || !meta.is_dir() {
        return false;
    }
    #[cfg(unix)]
    if let Some(uid) = expected_uid {
        use std::os::unix::fs::MetadataExt;
        if meta.uid() != uid {
            return false;
        }
    }
    #[cfg(not(unix))]
    let _ = expected_uid;
    true
}

/// Verify `path` is a regular file. When `expected_uid` is set (multi-user
/// `/home/*` scanning), symlinks and files owned by a different UID are
/// rejected so an unprivileged user cannot trick the root collector into
/// ingesting another user's or root's files. For explicitly configured
/// `scan_dirs` (`expected_uid == None`), symlinks to regular files remain
/// supported while directory symlinks are still rejected.
pub(crate) fn is_safe_file_for_owner(path: &Path, expected_uid: Option<u32>) -> bool {
    if let Some(uid) = expected_uid {
        let Ok(meta) = std::fs::symlink_metadata(path) else {
            return false;
        };
        if meta.file_type().is_symlink() || !meta.is_file() {
            return false;
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            if meta.uid() != uid {
                return false;
            }
        }
        #[cfg(not(unix))]
        let _ = uid;
        true
    } else {
        path.is_file()
    }
}

/// Open a regular file without following symlinks (`O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC`),
/// verify regular-file type and optional owner UID, and read at most `max_bytes`.
pub(crate) fn read_nofollow_regular_string(
    path: &Path,
    max_bytes: u64,
    expected_uid: Option<u32>,
) -> std::io::Result<String> {
    use std::io::Read;

    #[cfg(unix)]
    let file = {
        use std::os::unix::fs::OpenOptionsExt;
        std::fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC)
            .open(path)?
    };
    #[cfg(not(unix))]
    let file = {
        let meta = std::fs::symlink_metadata(path)?;
        if meta.file_type().is_symlink() || !meta.is_file() {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                "path is not a regular file",
            ));
        }
        std::fs::File::open(path)?
    };

    let meta = file.metadata()?;
    if !meta.is_file() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            "path is not a regular file",
        ));
    }
    #[cfg(unix)]
    if let Some(uid) = expected_uid {
        use std::os::unix::fs::MetadataExt;
        if meta.uid() != uid {
            return Err(std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "file owner does not match home directory owner",
            ));
        }
    }
    #[cfg(not(unix))]
    let _ = expected_uid;

    let mut bytes = Vec::new();
    file.take(max_bytes.saturating_add(1))
        .read_to_end(&mut bytes)?;
    if bytes.len() as u64 > max_bytes {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            "file exceeds maximum allowed size",
        ));
    }
    String::from_utf8(bytes)
        .map_err(|err| std::io::Error::new(std::io::ErrorKind::InvalidData, err))
}

/// Walk `rel_dir` under `home` component-by-component, rejecting any symlink
/// or owner mismatch so a user cannot redirect root discovery out of their home.
fn resolve_owned_rel_dir(home: &Path, rel_dir: &str, expected_uid: Option<u32>) -> Option<PathBuf> {
    let mut cur = home.to_path_buf();
    for component in Path::new(rel_dir).components() {
        let std::path::Component::Normal(seg) = component else {
            return None;
        };
        cur.push(seg);
        if !is_safe_dir_for_owner(&cur, expected_uid) {
            return None;
        }
    }
    Some(cur)
}

/// Default session roots.
///
/// On Linux: scans `/root` + `/home/*` (all users, as before), enforcing
/// non-symlink traversal and owner-UID confinement per home directory.
/// On non-Linux: scans only the current user's home directory.
fn default_scan_roots() -> Vec<ScanRoot> {
    let mut homes: Vec<(PathBuf, Option<u32>)> = Vec::new();

    #[cfg(target_os = "linux")]
    {
        use std::os::unix::fs::MetadataExt;
        let root_home = PathBuf::from("/root");
        if let Ok(meta) = std::fs::symlink_metadata(&root_home) {
            if !meta.file_type().is_symlink() && meta.is_dir() {
                homes.push((root_home, Some(meta.uid())));
            }
        }
        if let Ok(entries) = std::fs::read_dir("/home") {
            for entry in entries.flatten() {
                let path = entry.path();
                if let Ok(meta) = std::fs::symlink_metadata(&path) {
                    if !meta.file_type().is_symlink() && meta.is_dir() {
                        homes.push((path, Some(meta.uid())));
                    }
                }
            }
        }
    }

    #[cfg(not(target_os = "linux"))]
    {
        if let Some(home) = dirs::home_dir() {
            homes.push((home, None));
        }
    }

    let mut roots = Vec::new();
    for (home, expected_uid) in homes {
        for root in SESSION_ROOTS {
            if let Some(dir) = resolve_owned_rel_dir(&home, root.rel_dir, expected_uid) {
                roots.push(ScanRoot {
                    dir,
                    source: root.source.to_string(),
                    layout: root.layout,
                    scan_subdirs: root.scan_subdirs,
                    expected_uid,
                });
            }
        }
    }
    if let Some(config_dir) =
        std::env::var_os("CLAUDE_CONFIG_DIR").filter(|value| !value.is_empty())
    {
        if let Some(root) = claude_config_scan_root(Path::new(&config_dir)) {
            roots.push(root);
        }
    }
    if let Some(projects) = qwen_projects_override() {
        roots.push(qwen_scan_root(projects));
    }
    deduplicate_roots(roots)
}

/// Resolve the same project root for the current user's local trace and viewer.
pub fn local_qwen_projects(home: &Path) -> PathBuf {
    qwen_projects_override().unwrap_or_else(|| home.join(QWEN_PROJECTS))
}

fn qwen_projects_override() -> Option<PathBuf> {
    let base = ["QWEN_RUNTIME_DIR", "QWEN_HOME"]
        .into_iter()
        .find_map(|name| std::env::var_os(name).filter(|path| !path.is_empty()))?;
    let base = PathBuf::from(base);
    let base = if let Ok(relative) = base.strip_prefix("~") {
        dirs::home_dir()?.join(relative)
    } else {
        base
    };
    Some(std::path::absolute(base).ok()?.join("projects"))
}

fn qwen_scan_root(dir: PathBuf) -> ScanRoot {
    ScanRoot {
        dir,
        source: qwen::SOURCE.into(),
        layout: Layout::Chats,
        scan_subdirs: &[],
        expected_uid: None,
    }
}

/// Discover Qwen Code files below this projects directory for the local viewer.
pub fn discover_qwen_projects(dir: &Path) -> Vec<DiscoveredSession> {
    discover_in_chats_dir(&qwen_scan_root(dir.to_path_buf()))
}

/// Resolves one configured path into concrete session roots.
///
/// Claude Agent SDK deployments may create one `<workspace>/.claude` per
/// tenant. Inspect bounded descendants for that canonical marker before
/// applying the backward-compatible Qoder fallback.
fn configured_scan_roots(dir: &Path) -> Vec<ScanRoot> {
    // scan_dirs 可以包含 Hermes 数据库文件，不能将其当作 JSONL 目录反复读取。
    if dir.is_file() {
        return Vec::new();
    }
    if dir.ends_with(".qwen") {
        return vec![qwen_scan_root(dir.join("projects"))];
    }
    if dir.ends_with(QWEN_PROJECTS) {
        return vec![qwen_scan_root(dir.to_path_buf())];
    }
    if let (Some(override_dir), Ok(path)) = (qwen_projects_override(), std::path::absolute(dir)) {
        if path == override_dir || override_dir.parent() == Some(path.as_path()) {
            return vec![qwen_scan_root(override_dir)];
        }
    }
    if let Some(projects) = standard_claude_projects_root(dir) {
        return vec![claude_scan_root(projects)];
    }

    let root = root_from_path(dir);
    // 已知会话根目录不再递归探测，避免每轮遍历已有 Agent 的整个工程树。
    if SESSION_ROOTS
        .iter()
        .any(|known| dir.ends_with(known.rel_dir))
    {
        return vec![root];
    }
    let mut roots = vec![root];
    let mut projects = Vec::new();
    let mut remaining = MAX_CLAUDE_ROOT_DIRECTORIES;
    find_nested_claude_projects(dir, 0, &mut remaining, &mut projects);
    roots.extend(projects.into_iter().map(claude_scan_root));
    roots
}

fn standard_claude_projects_root(dir: &Path) -> Option<PathBuf> {
    if dir.file_name().is_some_and(|name| name == "projects")
        && dir
            .parent()
            .and_then(Path::file_name)
            .is_some_and(|name| name == ".claude")
    {
        return Some(dir.to_path_buf());
    }
    let projects = dir.join("projects");
    (dir.file_name().is_some_and(|name| name == ".claude") && projects.is_dir()).then_some(projects)
}

/// Resolves the SDK's explicit config contract without guessing from its name.
fn claude_config_scan_root(config_dir: &Path) -> Option<ScanRoot> {
    let projects = config_dir.join("projects");
    projects.is_dir().then(|| claude_scan_root(projects))
}

fn find_nested_claude_projects(
    dir: &Path,
    depth: usize,
    remaining: &mut usize,
    roots: &mut Vec<PathBuf>,
) {
    if depth >= MAX_CLAUDE_ROOT_DEPTH || *remaining == 0 {
        return;
    }
    *remaining -= 1;
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let Ok(file_type) = entry.file_type() else {
            continue;
        };
        if !file_type.is_dir() || file_type.is_symlink() {
            continue;
        }
        if *remaining == 0 {
            log::warn!("Claude 工作区扫描达到目录预算，请缩小 scan_dirs 范围");
            break;
        }
        let path = entry.path();
        if let Some(projects) = standard_claude_projects_root(&path) {
            *remaining -= 1;
            roots.push(projects);
            continue;
        }
        find_nested_claude_projects(&path, depth + 1, remaining, roots);
    }
}

fn claude_scan_root(dir: PathBuf) -> ScanRoot {
    ScanRoot {
        dir,
        source: "claude-code".to_string(),
        layout: Layout::PerProject,
        scan_subdirs: &[],
        expected_uid: None,
    }
}

fn deduplicate_roots(roots: Vec<ScanRoot>) -> Vec<ScanRoot> {
    let mut seen = HashSet::new();
    roots
        .into_iter()
        .filter(|root| seen.insert((root.dir.clone(), root.source.clone())))
        .collect()
}

/// Infer the source and layout for a user-provided scan directory.
fn root_from_path(dir: &Path) -> ScanRoot {
    let path = dir.to_string_lossy().to_lowercase();
    let matched = SESSION_ROOTS
        .iter()
        .find(|root| path.contains(root.rel_dir));
    if let Some(root) = matched {
        return ScanRoot {
            dir: dir.to_path_buf(),
            source: root.source.to_string(),
            layout: root.layout,
            scan_subdirs: root.scan_subdirs,
            expected_uid: None,
        };
    }

    // Backward-compatible default: existing configs passed Qoder projects dirs.
    // A `.gemini` config without the `tmp` segment is normalized onto the
    // runtime root the CLI actually writes chats under (reaching this point
    // means no known root — including `.gemini/tmp` — matched the path).
    let is_cline = path.contains(crate::cline::STORAGE_DIR);
    let dir = if is_cline && !dir.ends_with("tasks") {
        dir.join("tasks")
    } else if path.contains(".gemini") {
        dir.join("tmp")
    } else {
        dir.to_path_buf()
    };
    let source = source_from_path(&dir);
    ScanRoot {
        dir,
        source,
        layout: if is_cline {
            Layout::ClineTasks
        } else if path.contains(".codex") {
            Layout::Flat
        } else if path.contains(".gemini") {
            Layout::Chats
        } else {
            Layout::PerProject
        },
        scan_subdirs: if is_cline || path.contains(".codex") || path.contains(".gemini") {
            &[]
        } else {
            &["transcript"]
        },
        expected_uid: None,
    }
}

/// Derive the source label from a session root path.
fn source_from_path(dir: &Path) -> String {
    let path = dir.to_string_lossy().to_lowercase();
    if path.contains(crate::cline::STORAGE_DIR) {
        "cline".to_string()
    } else if path.contains(".qoderwork") {
        "qoderwork".to_string()
    } else if path.contains(".qoder") {
        "qoder".to_string()
    } else if path.contains(".claude") {
        "claude-code".to_string()
    } else if path.contains(".codex") {
        "codex".to_string()
    } else if path.contains(".cursor") {
        "cursor".to_string()
    } else if path.contains(".gemini") {
        "gemini-cli".to_string()
    } else {
        "qoder".to_string()
    }
}

/// Discover sessions within a single configured root.
fn discover_in_root(root: &ScanRoot) -> Vec<DiscoveredSession> {
    match root.layout {
        Layout::PerProject => discover_in_projects_dir(root),
        Layout::Flat => discover_in_flat_dir(root),
        Layout::Chats => discover_in_chats_dir(root),
        Layout::ClineTasks => discover_in_cline_tasks(root),
    }
}

/// Discover sessions within a per-project root directory.
fn discover_in_projects_dir(root: &ScanRoot) -> Vec<DiscoveredSession> {
    let mut sessions = Vec::new();

    let entries = match std::fs::read_dir(&root.dir) {
        Ok(e) => e,
        Err(err) => {
            log::warn!(
                "Trajectory scan: failed to read {}: {err}",
                root.dir.display()
            );
            return sessions;
        }
    };

    for entry in entries.flatten() {
        let path = entry.path();
        if !is_safe_dir_for_owner(&path, root.expected_uid) {
            continue;
        }

        let project = decode_project_dir(&entry.file_name().to_string_lossy());
        sessions.extend(discover_in_project_dir(
            &path,
            &project,
            &root.source,
            root.scan_subdirs,
            root.expected_uid,
        ));
    }

    sessions
}

/// Discover sessions within a flat root directory.
fn discover_in_flat_dir(root: &ScanRoot) -> Vec<DiscoveredSession> {
    let mut sessions = Vec::new();
    discover_in_flat_dir_recursive(
        &root.dir,
        "(default)",
        &root.source,
        root.expected_uid,
        &mut sessions,
    );
    sessions
}

fn discover_in_flat_dir_recursive(
    dir: &Path,
    project: &str,
    source: &str,
    expected_uid: Option<u32>,
    sessions: &mut Vec<DiscoveredSession>,
) {
    let entries = match std::fs::read_dir(dir) {
        Ok(e) => e,
        Err(err) => {
            log::debug!("Trajectory scan: failed to read {}: {err}", dir.display());
            return;
        }
    };

    for entry in entries.flatten() {
        let path = entry.path();
        if is_safe_dir_for_owner(&path, expected_uid) {
            discover_in_flat_dir_recursive(&path, project, source, expected_uid, sessions);
            continue;
        }
        let name = entry.file_name().to_string_lossy().to_string();
        if !name.ends_with(".jsonl") {
            continue;
        }
        let stem = name.trim_end_matches(".jsonl");
        if stem.is_empty() || !is_safe_file_for_owner(&path, expected_uid) {
            continue;
        }
        sessions.push(DiscoveredSession {
            path,
            project: project.to_string(),
            session_id: stem.to_string(),
            is_subagent: false,
            source: source.to_string(),
        });
    }
}

fn discover_in_cline_tasks(root: &ScanRoot) -> Vec<DiscoveredSession> {
    let mut sessions = Vec::new();
    let projects = crate::cline::task_projects_for_owner(&root.dir, root.expected_uid);
    let entries = match std::fs::read_dir(&root.dir) {
        Ok(entries) => entries,
        Err(error) => {
            log::warn!(
                "Trajectory scan: failed to read {}: {error}",
                root.dir.display()
            );
            return sessions;
        }
    };
    for entry in entries.flatten() {
        let entry_path = entry.path();
        if !is_safe_dir_for_owner(&entry_path, root.expected_uid) {
            continue;
        }
        let path = entry_path.join(crate::cline::API_HISTORY_FILENAME);
        if !is_safe_file_for_owner(&path, root.expected_uid) {
            continue;
        }
        let Some(session_id) = crate::cline::task_session_id(&path) else {
            continue;
        };
        sessions.push(DiscoveredSession {
            path,
            project: projects
                .get(&session_id)
                .cloned()
                .unwrap_or_else(|| "(default)".to_string()),
            session_id,
            is_subagent: false,
            source: root.source.clone(),
        });
    }
    sessions
}

/// Discover sessions within a Gemini CLI root: `<root>/<project>/chats/`.
///
/// Project directories carry a registry slug, not the project path; the
/// sibling `.project_root` marker file holds the absolute path and yields a
/// human-readable project name. Runtime directories without a `chats/`
/// child (e.g. `bin/`) hold no sessions and are skipped by the join.
fn discover_in_chats_dir(root: &ScanRoot) -> Vec<DiscoveredSession> {
    let mut sessions = Vec::new();
    let qwen = root.source == qwen::SOURCE;
    if qwen && !is_safe_dir_for_owner(&root.dir, root.expected_uid) {
        return sessions;
    }

    let entries = match std::fs::read_dir(&root.dir) {
        Ok(e) => e,
        Err(err) => {
            log::warn!(
                "Trajectory scan: failed to read {}: {err}",
                root.dir.display()
            );
            return sessions;
        }
    };

    for entry in entries.flatten() {
        let path = entry.path();
        if !is_safe_dir_for_owner(&path, root.expected_uid) {
            continue;
        }
        let chats = path.join("chats");
        let have_chats = is_safe_dir_for_owner(&chats, root.expected_uid);
        if !have_chats && !qwen {
            continue;
        }
        let project = (!qwen)
            .then(|| chats_project_name(&path, root.expected_uid))
            .flatten()
            .unwrap_or_else(|| entry.file_name().to_string_lossy().to_string());
        if have_chats {
            sessions.extend(discover_in_chats_project(
                &chats,
                &project,
                &root.source,
                root.expected_uid,
            ));
        }
        if qwen {
            let subagents = path.join("subagents");
            if is_safe_dir_for_owner(&subagents, root.expected_uid) {
                if let Ok(parents) = std::fs::read_dir(subagents) {
                    for parent in parents.flatten().map(|entry| entry.path()) {
                        if is_safe_dir_for_owner(&parent, root.expected_uid) {
                            sessions.extend(discover_chats_subagents(
                                &parent,
                                &project,
                                &root.source,
                                root.expected_uid,
                            ));
                        }
                    }
                }
            }
        }
    }

    sessions
}

/// Read the project name from a Gemini CLI project directory's
/// `.project_root` marker (the absolute project path), refusing symlinks,
/// non-regular files, oversized files, and owner mismatches.
fn chats_project_name(project_dir: &Path, expected_uid: Option<u32>) -> Option<String> {
    let content = read_nofollow_regular_string(
        &project_dir.join(".project_root"),
        MAX_PROJECT_ROOT_BYTES,
        expected_uid,
    )
    .ok()?;
    let name = Path::new(content.trim())
        .file_name()?
        .to_string_lossy()
        .to_string();
    (!name.is_empty()).then_some(name)
}

/// Discover session files inside one `<project>/chats/` directory.
///
/// Main sessions use `.jsonl` record streams or legacy `.json` documents.
/// Any non-empty stem is accepted; subdirectories hold
/// sub-agent transcripts named by their full session id.
fn discover_in_chats_project(
    chats: &Path,
    project: &str,
    source: &str,
    expected_uid: Option<u32>,
) -> Vec<DiscoveredSession> {
    let mut sessions = Vec::new();

    let entries = match std::fs::read_dir(chats) {
        Ok(e) => e,
        Err(err) => {
            log::debug!("Trajectory scan: failed to read {}: {err}", chats.display());
            return sessions;
        }
    };

    for entry in entries.flatten() {
        let path = entry.path();
        let name = entry.file_name().to_string_lossy().to_string();

        if source != qwen::SOURCE && is_safe_dir_for_owner(&path, expected_uid) {
            sessions.extend(discover_chats_subagents(
                &path,
                project,
                source,
                expected_uid,
            ));
            continue;
        }
        let Some(stem) = chat_file_stem(&name, source) else {
            continue;
        };
        if stem.is_empty() || !is_safe_file_for_owner(&path, expected_uid) {
            continue;
        }
        sessions.push(DiscoveredSession {
            path,
            project: project.to_string(),
            session_id: stem.to_string(),
            is_subagent: false,
            source: source.to_string(),
        });
    }

    sessions
}

fn chat_file_stem<'a>(name: &'a str, source: &str) -> Option<&'a str> {
    if source == qwen::SOURCE {
        name.strip_suffix(".jsonl")
    } else {
        name.strip_suffix(".jsonl")
            .or_else(|| name.strip_suffix(".json"))
    }
}

/// Discover sub-agent transcripts under `chats/<parent-session>/`.
///
/// Gemini nests sub-agents below the parent's full session id (not the
/// parent's file stem), so the composite id keeps per-file uniqueness but
/// does not join back to the parent's discovered row.
fn discover_chats_subagents(
    parent_dir: &Path,
    project: &str,
    source: &str,
    expected_uid: Option<u32>,
) -> Vec<DiscoveredSession> {
    let mut sessions = Vec::new();
    let parent = parent_dir
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_default();

    let Ok(entries) = std::fs::read_dir(parent_dir) else {
        return sessions;
    };
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        let Some(stem) = chat_file_stem(&name, source) else {
            continue;
        };
        if stem.is_empty() || (source == qwen::SOURCE && !stem.starts_with("agent-")) {
            continue;
        }
        let path = entry.path();
        if !is_safe_file_for_owner(&path, expected_uid) {
            continue;
        }
        sessions.push(DiscoveredSession {
            path,
            project: project.to_string(),
            session_id: format!("{parent}:subagent:{stem}"),
            is_subagent: true,
            source: source.to_string(),
        });
    }
    sessions
}

/// Discover sessions within a single project directory.
fn discover_in_project_dir(
    project_dir: &Path,
    project: &str,
    source: &str,
    scan_subdirs: &[&str],
    expected_uid: Option<u32>,
) -> Vec<DiscoveredSession> {
    let mut sessions = Vec::new();

    let entries = match std::fs::read_dir(project_dir) {
        Ok(e) => e,
        Err(err) => {
            log::debug!(
                "Trajectory scan: failed to read {}: {err}",
                project_dir.display()
            );
            return sessions;
        }
    };

    for entry in entries.flatten() {
        let path = entry.path();
        let name = entry.file_name().to_string_lossy().to_string();
        let is_dir = is_safe_dir_for_owner(&path, expected_uid);

        // Some agents store sessions under a whitelisted subdir such as
        // Qoder's `transcript/`; recurse one level so both layouts are covered.
        if is_dir && scan_subdirs.contains(&name.as_str()) {
            sessions.extend(discover_in_project_dir(
                &path,
                project,
                source,
                scan_subdirs,
                expected_uid,
            ));
            continue;
        }

        // Main session files: <uuid>.jsonl
        if !is_dir && name.ends_with(".jsonl") {
            let stem = name.trim_end_matches(".jsonl");
            // Skip agent-* files (sub-agents are stored under subagents/)
            if stem.starts_with("agent-")
                || !is_valid_session_id(stem)
                || !is_safe_file_for_owner(&path, expected_uid)
            {
                continue;
            }
            sessions.push(DiscoveredSession {
                path: path.clone(),
                project: project.to_string(),
                session_id: stem.to_string(),
                is_subagent: false,
                source: source.to_string(),
            });
            continue;
        }

        // Sub-agent sessions: <uuid>/subagents/agent-<stem>.jsonl
        //
        // Historical Qoder versions named subagent files `agent-<uuid>.jsonl`;
        // newer versions embed the subagent type, e.g.
        // `agent-aExplore-b4b7e9141b9524f6.jsonl`. Accept any non-empty stem
        // (the `agent-` prefix + `.jsonl` suffix already gate the file).
        if is_dir && is_valid_session_id(&name) {
            let subagents_dir = path.join("subagents");
            if !is_safe_dir_for_owner(&subagents_dir, expected_uid) {
                continue;
            }
            let Ok(sub_entries) = std::fs::read_dir(&subagents_dir) else {
                continue;
            };
            for sub_entry in sub_entries.flatten() {
                let sub_name = sub_entry.file_name().to_string_lossy().to_string();
                if !sub_name.ends_with(".jsonl") || !sub_name.starts_with("agent-") {
                    continue;
                }
                let sub_stem = sub_name
                    .trim_end_matches(".jsonl")
                    .trim_start_matches("agent-");
                let sub_path = sub_entry.path();
                if is_valid_subagent_stem(sub_stem)
                    && is_safe_file_for_owner(&sub_path, expected_uid)
                {
                    sessions.push(DiscoveredSession {
                        path: sub_path,
                        project: project.to_string(),
                        session_id: format!("{name}:subagent:{sub_stem}"),
                        is_subagent: true,
                        source: source.to_string(),
                    });
                }
            }
        }
    }

    sessions
}

/// Decode a QoderWork/Qoder project directory name.
///
/// Examples:
/// - `-data-skillopt` → `data-skillopt`
/// - `-Users-john-projects-myapp` → `myapp`
/// - `myproject` → `myproject`
pub fn decode_project_dir(encoded: &str) -> String {
    if !encoded.starts_with('-') {
        return normalize_name(encoded);
    }

    let parts: Vec<&str> = encoded.split('-').filter(|s| !s.is_empty()).collect();

    // Look for known parent directory markers (use the LAST match)
    let parent_markers = [
        "code",
        "coding",
        "dev",
        "development",
        "projects",
        "repos",
        "src",
        "work",
        "workspace",
    ];

    let mut best_match: Option<usize> = None;
    for (i, part) in parts[..parts.len().saturating_sub(1)].iter().enumerate() {
        if parent_markers.contains(&part.to_lowercase().as_str()) {
            best_match = Some(i);
        }
    }

    if let Some(i) = best_match {
        if i + 1 < parts.len() {
            let project = parts[i + 1..].join("-");
            if !project.is_empty() {
                return normalize_name(&project);
            }
        }
    }

    // No marker found — return all parts joined (just strip leading dash)
    normalize_name(&parts.join("-"))
}

/// Simple name normalization.
fn normalize_name(s: &str) -> String {
    s.trim_start_matches(['-', '.']).to_string()
}

/// Check if a string looks like a valid session ID (UUID format).
fn is_valid_session_id(s: &str) -> bool {
    // UUID format: 8-4-4-4-12 hex digits
    if s.len() != 36 {
        return false;
    }
    let parts: Vec<&str> = s.split('-').collect();
    if parts.len() != 5 {
        return false;
    }
    let expected_lens = [8, 4, 4, 4, 12];
    for (part, &expected_len) in parts.iter().zip(expected_lens.iter()) {
        if part.len() != expected_len || !part.chars().all(|c| c.is_ascii_hexdigit()) {
            return false;
        }
    }
    true
}

/// Check if a subagent file stem is usable as a session-id component.
///
/// Accepts both the legacy UUID form and the newer `<type>-<hex>` form
/// (e.g. `aExplore-b4b7e9141b9524f6`). Only rejects empty stems and stems
/// with characters that would be unsafe in a composite session id.
fn is_valid_subagent_stem(s: &str) -> bool {
    !s.is_empty()
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
}

#[cfg(test)]
mod tests {
    use super::*;

    const UUID_A: &str = "be0aa488-4e56-4604-bdf0-e12cc387392d";
    const UUID_B: &str = "11111111-2222-3333-4444-555555555555";

    fn tmp_projects_dir(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("traj-disc-{tag}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn test_decode_project_dir() {
        assert_eq!(decode_project_dir("-data-skillopt"), "data-skillopt");
        assert_eq!(decode_project_dir("-Users-john-projects-myapp"), "myapp");
        assert_eq!(decode_project_dir("myproject"), "myproject");
        assert_eq!(decode_project_dir("-data-work-repos-foo"), "foo");
        assert_eq!(decode_project_dir("-Users-alice-projects-dev"), "dev");
        assert_eq!(decode_project_dir("-Users-alice-projects-my-dev"), "my-dev");
        assert_eq!(decode_project_dir("-Users-alice-work-projects"), "projects");
        assert_eq!(decode_project_dir("-Users-alice-src"), "Users-alice-src");
        assert_eq!(decode_project_dir("-dev"), "dev");
    }

    #[test]
    fn test_is_valid_session_id() {
        assert!(is_valid_session_id(UUID_A));
        assert!(!is_valid_session_id("agent-123"));
        assert!(!is_valid_session_id("not-a-uuid"));
        assert!(!is_valid_session_id(""));
    }

    #[test]
    fn test_is_valid_subagent_stem() {
        // Legacy UUID form
        assert!(is_valid_subagent_stem(UUID_B));
        // Newer <type>-<hex> form
        assert!(is_valid_subagent_stem("aExplore-b4b7e9141b9524f6"));
        assert!(is_valid_subagent_stem("ageneral-purpose-fa6bcbf451087ee5"));
        // Rejects empty and unsafe characters
        assert!(!is_valid_subagent_stem(""));
        assert!(!is_valid_subagent_stem("bad/name"));
        assert!(!is_valid_subagent_stem("has space"));
    }

    #[test]
    fn test_discover_filters_and_subagents() {
        let projects = tmp_projects_dir("main");
        let proj = projects.join("-data-myapp");
        std::fs::create_dir_all(&proj).unwrap();

        // Valid main session
        std::fs::write(proj.join(format!("{UUID_A}.jsonl")), "{}\n").unwrap();
        // Invalid names must be skipped
        std::fs::write(proj.join("notes.jsonl"), "{}\n").unwrap();
        std::fs::write(proj.join(format!("agent-{UUID_B}.jsonl")), "{}\n").unwrap();
        // Sub-agent session under <uuid>/subagents/ (legacy UUID name)
        let sub = proj.join(UUID_A).join("subagents");
        std::fs::create_dir_all(&sub).unwrap();
        std::fs::write(sub.join(format!("agent-{UUID_B}.jsonl")), "{}\n").unwrap();
        // Newer <type>-<hex> subagent name must also be discovered
        std::fs::write(sub.join("agent-aExplore-b4b7e9141b9524f6.jsonl"), "{}\n").unwrap();

        let sessions = discover_sessions(Some(std::slice::from_ref(&projects)));
        assert_eq!(sessions.len(), 3, "one main + two subagents: {sessions:?}");

        let main = sessions.iter().find(|s| !s.is_subagent).unwrap();
        assert_eq!(main.session_id, UUID_A);
        assert_eq!(main.project, "data-myapp");
        assert_eq!(main.source, "qoder");

        assert!(sessions
            .iter()
            .any(|s| s.is_subagent && s.session_id == format!("{UUID_A}:subagent:{UUID_B}")));
        assert!(sessions.iter().any(|s| s.is_subagent
            && s.session_id == format!("{UUID_A}:subagent:aExplore-b4b7e9141b9524f6")));

        let _ = std::fs::remove_dir_all(&projects);
    }

    #[test]
    fn test_discover_transcript_subdir_layout() {
        let projects = tmp_projects_dir("transcript");
        let proj = projects.join("-data-myapp");
        // Newer Qoder layout: sessions under <project>/transcript/
        let transcript = proj.join("transcript");
        std::fs::create_dir_all(&transcript).unwrap();
        std::fs::write(transcript.join(format!("{UUID_A}.jsonl")), "{}\n").unwrap();
        // Old layout in the same project still works
        std::fs::write(proj.join(format!("{UUID_B}.jsonl")), "{}\n").unwrap();

        let sessions = discover_sessions(Some(std::slice::from_ref(&projects)));
        assert_eq!(sessions.len(), 2, "transcript + root layout: {sessions:?}");
        assert!(sessions
            .iter()
            .any(|s| s.session_id == UUID_A && s.path.to_string_lossy().contains("/transcript/")));
        assert!(sessions.iter().any(|s| s.session_id == UUID_B));

        let _ = std::fs::remove_dir_all(&projects);
    }

    #[test]
    fn test_discover_flat_recursive_layout() {
        let base = tmp_projects_dir("flat");
        let root = base.join(".codex").join("sessions");
        let nested = root.join("2026").join("07").join("27");
        std::fs::create_dir_all(&nested).unwrap();
        std::fs::write(nested.join("rollout-abc123.jsonl"), "{}\n").unwrap();

        let sessions = discover_sessions(Some(std::slice::from_ref(&root)));
        assert_eq!(sessions.len(), 1, "recursive flat layout: {sessions:?}");
        assert_eq!(sessions[0].session_id, "rollout-abc123");
        assert_eq!(sessions[0].source, "codex");

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_discover_gemini_chats_layout() {
        let base = tmp_projects_dir("gemini");
        let root = base.join(".gemini").join("tmp");
        let project = root.join("demo-slug");
        let chats = project.join("chats");
        std::fs::create_dir_all(&chats).unwrap();
        // The registry slug maps to a real path via the `.project_root` marker.
        std::fs::write(
            project.join(".project_root"),
            "/Users/alice/work/demo-app\n",
        )
        .unwrap();
        std::fs::write(
            chats.join("session-2026-08-03T10-00-ab12cd34.jsonl"),
            "{}\n",
        )
        .unwrap();
        // Sub-agent transcripts nest under the parent's full session id.
        let parent = "b7c9ed01-1234-4abc-9def-aabbccddeeff";
        let sub = chats.join(parent);
        std::fs::create_dir_all(&sub).unwrap();
        std::fs::write(
            sub.join("c0ffee12-4abc-4def-9abc-112233445566.jsonl"),
            "{}\n",
        )
        .unwrap();
        // Runtime directories without a `chats/` child hold no sessions.
        std::fs::create_dir_all(root.join("bin")).unwrap();

        let sessions = discover_sessions(Some(std::slice::from_ref(&root)));
        assert_eq!(sessions.len(), 2, "main + subagent: {sessions:?}");

        let main = sessions.iter().find(|s| !s.is_subagent).unwrap();
        assert_eq!(main.session_id, "session-2026-08-03T10-00-ab12cd34");
        assert_eq!(main.project, "demo-app");
        assert_eq!(main.source, "gemini-cli");

        let sub = sessions.iter().find(|s| s.is_subagent).unwrap();
        assert_eq!(
            sub.session_id,
            format!("{parent}:subagent:c0ffee12-4abc-4def-9abc-112233445566")
        );

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_gemini_config_root_normalizes_to_tmp() {
        let base = tmp_projects_dir("gemini-norm");
        let config = base.join(".gemini");
        let chats = config.join("tmp").join("demo-slug").join("chats");
        std::fs::create_dir_all(&chats).unwrap();
        std::fs::write(chats.join("session-x.jsonl"), "{}\n").unwrap();

        // A config path ending at `.gemini` (no `tmp` segment) is normalized
        // onto the runtime root the CLI actually writes chats under.
        let sessions = discover_sessions(Some(std::slice::from_ref(&config)));
        assert_eq!(sessions.len(), 1, "normalized root: {sessions:?}");
        assert_eq!(sessions[0].source, "gemini-cli");
        assert_eq!(sessions[0].session_id, "session-x");

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_discover_skips_directories_with_session_suffixes() {
        // PerProject: directories named <uuid>.jsonl/ and agent-*.jsonl/ must be skipped.
        let projects = tmp_projects_dir("skip-dir-per-project");
        let proj = projects.join("-data-myapp");
        let sub = proj.join(UUID_A).join("subagents");
        std::fs::create_dir_all(&sub).unwrap();
        std::fs::write(proj.join(format!("{UUID_A}.jsonl")), "{}\n").unwrap();
        std::fs::create_dir_all(proj.join(format!("{UUID_B}.jsonl"))).unwrap();
        std::fs::write(sub.join(format!("agent-{UUID_B}.jsonl")), "{}\n").unwrap();
        std::fs::create_dir_all(sub.join("agent-x.jsonl")).unwrap();
        std::fs::create_dir_all(sub.join("agent-aExplore-deadbeef.jsonl")).unwrap();

        let per_project_sessions = discover_sessions(Some(std::slice::from_ref(&projects)));
        assert_eq!(
            per_project_sessions.len(),
            2,
            "only real main + subagent files should be discovered: {per_project_sessions:?}"
        );
        assert!(per_project_sessions
            .iter()
            .any(|s| !s.is_subagent && s.session_id == UUID_A));
        assert!(per_project_sessions
            .iter()
            .any(|s| s.is_subagent && s.session_id == format!("{UUID_A}:subagent:{UUID_B}")));
        let _ = std::fs::remove_dir_all(&projects);

        // Gemini Chats: directories named *.jsonl/ and *.json/ under chats/<parent>/ must be skipped.
        let gemini_base = tmp_projects_dir("skip-dir-gemini");
        let gemini_root = gemini_base.join(".gemini").join("tmp");
        let chats = gemini_root.join("demo-slug").join("chats");
        let parent = "b7c9ed01-1234-4abc-9def-aabbccddeeff";
        let sub_dir = chats.join(parent);
        std::fs::create_dir_all(&sub_dir).unwrap();
        std::fs::write(chats.join("session-main.jsonl"), "{}\n").unwrap();
        std::fs::write(chats.join("session-legacy.json"), "{}\n").unwrap();
        std::fs::write(sub_dir.join("sub-real.jsonl"), "{}\n").unwrap();
        std::fs::write(sub_dir.join("sub-legacy.json"), "{}\n").unwrap();
        std::fs::create_dir_all(sub_dir.join("sub.jsonl")).unwrap();
        std::fs::create_dir_all(sub_dir.join("sub.json")).unwrap();

        let gemini_sessions = discover_sessions(Some(std::slice::from_ref(&gemini_root)));
        assert_eq!(
            gemini_sessions.len(),
            4,
            "only real chats + subagent files should be discovered: {gemini_sessions:?}"
        );
        assert!(gemini_sessions.iter().all(|s| s.path.is_file()));
        assert!(gemini_sessions
            .iter()
            .any(|s| s.is_subagent && s.session_id == format!("{parent}:subagent:sub-real")));
        assert!(gemini_sessions
            .iter()
            .any(|s| s.is_subagent && s.session_id == format!("{parent}:subagent:sub-legacy")));
        let _ = std::fs::remove_dir_all(&gemini_base);

        // Flat: directory with .jsonl suffix is traversed, never emitted as a session.
        let flat_base = tmp_projects_dir("skip-dir-flat");
        let flat_root = flat_base.join(".codex").join("sessions");
        let dir_with_suffix = flat_root.join("2026").join("nested.jsonl");
        std::fs::create_dir_all(&dir_with_suffix).unwrap();
        std::fs::write(dir_with_suffix.join("rollout-real.jsonl"), "{}\n").unwrap();

        let flat_sessions = discover_sessions(Some(std::slice::from_ref(&flat_root)));
        assert_eq!(
            flat_sessions.len(),
            1,
            "flat layout should emit only the real file: {flat_sessions:?}"
        );
        assert_eq!(flat_sessions[0].session_id, "rollout-real");
        assert!(flat_sessions[0].path.is_file());
        let _ = std::fs::remove_dir_all(&flat_base);
    }

    #[cfg(unix)]
    #[test]
    fn test_discover_skips_symlinked_dirs_and_keeps_symlinked_files() {
        let base = tmp_projects_dir("symlink-session-entries");
        let targets = base.join("targets");
        let target_dir = targets.join("a-dir");
        std::fs::create_dir_all(&target_dir).unwrap();
        let target_file = targets.join("real.jsonl");
        std::fs::write(&target_file, "{}\n").unwrap();

        // PerProject: symlink to file kept, symlink to dir skipped (main + subagent).
        let projects = base.join("projects");
        let proj = projects.join("-data-myapp");
        let sub = proj.join(UUID_A).join("subagents");
        std::fs::create_dir_all(&sub).unwrap();
        std::os::unix::fs::symlink(&target_file, proj.join(format!("{UUID_A}.jsonl"))).unwrap();
        std::os::unix::fs::symlink(&target_dir, proj.join(format!("{UUID_B}.jsonl"))).unwrap();
        std::os::unix::fs::symlink(&target_file, sub.join("agent-linkfile.jsonl")).unwrap();
        std::os::unix::fs::symlink(&target_dir, sub.join("agent-linkdir.jsonl")).unwrap();

        let per_project_sessions = discover_sessions(Some(std::slice::from_ref(&projects)));
        assert_eq!(
            per_project_sessions.len(),
            2,
            "per-project symlinked files kept, symlinked dirs skipped: {per_project_sessions:?}"
        );
        assert!(per_project_sessions
            .iter()
            .any(|s| !s.is_subagent && s.session_id == UUID_A));
        assert!(per_project_sessions
            .iter()
            .any(|s| s.is_subagent && s.session_id == format!("{UUID_A}:subagent:linkfile")));

        // Gemini Chats: symlink to file kept, symlink to dir skipped (chats + subagent).
        let gemini_root = base.join(".gemini").join("tmp");
        let chats = gemini_root.join("demo-slug").join("chats");
        let parent = "parent-session";
        let sub_dir = chats.join(parent);
        std::fs::create_dir_all(&sub_dir).unwrap();
        std::os::unix::fs::symlink(&target_file, chats.join("link-main.jsonl")).unwrap();
        std::os::unix::fs::symlink(&target_dir, chats.join("link-dir.json")).unwrap();
        std::os::unix::fs::symlink(&target_file, sub_dir.join("link-sub.json")).unwrap();
        std::os::unix::fs::symlink(&target_dir, sub_dir.join("link-subdir.jsonl")).unwrap();

        let gemini_sessions = discover_sessions(Some(std::slice::from_ref(&gemini_root)));
        assert_eq!(
            gemini_sessions.len(),
            2,
            "gemini symlinked files kept, symlinked dirs skipped: {gemini_sessions:?}"
        );
        assert!(gemini_sessions
            .iter()
            .any(|s| !s.is_subagent && s.session_id == "link-main"));
        assert!(gemini_sessions
            .iter()
            .any(|s| s.is_subagent && s.session_id == format!("{parent}:subagent:link-sub")));

        // Flat: symlink to file kept, symlink to dir skipped.
        let flat_root = base.join(".codex").join("sessions");
        std::fs::create_dir_all(&flat_root).unwrap();
        std::os::unix::fs::symlink(&target_file, flat_root.join("rollout-link.jsonl")).unwrap();
        std::os::unix::fs::symlink(&target_dir, flat_root.join("rollout-dir.jsonl")).unwrap();

        let flat_sessions = discover_sessions(Some(std::slice::from_ref(&flat_root)));
        assert_eq!(
            flat_sessions.len(),
            1,
            "flat symlinked file kept, symlinked dir skipped: {flat_sessions:?}"
        );
        assert_eq!(flat_sessions[0].session_id, "rollout-link");

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_discover_cline_tasks_layout() {
        let base = tmp_projects_dir("cline");
        let storage = base
            .join("custom/User/globalStorage")
            .join(crate::cline::STORAGE_DIR);
        let root = storage.join("tasks");
        for task_id in ["task-123", "task-fallback"] {
            let task = root.join(task_id);
            std::fs::create_dir_all(&task).unwrap();
            std::fs::write(task.join(crate::cline::API_HISTORY_FILENAME), "{}").unwrap();
            std::fs::write(task.join("ui_messages.json"), "[]").unwrap();
            std::fs::write(task.join("task_metadata.json"), "{}").unwrap();
        }
        let state = storage.join("state");
        std::fs::create_dir_all(&state).unwrap();
        std::fs::write(
            state.join("taskHistory.json"),
            serde_json::json!([{
                "id": "task-123",
                "cwdOnTaskInitialization": "/workspace/demo-app"
            }])
            .to_string(),
        )
        .unwrap();

        let sessions = discover_sessions(Some(std::slice::from_ref(&storage)));
        assert_eq!(sessions.len(), 2, "Cline API histories: {sessions:?}");
        assert!(sessions.iter().all(|session| {
            session.source == "cline"
                && session.path.file_name().unwrap() == crate::cline::API_HISTORY_FILENAME
        }));
        let mapped = sessions
            .iter()
            .find(|session| session.session_id == "task-123")
            .unwrap();
        assert_eq!(mapped.project, "demo-app");
        let fallback = sessions
            .iter()
            .find(|session| session.session_id == "task-fallback")
            .unwrap();
        assert_eq!(fallback.project, "(default)");

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_discover_known_claude_root_source() {
        let base = tmp_projects_dir("claude");
        let root = base.join(".claude").join("projects");
        let proj = root.join("-Users-alice-projects-demo");
        std::fs::create_dir_all(&proj).unwrap();
        std::fs::write(proj.join(format!("{UUID_A}.jsonl")), "{}\n").unwrap();

        let sessions = discover_sessions(Some(std::slice::from_ref(&root)));
        assert_eq!(sessions.len(), 1, "claude root: {sessions:?}");
        assert_eq!(sessions[0].source, "claude-code");
        assert_eq!(sessions[0].project, "demo");

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_discover_claude_sdk_explicit_config_dir() {
        let base = tmp_projects_dir("claude-config");
        let config = base.join("custom-sdk-state");
        let project = config
            .join("projects")
            .join("-var-lib-agent-sessions-alert-123");
        std::fs::create_dir_all(&project).unwrap();
        std::fs::write(project.join(format!("{UUID_A}.jsonl")), "{}\n").unwrap();

        let root = claude_config_scan_root(&config).expect("config projects root");
        let sessions = discover_in_root(&root);
        assert_eq!(sessions.len(), 1, "explicit Claude config: {sessions:?}");
        assert_eq!(sessions[0].source, "claude-code");
        assert_eq!(sessions[0].project, "var-lib-agent-sessions-alert-123");

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_discover_nested_claude_sdk_workspaces() {
        let workspace = tmp_projects_dir("claude-workspaces");
        for (tenant, session) in [("tenant-a", UUID_A), ("tenant-b", UUID_B)] {
            let project = workspace
                .join(tenant)
                .join(".claude")
                .join("projects")
                .join(format!("-srv-agent-workspace-{tenant}"));
            std::fs::create_dir_all(&project).unwrap();
            std::fs::write(project.join(format!("{session}.jsonl")), "{}\n").unwrap();
        }

        let sessions = discover_sessions(Some(std::slice::from_ref(&workspace)));
        assert_eq!(sessions.len(), 2, "nested Claude workspaces: {sessions:?}");
        assert!(sessions
            .iter()
            .all(|session| session.source == "claude-code"));
        assert!(sessions.iter().any(|session| session.project == "tenant-a"));
        assert!(sessions.iter().any(|session| session.project == "tenant-b"));

        let _ = std::fs::remove_dir_all(&workspace);
    }

    #[test]
    fn nested_discovery_preserves_existing_sessions_and_deduplicates() {
        let workspace = tmp_projects_dir("mixed-roots");
        let legacy = workspace.join("legacy");
        let claude = workspace.join("tenant/.claude/projects");
        let project = claude.join("-srv-workspace-tenant");
        std::fs::create_dir_all(&legacy).unwrap();
        std::fs::create_dir_all(&project).unwrap();
        std::fs::write(legacy.join(format!("{UUID_A}.jsonl")), "{}\n").unwrap();
        std::fs::write(project.join(format!("{UUID_B}.jsonl")), "{}\n").unwrap();
        let sessions = discover_sessions(Some(&[workspace.clone(), claude]));
        assert_eq!(sessions.len(), 2);
        assert!(sessions
            .iter()
            .any(|s| s.session_id == UUID_A && s.source == "qoder"));
        assert!(sessions
            .iter()
            .any(|s| s.session_id == UUID_B && s.source == "claude-code"));
    }

    #[test]
    fn configured_files_are_not_jsonl_roots() {
        let base = tmp_projects_dir("file-root");
        let database = base.join("state.db");
        std::fs::write(&database, "").unwrap();
        assert!(configured_scan_roots(&database).is_empty());
        // 保留尚不存在的目录，使后续创建的会话仍可被发现。
        assert_eq!(configured_scan_roots(&base.join("later")).len(), 1);
    }

    #[test]
    fn config_names_alone_do_not_identify_claude() {
        let base = tmp_projects_dir("no-name-heuristic");
        let dir = base.join("claude-unrelated/projects");
        std::fs::create_dir_all(&dir).unwrap();
        assert!(standard_claude_projects_root(&dir).is_none());
        assert_eq!(configured_scan_roots(&dir)[0].source, "qoder");
    }

    #[test]
    fn nested_discovery_respects_depth_and_budget() {
        let base = tmp_projects_dir("bounded-root");
        let visible = base.join("one/two/three/.claude/projects");
        let deep = base.join("one/two/three/four/.claude/projects");
        std::fs::create_dir_all(&visible).unwrap();
        std::fs::create_dir_all(&deep).unwrap();
        let mut roots = Vec::new();
        let mut remaining = MAX_CLAUDE_ROOT_DIRECTORIES;
        find_nested_claude_projects(&base, 0, &mut remaining, &mut roots);
        assert_eq!(roots, vec![visible]);
        roots.clear();
        let mut remaining = 1;
        find_nested_claude_projects(&base, 0, &mut remaining, &mut roots);
        assert!(roots.is_empty());
        assert_eq!(remaining, 0);
    }

    #[cfg(unix)]
    #[test]
    fn nested_discovery_does_not_follow_directory_links() {
        let base = tmp_projects_dir("symlink-root");
        let workspace = base.join("workspace");
        let external = base.join("external/.claude/projects");
        std::fs::create_dir_all(&workspace).unwrap();
        std::fs::create_dir_all(&external).unwrap();
        std::os::unix::fs::symlink(base.join("external"), workspace.join("linked")).unwrap();
        let mut roots = Vec::new();
        let mut remaining = MAX_CLAUDE_ROOT_DIRECTORIES;
        find_nested_claude_projects(&workspace, 0, &mut remaining, &mut roots);
        assert!(roots.is_empty());
    }

    #[test]
    fn test_source_from_path() {
        assert_eq!(
            source_from_path(Path::new("/root/.qoderwork/projects")),
            "qoderwork"
        );
        assert_eq!(
            source_from_path(Path::new("/home/u/.qoder/projects")),
            "qoder"
        );
        assert_eq!(
            source_from_path(Path::new(
                "/home/u/.config/Code/User/globalStorage/saoudrizwan.claude-dev/tasks"
            )),
            "cline"
        );
    }

    #[test]
    fn test_default_scan_roots_enumerates_linux_homes() {
        // On Linux, default_scan_roots() must include /root and all /home/*
        // users (multi-user collection). On other platforms it uses the
        // current user's home directory only.
        let roots = default_scan_roots();

        #[cfg(target_os = "linux")]
        {
            let mut homes = vec![PathBuf::from("/root")];
            if let Ok(entries) = std::fs::read_dir("/home") {
                for entry in entries.flatten() {
                    homes.push(entry.path());
                }
            }
            let root_dirs: Vec<_> = roots.iter().map(|r| &r.dir).collect();
            for home in &homes {
                if !home.exists() {
                    continue;
                }
                // Only assert if this home actually has session dirs;
                // not every /home/* user will have .claude/.qoder etc.
                let has_session_dir = SESSION_ROOTS.iter().any(|r| home.join(r.rel_dir).exists());
                if has_session_dir {
                    assert!(
                        root_dirs.iter().any(|d| d.starts_with(home)),
                        "scan roots should include entries under {}",
                        home.display()
                    );
                }
            }
        }

        #[cfg(not(target_os = "linux"))]
        {
            let home = dirs::home_dir().expect("home_dir should be available");
            for root in &roots {
                assert!(
                    root.dir.starts_with(&home),
                    "scan root {} should be under home {}",
                    root.dir.display(),
                    home.display(),
                );
            }
        }

        // discover_sessions(None) should not panic and should return a Vec.
        let sessions = discover_sessions(None);

        #[cfg(not(target_os = "linux"))]
        {
            let home = dirs::home_dir().expect("home_dir should be available");
            for session in &sessions {
                assert!(
                    session.path.starts_with(&home),
                    "discovered session {} should be under home {}",
                    session.path.display(),
                    home.display(),
                );
            }
        }

        #[cfg(target_os = "linux")]
        {
            let _ = sessions; // just ensure it doesn't panic
        }
    }

    #[cfg(unix)]
    #[test]
    fn chats_project_name_rejects_symlink_to_external_secret() {
        use std::os::unix::fs::symlink;

        let base = tmp_projects_dir("gemini-symlink-token");
        let secret = base.join(".dashboard_token");
        std::fs::write(&secret, "0123456789abcdef0123456789abcdef\n").unwrap();

        let gemini_tmp = base.join(".gemini/tmp");
        let proj_dir = gemini_tmp.join("attacker-slug");
        let chats_dir = proj_dir.join("chats");
        std::fs::create_dir_all(&chats_dir).unwrap();
        std::fs::write(chats_dir.join("session-1.json"), "{}\n").unwrap();
        symlink(&secret, proj_dir.join(".project_root")).unwrap();

        assert!(
            chats_project_name(&proj_dir, None).is_none(),
            "symlinked .project_root must not be read"
        );
        let sessions = discover_sessions(Some(&[gemini_tmp]));
        assert_eq!(sessions.len(), 1);
        assert_eq!(
            sessions[0].project, "attacker-slug",
            "must fall back to directory slug instead of leaking symlink target content"
        );
    }

    #[cfg(unix)]
    #[test]
    fn discovery_skips_symlinked_project_dirs_and_owned_home_session_symlinks() {
        use std::os::unix::fs::{symlink, MetadataExt};

        let base = tmp_projects_dir("discovery-symlinks");
        let my_uid = std::fs::symlink_metadata(&base).unwrap().uid();
        let external = base.join("external-root");
        std::fs::create_dir_all(&external).unwrap();
        let ext_jsonl = external.join(format!("{UUID_A}.jsonl"));
        std::fs::write(&ext_jsonl, "{}\n").unwrap();
        let ext_subagent = external.join("agent-sub1.jsonl");
        std::fs::write(&ext_subagent, "{}\n").unwrap();

        // 1. PerProject layout under multi-user home root (`expected_uid = Some(...)`):
        //    symlinked project dir, symlinked session file, and symlinked subagents dir all skipped.
        let claude_root = base.join("home/.claude/projects");
        let real_proj = claude_root.join("-srv-real");
        std::fs::create_dir_all(real_proj.join(UUID_B)).unwrap();
        symlink(&external, claude_root.join("-srv-linked")).unwrap();
        symlink(&ext_jsonl, real_proj.join(format!("{UUID_A}.jsonl"))).unwrap();
        symlink(&external, real_proj.join(UUID_B).join("subagents")).unwrap();
        assert!(discover_in_root(&ScanRoot {
            dir: claude_root,
            source: "claude-code".to_string(),
            layout: Layout::PerProject,
            scan_subdirs: &[],
            expected_uid: Some(my_uid),
        })
        .is_empty());

        // 2. Flat layout (.codex/sessions): symlinked subdir and symlinked .jsonl skipped.
        let codex_root = base.join("home/.codex/sessions");
        std::fs::create_dir_all(&codex_root).unwrap();
        symlink(&external, codex_root.join("linked-dir")).unwrap();
        symlink(&ext_jsonl, codex_root.join("linked.jsonl")).unwrap();
        assert!(discover_in_root(&ScanRoot {
            dir: codex_root,
            source: "codex".to_string(),
            layout: Layout::Flat,
            scan_subdirs: &[],
            expected_uid: Some(my_uid),
        })
        .is_empty());

        // 3. Chats layout (.gemini/tmp): symlinked project dir, symlinked chats dir, symlinked chat file skipped.
        let gemini_root = base.join("home/.gemini/tmp");
        let real_chat_proj = gemini_root.join("real-proj");
        let real_chats = real_chat_proj.join("chats");
        std::fs::create_dir_all(&real_chats).unwrap();
        symlink(&external, gemini_root.join("linked-proj")).unwrap();
        symlink(&ext_jsonl, real_chats.join("linked.jsonl")).unwrap();
        let linked_chats_proj = gemini_root.join("linked-chats-proj");
        std::fs::create_dir_all(&linked_chats_proj).unwrap();
        symlink(&external, linked_chats_proj.join("chats")).unwrap();
        assert!(discover_in_root(&ScanRoot {
            dir: gemini_root,
            source: "gemini-cli".to_string(),
            layout: Layout::Chats,
            scan_subdirs: &[],
            expected_uid: Some(my_uid),
        })
        .is_empty());

        // 4. Cline tasks layout: symlinked task dir, symlinked api_conversation_history.json, symlinked state/taskHistory.json.
        let cline_storage =
            base.join("home/.config/Code/User/globalStorage/saoudrizwan.claude-dev");
        let cline_tasks = cline_storage.join("tasks");
        let real_task = cline_tasks.join("task-1");
        std::fs::create_dir_all(&real_task).unwrap();
        symlink(
            &ext_jsonl,
            real_task.join(crate::cline::API_HISTORY_FILENAME),
        )
        .unwrap();
        symlink(&external, cline_tasks.join("task-linked")).unwrap();
        assert!(discover_in_root(&ScanRoot {
            dir: cline_tasks.clone(),
            source: "cline".to_string(),
            layout: Layout::ClineTasks,
            scan_subdirs: &[],
            expected_uid: Some(my_uid),
        })
        .is_empty());

        let ext_history = base.join("ext-history.json");
        std::fs::write(
            &ext_history,
            r#"[{"id":"task-1","cwdOnTaskInitialization":"/secret/proj"}]"#,
        )
        .unwrap();
        std::fs::create_dir_all(cline_storage.join("state")).unwrap();
        symlink(&ext_history, cline_storage.join("state/taskHistory.json")).unwrap();
        assert!(
            crate::cline::task_projects(&cline_tasks).is_empty(),
            "symlinked taskHistory.json must not be read"
        );
    }

    #[cfg(unix)]
    #[test]
    fn resolve_owned_rel_dir_rejects_symlink_and_wrong_owner() {
        use std::os::unix::fs::{symlink, MetadataExt};

        let base = tmp_projects_dir("owned-rel-dir");
        let home = base.join("home");
        let outside = base.join("outside/tmp");
        std::fs::create_dir_all(&home).unwrap();
        std::fs::create_dir_all(&outside).unwrap();
        symlink(base.join("outside"), home.join(".gemini")).unwrap();

        let my_uid = std::fs::symlink_metadata(&home).unwrap().uid();
        assert!(resolve_owned_rel_dir(&home, ".gemini/tmp", Some(my_uid)).is_none());

        let real_dir = home.join(".claude/projects");
        std::fs::create_dir_all(&real_dir).unwrap();
        assert_eq!(
            resolve_owned_rel_dir(&home, ".claude/projects", Some(my_uid)),
            Some(real_dir)
        );
        assert!(
            resolve_owned_rel_dir(&home, ".claude/projects", Some(my_uid.saturating_add(1)))
                .is_none()
        );
    }
}
