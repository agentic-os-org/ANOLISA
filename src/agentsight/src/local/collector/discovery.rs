//! Cross-platform local agent session file discovery
//!
//! Scans well-known directories on the local machine for agent session files
//! (Claude Code, Qoder, QoderWork, Codex, Cursor, Gemini CLI, Qwen Code and Cline),
//! including whole-document JSON conversations.
//! Uses `dirs::home_dir()` for cross-platform `$HOME` resolution.

use serde::de::{Deserializer, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde::{Deserialize, Serialize};
use std::borrow::Cow;
use std::fmt;
use std::fs;
use std::path::Path;

use agentsight_trajectory_collector::{discovery as trajectory_discovery, qwen};

/// Layout type for session file storage
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Layout {
    /// Sessions stored under per-project subdirectories: <root>/<project>/<file>.jsonl
    PerProject,
    /// Sessions stored flat: <root>/<file>.jsonl
    Flat,
    /// Cline API histories under tasks/<task-id>/.
    ClineTasks,
    /// Qwen Code projects use the collector's chat and sub-agent layout.
    QwenProjects,
}

/// Describes where a particular agent stores its session files
struct SessionSource {
    agent_id: &'static str,
    agent_name: &'static str,
    icon: &'static str,
    dirs: &'static [&'static str],
    layout: Layout,
    /// Subdirectory names to recurse into (e.g. Qoder's "transcript")
    scan_subdirs: &'static [&'static str],
}

/// Well-known session storage locations for supported AI coding agents
static SESSION_SOURCES: &[SessionSource] = &[
    SessionSource {
        agent_id: "claude-code",
        agent_name: "Claude Code",
        icon: "🟣",
        dirs: &[".claude/projects"],
        layout: Layout::PerProject,
        scan_subdirs: &[],
    },
    SessionSource {
        agent_id: "qoder",
        agent_name: "Qoder",
        icon: "🔧",
        dirs: &[".qoder/projects"],
        layout: Layout::PerProject,
        scan_subdirs: &["transcript"],
    },
    SessionSource {
        agent_id: "qoderwork",
        agent_name: "QoderWork",
        icon: "🏗️",
        dirs: &[".qoderwork/projects"],
        layout: Layout::PerProject,
        scan_subdirs: &["transcript"],
    },
    SessionSource {
        agent_id: "codex",
        agent_name: "Codex",
        icon: "🟢",
        dirs: &[".codex/sessions", ".codex/archived_sessions"],
        layout: Layout::Flat,
        scan_subdirs: &[],
    },
    SessionSource {
        agent_id: "cursor",
        agent_name: "Cursor",
        icon: "⚡",
        dirs: &[".cursor/projects"],
        layout: Layout::PerProject,
        scan_subdirs: &[],
    },
    SessionSource {
        agent_id: "gemini-cli",
        agent_name: "Gemini CLI",
        icon: "✨",
        dirs: &[".gemini/tmp"],
        layout: Layout::PerProject,
        scan_subdirs: &["chats"],
    },
    SessionSource {
        agent_id: qwen::SOURCE,
        agent_name: "Qwen Code",
        icon: "",
        dirs: &[trajectory_discovery::QWEN_PROJECTS],
        layout: Layout::QwenProjects,
        scan_subdirs: &[],
    },
    SessionSource {
        agent_id: "cline",
        agent_name: "Cline",
        icon: "",
        dirs: agentsight_trajectory_collector::cline::TASKS_ROOTS,
        layout: Layout::ClineTasks,
        scan_subdirs: &[],
    },
];

/// A discovered local agent session file
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LocalSession {
    pub session_id: String,
    pub agent_id: String,
    pub agent_name: String,
    pub agent_icon: String,
    pub project: String,
    pub message_count: u32,
    pub first_message: String,
    pub file_path: String,
    pub file_size_kb: f64,
    pub modified_ts: u64,
}

/// Response for the local sessions API endpoint
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LocalSessionsResponse {
    pub sessions: Vec<LocalSession>,
    pub total: usize,
    pub scanned_at: u64,
}

/// Discover all local agent session files across all configured agents.
pub fn discover_local_sessions() -> Vec<LocalSession> {
    let home = match dirs::home_dir() {
        Some(h) => h,
        None => return vec![],
    };

    let mut sessions = Vec::new();

    for source in SESSION_SOURCES {
        for rel_dir in source.dirs {
            let dir = if source.layout == Layout::QwenProjects {
                trajectory_discovery::qwen_projects_override().unwrap_or_else(|| home.join(rel_dir))
            } else {
                home.join(rel_dir)
            };
            if !dir.exists() {
                continue;
            }
            scan_source(&dir, source, &mut sessions);
        }
    }

    sessions.sort_by_key(|session| std::cmp::Reverse(session.modified_ts));
    sessions
}

fn scan_source(dir: &Path, source: &SessionSource, sessions: &mut Vec<LocalSession>) {
    match source.layout {
        Layout::PerProject => {
            if let Ok(entries) = fs::read_dir(dir) {
                for entry in entries.flatten() {
                    let path = entry.path();
                    if path.is_dir() {
                        let project = decode_project_dir(&path, dir);
                        scan_project_dir(&path, source, &project, sessions);
                    }
                }
            }
        }
        Layout::Flat => scan_flat_dir(dir, source, "(default)", sessions),
        Layout::ClineTasks => scan_cline_tasks(dir, source, sessions),
        Layout::QwenProjects => {
            for discovered in trajectory_discovery::discover_qwen_projects(dir) {
                if let Some(mut session) =
                    parse_session_file(&discovered.path, source, &discovered.project)
                {
                    session.session_id = discovered.session_id;
                    sessions.push(session);
                }
            }
        }
    }
}

fn scan_cline_tasks(dir: &Path, source: &SessionSource, sessions: &mut Vec<LocalSession>) {
    let projects = agentsight_trajectory_collector::cline::task_projects(dir);
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        if !entry.path().is_dir() {
            continue;
        }
        let path = entry
            .path()
            .join(agentsight_trajectory_collector::cline::API_HISTORY_FILENAME);
        if !path.is_file() {
            continue;
        }
        let Some(task_id) = agentsight_trajectory_collector::cline::task_session_id(&path) else {
            continue;
        };
        let project = projects
            .get(&task_id)
            .map(String::as_str)
            .unwrap_or("(default)");
        if let Some(session) = parse_session_file(&path, source, project) {
            sessions.push(session);
        }
    }
}

/// Walk a flat session root, descending into every subdirectory.
///
/// Codex stores its rollouts under date subdirectories
/// (`sessions/YYYY/MM/DD/rollout-*.jsonl`), so a flat root must be walked
/// recursively — mirroring the trajectory collector's flat scan — or every
/// real Codex session stays invisible to the listing.
fn scan_flat_dir(
    dir: &Path,
    source: &SessionSource,
    project: &str,
    sessions: &mut Vec<LocalSession>,
) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let is_dir = entry.file_type().map(|t| t.is_dir()).unwrap_or(false);
        if is_dir {
            scan_flat_dir(&path, source, project, sessions);
        } else if path.is_file()
            && path.extension().is_some_and(|ext| {
                ext == "jsonl" || (source.agent_id == "gemini-cli" && ext == "json")
            })
            && let Some(session) = parse_session_file(&path, source, project)
        {
            sessions.push(session);
        }
    }
}

fn scan_project_dir(
    dir: &Path,
    source: &SessionSource,
    project: &str,
    sessions: &mut Vec<LocalSession>,
) {
    // Scan JSONL files and Gemini's legacy JSON conversations.
    if let Ok(entries) = fs::read_dir(dir) {
        for entry in entries.flatten() {
            let path = entry.path();
            if path.is_file()
                && path.extension().is_some_and(|ext| {
                    ext == "jsonl" || (source.agent_id == "gemini-cli" && ext == "json")
                })
                && let Some(session) = parse_session_file(&path, source, project)
            {
                sessions.push(session);
            }
        }
    }

    // Recurse into whitelisted subdirectories (e.g. Qoder's "transcript")
    if !source.scan_subdirs.is_empty()
        && let Ok(entries) = fs::read_dir(dir)
    {
        for entry in entries.flatten() {
            let path = entry.path();
            if path.is_dir() {
                let dir_name = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
                if source.scan_subdirs.contains(&dir_name) {
                    scan_project_dir(&path, source, project, sessions);
                }
            }
        }
    }
}

/// Skip files larger than this entirely (50 MB) — too large to parse quickly.
const MAX_FILE_SIZE_BYTES: u64 = 50 * 1024 * 1024;

fn session_id_for_path(path: &Path, source: &SessionSource) -> String {
    if source.agent_id == "cline"
        && let Some(id) = agentsight_trajectory_collector::cline::task_session_id(path)
    {
        return id;
    }
    path.file_stem()
        .and_then(|name| name.to_str())
        .unwrap_or("unknown")
        .to_string()
}

struct LenientString(Option<String>);

struct LenientStringVisitor;

impl<'de> Visitor<'de> for LenientStringVisitor {
    type Value = LenientString;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("any JSON value")
    }

    fn visit_bool<E>(self, _: bool) -> Result<Self::Value, E> {
        Ok(LenientString(None))
    }

    fn visit_i64<E>(self, _: i64) -> Result<Self::Value, E> {
        Ok(LenientString(None))
    }

    fn visit_u64<E>(self, _: u64) -> Result<Self::Value, E> {
        Ok(LenientString(None))
    }

    fn visit_i128<E>(self, _: i128) -> Result<Self::Value, E> {
        Ok(LenientString(None))
    }

    fn visit_u128<E>(self, _: u128) -> Result<Self::Value, E> {
        Ok(LenientString(None))
    }

    fn visit_f64<E>(self, _: f64) -> Result<Self::Value, E> {
        Ok(LenientString(None))
    }

    fn visit_str<E>(self, value: &str) -> Result<Self::Value, E> {
        Ok(LenientString(Some(value.to_owned())))
    }

    fn visit_string<E>(self, value: String) -> Result<Self::Value, E> {
        Ok(LenientString(Some(value)))
    }

    fn visit_none<E>(self) -> Result<Self::Value, E> {
        Ok(LenientString(None))
    }

    fn visit_unit<E>(self) -> Result<Self::Value, E> {
        Ok(LenientString(None))
    }

    fn visit_some<D>(self, deserializer: D) -> Result<Self::Value, D::Error>
    where
        D: Deserializer<'de>,
    {
        deserializer.deserialize_any(self)
    }

    fn visit_seq<A>(self, mut seq: A) -> Result<Self::Value, A::Error>
    where
        A: SeqAccess<'de>,
    {
        while seq.next_element::<IgnoredAny>()?.is_some() {}
        Ok(LenientString(None))
    }

    fn visit_map<A>(self, mut map: A) -> Result<Self::Value, A::Error>
    where
        A: MapAccess<'de>,
    {
        while map.next_entry::<IgnoredAny, IgnoredAny>()?.is_some() {}
        Ok(LenientString(None))
    }
}

impl<'de> Deserialize<'de> for LenientString {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        deserializer.deserialize_any(LenientStringVisitor)
    }
}

#[derive(Default)]
struct PayloadProbe {
    kind: Option<String>,
    role: Option<String>,
    session_id: Option<String>,
    id: Option<String>,
}

fn visit_payload_map<'de, A>(mut map: A) -> Result<PayloadProbe, A::Error>
where
    A: MapAccess<'de>,
{
    let mut payload = PayloadProbe::default();
    while let Some(key) = map.next_key::<Cow<'de, str>>()? {
        match key.as_ref() {
            "type" => payload.kind = map.next_value::<LenientString>()?.0,
            "role" => payload.role = map.next_value::<LenientString>()?.0,
            "session_id" => payload.session_id = map.next_value::<LenientString>()?.0,
            "id" => payload.id = map.next_value::<LenientString>()?.0,
            _ => {
                let _ = map.next_value::<IgnoredAny>()?;
            }
        }
    }
    Ok(payload)
}

struct LenientPayload(Option<PayloadProbe>);

struct LenientPayloadVisitor;

impl<'de> Visitor<'de> for LenientPayloadVisitor {
    type Value = LenientPayload;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("any JSON value")
    }

    fn visit_bool<E>(self, _: bool) -> Result<Self::Value, E> {
        Ok(LenientPayload(None))
    }

    fn visit_i64<E>(self, _: i64) -> Result<Self::Value, E> {
        Ok(LenientPayload(None))
    }

    fn visit_u64<E>(self, _: u64) -> Result<Self::Value, E> {
        Ok(LenientPayload(None))
    }

    fn visit_i128<E>(self, _: i128) -> Result<Self::Value, E> {
        Ok(LenientPayload(None))
    }

    fn visit_u128<E>(self, _: u128) -> Result<Self::Value, E> {
        Ok(LenientPayload(None))
    }

    fn visit_f64<E>(self, _: f64) -> Result<Self::Value, E> {
        Ok(LenientPayload(None))
    }

    fn visit_str<E>(self, _: &str) -> Result<Self::Value, E> {
        Ok(LenientPayload(None))
    }

    fn visit_string<E>(self, _: String) -> Result<Self::Value, E> {
        Ok(LenientPayload(None))
    }

    fn visit_none<E>(self) -> Result<Self::Value, E> {
        Ok(LenientPayload(None))
    }

    fn visit_unit<E>(self) -> Result<Self::Value, E> {
        Ok(LenientPayload(None))
    }

    fn visit_some<D>(self, deserializer: D) -> Result<Self::Value, D::Error>
    where
        D: Deserializer<'de>,
    {
        deserializer.deserialize_any(self)
    }

    fn visit_seq<A>(self, mut seq: A) -> Result<Self::Value, A::Error>
    where
        A: SeqAccess<'de>,
    {
        while seq.next_element::<IgnoredAny>()?.is_some() {}
        Ok(LenientPayload(None))
    }

    fn visit_map<A>(self, map: A) -> Result<Self::Value, A::Error>
    where
        A: MapAccess<'de>,
    {
        visit_payload_map(map).map(|payload| LenientPayload(Some(payload)))
    }
}

impl<'de> Deserialize<'de> for LenientPayload {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        deserializer.deserialize_any(LenientPayloadVisitor)
    }
}

#[derive(Default)]
struct RecordProbe {
    kind: Option<String>,
    session_id: Option<String>,
    payload: Option<PayloadProbe>,
}

struct RecordProbeVisitor;

impl<'de> Visitor<'de> for RecordProbeVisitor {
    type Value = RecordProbe;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("a JSON object record")
    }

    fn visit_map<A>(self, mut map: A) -> Result<Self::Value, A::Error>
    where
        A: MapAccess<'de>,
    {
        let mut record = RecordProbe::default();
        while let Some(key) = map.next_key::<Cow<'de, str>>()? {
            match key.as_ref() {
                "type" => record.kind = map.next_value::<LenientString>()?.0,
                "sessionId" => record.session_id = map.next_value::<LenientString>()?.0,
                "payload" => record.payload = map.next_value::<LenientPayload>()?.0,
                _ => {
                    let _ = map.next_value::<IgnoredAny>()?;
                }
            }
        }
        Ok(record)
    }
}

impl<'de> Deserialize<'de> for RecordProbe {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        deserializer.deserialize_map(RecordProbeVisitor)
    }
}

impl RecordProbe {
    fn is_codex_user_event(&self) -> bool {
        self.kind.as_deref() == Some("event_msg")
            && self.payload.as_ref().and_then(|p| p.kind.as_deref()) == Some("user_message")
    }

    fn message_role(&self, codex: bool, has_user_events: bool) -> Option<&str> {
        match self.kind.as_deref() {
            Some(role @ ("user" | "assistant")) => (!(codex && has_user_events)).then_some(role),
            _ if !codex => None,
            _ if self.is_codex_user_event() => Some("user"),
            Some("response_item") => {
                let payload = self.payload.as_ref()?;
                if payload.kind.as_deref() != Some("message") {
                    return None;
                }
                payload
                    .role
                    .as_deref()
                    .filter(|&r| r == "assistant" || (r == "user" && !has_user_events))
            }
            _ => None,
        }
    }
}

/// Parse a JSONL session file to extract metadata for the session list.
fn parse_session_file(path: &Path, source: &SessionSource, project: &str) -> Option<LocalSession> {
    let metadata = fs::metadata(path).ok()?;
    let file_size_kb = metadata.len() as f64 / 1024.0;
    if file_size_kb < 0.05 {
        return None;
    }

    let modified_ts = metadata
        .modified()
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|d| d.as_secs())
        .unwrap_or(0);

    // Skip very large files — just return basic metadata
    if metadata.len() > MAX_FILE_SIZE_BYTES {
        return Some(LocalSession {
            session_id: session_id_for_path(path, source),
            agent_id: source.agent_id.to_string(),
            agent_name: source.agent_name.to_string(),
            agent_icon: source.icon.to_string(),
            project: project.to_string(),
            message_count: 0,
            first_message: "(file too large to preview)".to_string(),
            file_path: path.to_string_lossy().to_string(),
            file_size_kb,
            modified_ts,
        });
    }

    // Session files are scanned while another process may still be writing
    // them: an agent killed mid-write can leave a partial record whose cut
    // lands inside a multi-byte character, so the file is not valid UTF-8
    // and `read_to_string` would drop the whole session from the listing.
    // Decode lossily instead — the torn tail becomes a malformed line the
    // fast scan simply skips, so only the incomplete record is lost
    // (mirrors the collector crate's torn-tail handling).
    let content = fs::read(path)
        .ok()
        .map(|bytes| String::from_utf8_lossy(&bytes).into_owned())?;

    if matches!(source.agent_id, "gemini-cli" | "cline" | qwen::SOURCE) {
        // Preview the same replayed state as details. Cline conversion needs
        // the path to merge its sibling UI stream.
        let trajectory = if source.agent_id == "cline" {
            super::converter::convert_jsonl_to_atif(path).ok()?
        } else {
            super::converter::convert_jsonl_content_to_atif(&content).ok()?
        };
        let first_message = trajectory
            .steps
            .iter()
            .filter(|step| step.source == agentsight_atif::StepSource::User)
            .map(|step| strip_system_context(&step.message))
            .find(|text| !is_injected_user_text(text))?;
        let session_id = if source.agent_id == "cline" {
            session_id_for_path(path, source)
        } else {
            trajectory
                .session_id
                .filter(|id| !id.is_empty())
                .unwrap_or_else(|| session_id_for_path(path, source))
        };
        let project = if source.agent_id == qwen::SOURCE {
            trajectory
                .extra
                .as_ref()
                .and_then(|extra| extra.get("project"))
                .and_then(serde_json::Value::as_str)
                .unwrap_or(project)
        } else {
            project
        };
        return Some(LocalSession {
            session_id,
            agent_id: source.agent_id.to_string(),
            agent_name: source.agent_name.to_string(),
            agent_icon: source.icon.to_string(),
            project: project.to_string(),
            message_count: trajectory.steps.len().try_into().unwrap_or(u32::MAX),
            first_message: truncate(&first_message, 200),
            file_path: path.to_string_lossy().to_string(),
            file_size_kb,
            modified_ts,
        });
    }

    let content = content.strip_prefix('\u{feff}').unwrap_or(&content);

    let codex = source.agent_id == "codex";
    let records: Vec<(&str, RecordProbe)> = content
        .lines()
        .map(str::trim)
        .filter_map(|line| {
            if !line.starts_with('{') {
                return None;
            }
            serde_json::from_str::<RecordProbe>(line)
                .ok()
                .map(|probe| (line, probe))
        })
        .collect();
    // An authoritative user event can occur after a legacy role=user item.
    let has_user_events = codex && records.iter().any(|(_, probe)| probe.is_codex_user_event());

    let mut meta_session_id = None;
    let mut message_session_id = None;
    let mut message_count = 0;
    let mut first_message = None;
    for (line, probe) in &records {
        if meta_session_id.is_none() {
            meta_session_id = match probe.kind.as_deref() {
                Some("runtime-config") => probe
                    .session_id
                    .as_deref()
                    .filter(|id| !id.is_empty())
                    .map(str::to_owned),
                Some("session_meta") if codex => probe
                    .payload
                    .as_ref()
                    .and_then(|payload| {
                        payload
                            .session_id
                            .as_deref()
                            .filter(|id| !id.is_empty())
                            .or_else(|| payload.id.as_deref().filter(|id| !id.is_empty()))
                    })
                    .map(str::to_owned),
                _ => None,
            };
        }
        if message_session_id.is_none()
            && matches!(probe.kind.as_deref(), Some("user" | "assistant"))
        {
            message_session_id = probe
                .session_id
                .as_deref()
                .filter(|id| !id.is_empty())
                .map(str::to_owned);
        }
        let Some(role) = probe.message_role(codex, has_user_events) else {
            continue;
        };
        message_count += 1;
        if role == "user"
            && first_message.is_none()
            && let Ok(event) = serde_json::from_str::<serde_json::Value>(line)
            && let Some(text) = user_event_text(&event)
        {
            first_message = Some(truncate(&text, 200));
        }
    }
    let first_message = first_message?;
    let session_id = meta_session_id
        .or(message_session_id)
        .unwrap_or_else(|| session_id_for_path(path, source));

    Some(LocalSession {
        session_id,
        agent_id: source.agent_id.to_string(),
        agent_name: source.agent_name.to_string(),
        agent_icon: source.icon.to_string(),
        project: project.to_string(),
        message_count,
        first_message,
        file_path: path.to_string_lossy().to_string(),
        file_size_kb,
        modified_ts,
    })
}

/// Decode an encoded project directory name to a human-readable project name.
///
/// Qoder/Claude Code encode absolute paths into directory names by replacing
/// `/` with `-` and prefixing with `-`:
///   `-Users-john-projects-myapp` → `myapp`
///   `-data-skillopt` → `skillopt`
///   `-Users-john-projects-my-app` → `my-app`
fn decode_project_dir(dir: &Path, _root: &Path) -> String {
    let name = dir.file_name().and_then(|n| n.to_str()).unwrap_or("");

    if !name.starts_with('-') {
        return name.to_string();
    }

    let parts: Vec<&str> = name.split('-').filter(|s| !s.is_empty()).collect();

    if parts.is_empty() {
        return name.to_string();
    }

    // Look for known parent markers and return all segments after the last match
    const MARKERS: &[&str] = &[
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

    let mut last_match_idx: Option<usize> = None;
    for (i, part) in parts[..parts.len().saturating_sub(1)].iter().enumerate() {
        if MARKERS.contains(&part.to_lowercase().as_str()) {
            last_match_idx = Some(i);
        }
    }

    match last_match_idx {
        Some(idx) if idx + 1 < parts.len() => parts[idx + 1..].join("-"),
        _ => parts.join("-"),
    }
}

/// Extract the human-readable text of a user message event, with
/// system-injected context stripped.
///
/// Session schemas reaching the listing: Claude-style `user` events carry
/// `message.content` (a string, or an array whose `text` blocks hold the
/// input), Gemini CLI user records carry top-level `content`, Codex
/// `event_msg`/`user_message` envelopes carry `payload.message`. Legacy
/// Codex role=user response items carry text blocks in `payload.content`.
/// The caller decides whether that fallback is eligible.
fn user_event_text(event: &serde_json::Value) -> Option<String> {
    let event_type = event.get("type").and_then(|v| v.as_str())?;
    match event_type {
        "user" => {
            let content = event
                .pointer("/message/content")
                // Gemini CLI user records carry the content at the top level
                // instead of under `message`.
                .or_else(|| gemini_user_content(event))?;
            match content {
                serde_json::Value::String(s) => {
                    let stripped = strip_system_context(s);
                    (!is_injected_user_text(&stripped)).then_some(stripped)
                }
                serde_json::Value::Array(blocks) => blocks.iter().find_map(|block| {
                    // Claude blocks are `{"type":"text","text":...}` while
                    // Gemini parts are bare `{"text":...}`.
                    if block
                        .get("type")
                        .and_then(|t| t.as_str())
                        .is_some_and(|t| t != "text")
                    {
                        return None;
                    }
                    let text = block.get("text").and_then(|t| t.as_str()).unwrap_or("");
                    let stripped = strip_system_context(text);
                    (!is_injected_user_text(&stripped)).then_some(stripped)
                }),
                _ => None,
            }
        }
        // The header probe already checked the role and envelope before loading the body.
        "response_item" => {
            let content = event.pointer("/payload/content")?;
            let text = match content {
                serde_json::Value::String(text) => text.clone(),
                serde_json::Value::Array(blocks) => blocks
                    .iter()
                    .filter_map(|block| block.get("text").and_then(|v| v.as_str()))
                    .collect::<Vec<_>>()
                    .join("\n"),
                _ => return None,
            };
            let stripped = strip_system_context(&text);
            (!is_injected_user_text(&stripped)).then_some(stripped)
        }
        "event_msg" => event
            .pointer("/payload/message")
            .and_then(|v| v.as_str())
            .map(strip_system_context)
            .filter(|text| !is_injected_user_text(text)),
        _ => None,
    }
}

/// Top-level `content` of a Gemini CLI user record, distinguished from
/// Claude-style events by the record `id` and the missing `message` wrapper.
fn gemini_user_content(event: &serde_json::Value) -> Option<&serde_json::Value> {
    (event.get("id").is_some_and(|v| v.is_string()) && event.get("message").is_none())
        .then(|| event.get("content"))
        .flatten()
}

/// User text the CLI injects on its own (session/hook context) rather than
/// typed by the human; such records must not become the listed first message.
fn is_injected_user_text(text: &str) -> bool {
    text.is_empty() || text.starts_with("<session_context>") || text.starts_with("<hook_context>")
}

// Keep in sync with the trajectory collector's SYSTEM_TAG_PAIRS contract.
const SYSTEM_TAG_PAIRS: &[(&str, &str)] = &[
    ("<system-reminder>", "</system-reminder>"),
    ("<current_notes_content>", "</current_notes_content>"),
    ("<command-message>", "</command-message>"),
    ("<command-name>", "</command-name>"),
    ("<command-args>", "</command-args>"),
    ("<local-command-caveat>", "</local-command-caveat>"),
    ("<local-command-stdout>", "</local-command-stdout>"),
    ("<local-command-stderr>", "</local-command-stderr>"),
];

/// Strip injected context while dropping lines that contain nothing else.
///
/// Scans left-to-right by earliest opening tag so an unclosed mention of an
/// earlier tag inside another closed block does not truncate the outer
/// closing tag and following user text.
fn strip_system_context(text: &str) -> String {
    let mut result = String::with_capacity(text.len());
    let mut active_close: Option<&'static str> = None;

    for line in text.lines() {
        let mut rest = line;
        let mut kept = String::new();
        let mut saw_block = active_close.is_some();

        while !rest.is_empty() {
            if let Some(close) = active_close {
                saw_block = true;
                if let Some(idx) = rest.find(close) {
                    active_close = None;
                    rest = &rest[idx + close.len()..];
                } else {
                    break;
                }
            } else if let Some((idx, open, close)) = SYSTEM_TAG_PAIRS
                .iter()
                .filter_map(|&(open, close)| rest.find(open).map(|idx| (idx, open, close)))
                .min_by_key(|&(idx, _, _)| idx)
            {
                kept.push_str(&rest[..idx]);
                saw_block = true;
                active_close = Some(close);
                rest = &rest[idx + open.len()..];
            } else {
                kept.push_str(rest);
                break;
            }
        }

        if saw_block && kept.is_empty() {
            continue;
        }
        if !result.is_empty() {
            result.push('\n');
        }
        result.push_str(&kept);
    }

    result.trim().to_string()
}

/// UTF-8 safe string truncation
fn truncate(s: &str, max_chars: usize) -> String {
    s.chars().take(max_chars).collect::<String>()
}

#[cfg(test)]
mod tests {
    fn discover_test_sessions(home: &std::path::Path) -> Vec<super::LocalSession> {
        let mut sessions = Vec::new();
        for source in super::SESSION_SOURCES {
            for relative in source.dirs {
                super::scan_source(&home.join(relative), source, &mut sessions);
            }
        }
        sessions
    }

    use super::*;

    #[test]
    fn qwen_code_preview_uses_the_active_branch_and_working_directory() {
        let home = tempfile::tempdir().unwrap();
        let chats = home.path().join(".qwen/projects/-work-docs-demo/chats");
        fs::create_dir_all(&chats).unwrap();
        fs::write(chats.join("session.jsonl"), concat!(
            "{\"uuid\":\"old\",\"parentUuid\":null,\"sessionId\":\"session\",\"type\":\"user\",\"message\":{\"parts\":[{\"text\":\"abandoned request\"}]}}\n",
            "{\"uuid\":\"new\",\"parentUuid\":null,\"sessionId\":\"session\",\"type\":\"user\",\"cwd\":\"/work/docs+demo\",\"message\":{\"parts\":[{\"text\":\"active request\"}]}}\n",
            "{\"uuid\":\"reply\",\"parentUuid\":\"new\",\"sessionId\":\"session\",\"type\":\"assistant\",\"message\":{\"parts\":[{\"text\":\"active reply\"}]}}\n",
        )).unwrap();

        let sessions = discover_test_sessions(home.path());
        assert_eq!(sessions.len(), 1);
        assert_eq!(sessions[0].session_id, "session");
        assert_eq!(sessions[0].agent_id, "qwen-code");
        assert_eq!(sessions[0].project, "docs+demo");
        assert_eq!(sessions[0].first_message, "active request");
        assert_eq!(sessions[0].message_count, 2);
    }

    #[test]
    fn test_decode_project_dir_with_markers() {
        let path = Path::new("-Users-alice-projects-myapp");
        let root = Path::new("/home/alice/.qoder/projects");
        assert_eq!(decode_project_dir(path, root), "myapp");
    }

    #[test]
    fn test_decode_project_dir_no_marker() {
        let path = Path::new("-data-skillopt");
        let root = Path::new("/root/.qoder/projects");
        assert_eq!(decode_project_dir(path, root), "data-skillopt");
    }

    #[test]
    fn test_decode_project_dir_hyphenated_name() {
        let path = Path::new("-Users-alice-projects-my-app");
        let root = Path::new("/home/alice/.qoder/projects");
        assert_eq!(decode_project_dir(path, root), "my-app");
    }

    #[test]
    fn test_decode_project_dir_empty_parts() {
        let path = Path::new("simple");
        let root = Path::new("/root");
        assert_eq!(decode_project_dir(path, root), "simple");
    }

    #[test]
    fn test_decode_project_dir_marker_named_project() {
        let root = Path::new("/root/.qoder/projects");
        assert_eq!(
            decode_project_dir(Path::new("-Users-alice-projects-dev"), root),
            "dev"
        );
        assert_eq!(
            decode_project_dir(Path::new("-Users-alice-projects-my-dev"), root),
            "my-dev"
        );
        assert_eq!(
            decode_project_dir(Path::new("-Users-alice-work-projects"), root),
            "projects"
        );
        assert_eq!(
            decode_project_dir(Path::new("-Users-alice-src"), root),
            "Users-alice-src"
        );
        assert_eq!(decode_project_dir(Path::new("-dev"), root), "dev");
    }

    #[test]
    fn test_strip_system_context_with_reminder() {
        let text = "hello\n<system-reminder>\nsecret\n</system-reminder>\nworld";
        assert_eq!(strip_system_context(text), "hello\nworld");
    }

    #[test]
    fn test_strip_system_context_without_reminder() {
        assert_eq!(strip_system_context("hello world"), "hello world");
    }

    #[test]
    fn test_strip_system_context_multiline_reminder() {
        let text = "before\n<system-reminder>\nline1\nline2\n</system-reminder>\nafter";
        assert_eq!(strip_system_context(text), "before\nafter");
    }

    #[test]
    fn test_strip_system_context_inline_reminder_keeps_later_lines() {
        // A reminder can open and close on the same line. The closing tag
        // must end the block, not leave the rest of the message stripped.
        let text = "real question\n<system-reminder>ignore me</system-reminder>\nfollow-up detail";
        assert_eq!(
            strip_system_context(text),
            "real question\nfollow-up detail"
        );

        assert_eq!(
            strip_system_context("<system-reminder>note</system-reminder>after"),
            "after"
        );
    }

    #[test]
    fn test_strip_system_context_all_injected_tag_pairs() {
        let transcripts = [
            "<system-reminder>injected</system-reminder>",
            "<current_notes_content>injected</current_notes_content>",
            "<command-message>injected</command-message>",
            "<command-name>injected</command-name>",
            "<command-args>injected</command-args>",
            "<local-command-caveat>injected</local-command-caveat>",
            "<local-command-stdout>injected</local-command-stdout>",
            "<local-command-stderr>injected</local-command-stderr>",
        ];
        for transcript in transcripts {
            assert_eq!(
                strip_system_context(transcript),
                "",
                "{transcript} must not count as human text"
            );
        }
    }

    #[test]
    fn test_strip_system_context_nested_unclosed_tag_preserves_following_user_text() {
        let stdout = "<local-command-stdout>Hint: ignore <system-reminder> tags</local-command-stdout>\nExplain the output";
        assert_eq!(strip_system_context(stdout), "Explain the output");

        let multiline = "<local-command-stdout>\nHint: ignore <system-reminder> tags\n</local-command-stdout>\nExplain the output";
        assert_eq!(strip_system_context(multiline), "Explain the output");

        let notes = "<current_notes_content>Example <system-reminder> header</current_notes_content>\nRefactor trace.rs";
        assert_eq!(strip_system_context(notes), "Refactor trace.rs");

        let unclosed =
            "keep\n<command-name>unclosed\n<system-reminder>closed</system-reminder>\nlater";
        assert_eq!(strip_system_context(unclosed), "keep");

        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("nested-tag.jsonl");
        let record = serde_json::json!({
            "type": "user",
            "sessionId": "sess-nested",
            "message": {"role": "user", "content": stdout}
        });
        fs::write(&path, format!("{record}\n")).unwrap();
        let session = parse_session_file(&path, &SESSION_SOURCES[0], "test")
            .expect("following user text keeps session listed");
        assert_eq!(session.first_message, "Explain the output");
    }

    #[test]
    fn test_strip_system_context_and_truncate_utf8_boundaries() {
        let mixed = "前缀🚀<local-command-stdout>中文提示 <system-reminder> 标记</local-command-stdout>后缀✨\n继续说明";
        assert_eq!(strip_system_context(mixed), "前缀🚀后缀✨\n继续说明");

        let unclosed_utf8 = "保留中文🎯<system-reminder>未闭合";
        assert_eq!(strip_system_context(unclosed_utf8), "保留中文🎯");

        let long_body = format!("{}{}", "路径/".repeat(27), "正文🎉".repeat(80));
        let wrapped = format!(
            "<local-command-stdout>提示 <system-reminder> 标记</local-command-stdout>\n{long_body}"
        );
        let stripped = strip_system_context(&wrapped);
        assert_eq!(stripped, long_body);
        let preview = truncate(&stripped, 200);
        assert_eq!(preview.chars().count(), 200);
        assert!(stripped.starts_with(&preview));
    }

    #[test]
    fn test_truncate_short() {
        assert_eq!(truncate("hello", 10), "hello");
    }

    #[test]
    fn test_truncate_exact() {
        assert_eq!(truncate("hello", 5), "hello");
    }

    #[test]
    fn test_truncate_long() {
        assert_eq!(truncate("hello world", 5), "hello");
    }

    #[test]
    fn test_truncate_unicode() {
        assert_eq!(truncate("你好世界测试", 4), "你好世界");
    }

    #[test]
    fn test_discover_local_sessions_with_temp_claude() {
        let home = std::env::temp_dir().join("agentsight_disc_test_home");
        let claude_dir = home.join(".claude/projects/-test-projects-demo");
        std::fs::create_dir_all(&claude_dir).unwrap();
        let session_file = claude_dir.join("abc123.jsonl");
        std::fs::write(
            &session_file,
            r#"{"type":"user","message":{"content":[{"type":"text","text":"hello world"}]}}"#,
        )
        .unwrap();

        let sessions = discover_test_sessions(&home);
        assert!(sessions.iter().any(|s| s.session_id == "abc123"));
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn test_discover_local_sessions_with_codex_flat() {
        let home = std::env::temp_dir().join("agentsight_disc_codex_home");
        let codex_dir = home.join(".codex/sessions");
        std::fs::create_dir_all(&codex_dir).unwrap();
        let session_file = codex_dir.join("rollout-xyz.jsonl");
        std::fs::write(
            &session_file,
            r#"{"type":"user","message":{"content":[{"type":"text","text":"codex session"}]}}"#,
        )
        .unwrap();

        let sessions = discover_test_sessions(&home);
        assert!(sessions.iter().any(|s| s.agent_id == "codex"));
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn test_discover_local_sessions_with_gemini_chats() {
        let home = std::env::temp_dir().join("agentsight_disc_gemini_home");
        let project = home.join(".gemini/tmp/demo-slug");
        let chats = project.join("chats");
        std::fs::create_dir_all(&chats).unwrap();
        std::fs::write(project.join(".project_root"), "/home/u/demo-app\n").unwrap();
        let session_file = chats.join("session-2026-08-03T10-00-ab12cd34.jsonl");
        std::fs::write(
            &session_file,
            concat!(
                "{\"sessionId\":\"s-g1\",\"projectHash\":\"h\",\"startTime\":\"2026-08-03T10:00:00.000Z\"}\n",
                "{\"id\":\"m1\",\"timestamp\":\"2026-08-03T10:00:01.000Z\",\"type\":\"user\",\"content\":\"review the auth flow\"}\n",
                "{\"id\":\"m2\",\"timestamp\":\"2026-08-03T10:00:02.000Z\",\"type\":\"gemini\",\"content\":\"on it\"}\n",
            ),
        )
        .unwrap();

        let sessions = discover_test_sessions(&home);
        let session = sessions
            .iter()
            .find(|s| s.agent_id == "gemini-cli")
            .expect("gemini session must be listed");
        assert_eq!(session.session_id, "s-g1");
        assert_eq!(session.agent_name, "Gemini CLI");
        assert_eq!(session.first_message, "review the auth flow");
        // One user record plus one gemini record.
        assert_eq!(session.message_count, 2);
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn gemini_listing_skips_injected_session_context() {
        // The CLI logs an injected `<session_context>` user record before the
        // first human turn; the listing must preview the real question instead.
        let home = std::env::temp_dir().join("agentsight_disc_gemini_ctx_home");
        let chats = home.join(".gemini/tmp/demo-slug/chats");
        std::fs::create_dir_all(&chats).unwrap();
        std::fs::write(
            chats.join("session-2026-08-03T11-00-ab12cd34.jsonl"),
            concat!(
                "{\"sessionId\":\"s-g2\",\"projectHash\":\"h\"}\n",
                "{\"id\":\"c1\",\"timestamp\":\"2026-08-03T11:00:00.000Z\",\"type\":\"user\",\"content\":\"<session_context>workspace mounted</session_context>\"}\n",
                "{\"id\":\"u1\",\"timestamp\":\"2026-08-03T11:00:01.000Z\",\"type\":\"user\",\"content\":\"real question\"}\n",
            ),
        )
        .unwrap();

        let sessions = discover_test_sessions(&home);
        let session = sessions
            .iter()
            .find(|s| s.agent_id == "gemini-cli")
            .expect("the real user turn must keep the session listed");
        assert_eq!(session.first_message, "real question");
        assert_eq!(session.message_count, 1);
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn parse_session_file_keeps_a_torn_utf8_tail() {
        let dir = std::env::temp_dir().join("agentsight_disc_torn_home");
        let proj = dir.join(".qoder/projects/-data-myapp");
        std::fs::create_dir_all(&proj).unwrap();
        let session_file = proj.join("be0aa488-4e56-4604-bdf0-e12cc387392d.jsonl");
        let mut bytes = br#"{"type":"user","message":{"content":[{"type":"text","text":"fix the login bug"}]}}"#
            .to_vec();
        bytes.push(b'\n');
        // An agent killed mid-write leaves a partial record whose cut lands
        // in the middle of a multi-byte character.
        bytes.extend_from_slice(b"{\"type\":\"assistant\",\"message\":{\"content\":\"\xe4\xb8");
        std::fs::write(&session_file, bytes).unwrap();

        let source = SESSION_SOURCES
            .iter()
            .find(|s| s.agent_id == "qoder")
            .expect("qoder source registered");
        let session = parse_session_file(&session_file, source, "data-myapp");
        let session =
            session.expect("complete records before the torn tail must still list the session");
        assert_eq!(session.first_message, "fix the login bug");

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_parse_session_file_skips_tiny() {
        let tmp = std::env::temp_dir().join("agentsight_tiny_test.jsonl");
        std::fs::write(&tmp, "").unwrap();
        let source = &SESSION_SOURCES[0];
        let result = parse_session_file(&tmp, source, "test");
        assert!(result.is_none());
        let _ = std::fs::remove_file(&tmp);
    }

    #[test]
    fn test_parse_session_file_no_user_message() {
        let tmp = std::env::temp_dir().join("agentsight_nouser_test.jsonl");
        std::fs::write(&tmp, r#"{"type":"assistant","message":{"content":"hi"}}"#).unwrap();
        let source = &SESSION_SOURCES[0];
        let result = parse_session_file(&tmp, source, "test");
        assert!(result.is_none());
        let _ = std::fs::remove_file(&tmp);
    }

    #[test]
    fn test_parse_session_file_with_user_message() {
        let tmp = std::env::temp_dir().join("agentsight_user_test.jsonl");
        std::fs::write(
            &tmp,
            r#"{"type":"user","sessionId":"sess-123","message":{"content":[{"type":"text","text":"hello there"}]}}"#,
        )
        .unwrap();
        let source = &SESSION_SOURCES[0];
        let result = parse_session_file(&tmp, source, "test");
        let session = result.unwrap();
        assert_eq!(session.session_id, "sess-123");
        assert_eq!(session.first_message, "hello there");
        assert_eq!(session.message_count, 1);
        let _ = std::fs::remove_file(&tmp);
    }

    #[test]
    fn parse_session_file_excludes_command_only_transcripts() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("command-only.jsonl");
        fs::write(
            &path,
            concat!(
                "{\"type\":\"user\",\"sessionId\":\"sess-cmd\",\"message\":{\"role\":\"user\",\"content\":\"<command-message>clear</command-message><command-args></command-args>\"}}\n",
                "{\"type\":\"assistant\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"text\",\"text\":\"Cleared.\"}]}}\n",
            ),
        )
        .unwrap();

        assert!(parse_session_file(&path, &SESSION_SOURCES[0], "test").is_none());
    }

    #[test]
    fn parse_session_file_strips_command_transcripts_from_previews() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("mixed-command.jsonl");
        fs::write(
            &path,
            r#"{"type":"user","sessionId":"sess-mix","message":{"role":"user","content":"<command-message>compact</command-message>please summarize<local-command-stdout>done</local-command-stdout>"}}"#,
        )
        .unwrap();

        let session = parse_session_file(&path, &SESSION_SOURCES[0], "test")
            .expect("genuine text keeps the session listed");
        assert_eq!(session.first_message, "please summarize");
    }

    #[test]
    fn local_bom_scan_keeps_the_only_human_message() {
        let dir = tempfile::tempdir().unwrap();
        let project = dir.path().join("-test-projects-demo");
        fs::create_dir(&project).unwrap();
        let path = project.join("marked-session.jsonl");
        let content = concat!(
            "{\"type\":\"user\",\"sessionId\":\"marked-session\",\"message\":{\"content\":\"left\u{feff}right\"}}\n",
            "{\"type\":\"assistant\",\"message\":{\"content\":[{\"type\":\"text\",\"text\":\"done\"}]}}\n",
        );
        let source = &SESSION_SOURCES[0];
        for prefix in ["", "\u{feff}"] {
            fs::write(&path, format!("{prefix}{content}")).unwrap();
            let mut sessions = Vec::new();
            scan_source(dir.path(), source, &mut sessions);
            assert_eq!(
                sessions.len(),
                1,
                "a marked first user must still be listed"
            );
            let session = &sessions[0];
            assert_eq!(session.session_id, "marked-session");
            assert_eq!(session.first_message, "left\u{feff}right");
            assert_eq!(session.message_count, 2);
            assert_eq!(session.project, "demo");
        }
        for prefix in ["\u{feff}\u{feff}", "\n\u{feff}"] {
            fs::write(&path, format!("{prefix}{content}")).unwrap();
            assert!(parse_session_file(&path, source, "demo").is_none());
        }
    }

    #[test]
    fn local_bom_codex_listing_matches_detail_identity() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("rollout-file-stem.jsonl");
        let content = [codex_meta(), codex_response_user("inspect the project")]
            .iter()
            .map(|event| format!("{event}\n"))
            .collect::<String>();
        for prefix in ["", "\u{feff}"] {
            fs::write(&path, format!("{prefix}{content}")).unwrap();
            let preview = parse_session_file(&path, codex_source(), "demo").unwrap();
            let detail = crate::local::collector::converter::convert_jsonl_to_atif(&path).unwrap();
            assert_eq!(preview.session_id, "legacy-id");
            assert_eq!(Some(preview.session_id), detail.session_id);
            assert_eq!(preview.first_message, "inspect the project");
            assert_eq!(preview.message_count, 1);
        }
        fs::write(&path, format!("\u{feff}\u{feff}{content}")).unwrap();
        let preview = parse_session_file(&path, codex_source(), "demo").unwrap();
        let detail = crate::local::collector::converter::convert_jsonl_to_atif(&path).unwrap();
        assert_eq!(preview.session_id, "rollout-file-stem");
        assert_eq!(detail.session_id, None);
    }

    #[test]
    fn test_parse_session_file_strips_system_reminder() {
        let tmp = std::env::temp_dir().join("agentsight_reminder_test.jsonl");
        std::fs::write(
            &tmp,
            r#"{"type":"user","message":{"content":[{"type":"text","text":"real question\n<system-reminder>\nignore this\n</system-reminder>"}]}}"#,
        )
        .unwrap();
        let source = &SESSION_SOURCES[0];
        let result = parse_session_file(&tmp, source, "test");
        let session = result.unwrap();
        assert!(!session.first_message.contains("system-reminder"));
        assert!(!session.first_message.contains("ignore this"));
        let _ = std::fs::remove_file(&tmp);
    }

    #[test]
    fn test_scan_source_flat_layout() {
        let tmp = std::env::temp_dir().join("agentsight_flat_scan_test");
        std::fs::create_dir_all(&tmp).unwrap();
        std::fs::write(
            tmp.join("session1.jsonl"),
            r#"{"type":"user","message":{"content":[{"type":"text","text":"hi"}]}}"#,
        )
        .unwrap();
        let source = &SESSION_SOURCES[3]; // codex, Flat
        let mut sessions = Vec::new();
        scan_source(&tmp, source, &mut sessions);
        assert_eq!(sessions.len(), 1);
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn test_scan_source_per_project_layout() {
        let tmp = std::env::temp_dir().join("agentsight_pp_scan_test");
        let proj = tmp.join("-Users-test-projects-app");
        std::fs::create_dir_all(&proj).unwrap();
        std::fs::write(
            proj.join("s1.jsonl"),
            r#"{"type":"user","message":{"content":[{"type":"text","text":"hi"}]}}"#,
        )
        .unwrap();
        let source = &SESSION_SOURCES[0]; // claude-code, PerProject
        let mut sessions = Vec::new();
        scan_source(&tmp, source, &mut sessions);
        assert_eq!(sessions.len(), 1);
        assert_eq!(sessions[0].project, "app");
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn test_scan_project_dir_with_transcript_subdir() {
        let tmp = std::env::temp_dir().join("agentsight_transcript_test");
        let transcript = tmp.join("transcript");
        std::fs::create_dir_all(&transcript).unwrap();
        std::fs::write(
            transcript.join("s1.jsonl"),
            r#"{"type":"user","message":{"content":[{"type":"text","text":"hi"}]}}"#,
        )
        .unwrap();
        let source = &SESSION_SOURCES[1]; // qoder, scan_subdirs: ["transcript"]
        let mut sessions = Vec::new();
        scan_project_dir(&tmp, source, "test", &mut sessions);
        assert_eq!(sessions.len(), 1);
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn test_discover_local_sessions_no_home() {
        let dir = tempfile::tempdir().unwrap();
        let sessions = discover_test_sessions(&dir.path().join("missing"));
        assert!(sessions.is_empty());
    }

    /// A realistic Codex rollout: envelopes under `.codex/sessions/YYYY/MM/DD/`.
    const CODEX_ROLLOUT: &str = concat!(
        "{\"timestamp\":\"2026-08-03T09:56:48.054Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"019fc70d-ebc4-77f2-9a5c-937b8ff496c5\",\"cwd\":\"/Users/u/vscode/sysom-dev\",\"cli_version\":\"0.146.0\",\"model_provider\":\"openai\"}}\n",
        "{\"timestamp\":\"2026-08-03T09:56:52.360Z\",\"type\":\"turn_context\",\"payload\":{\"turn_id\":\"t-1\",\"cwd\":\"/Users/u/vscode/sysom-dev\",\"model\":\"gpt-5.6-sol\",\"effort\":\"medium\"}}\n",
        "{\"timestamp\":\"2026-08-03T09:56:52.374Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"会话记录存在哪个文件里面\"}}\n",
        "{\"timestamp\":\"2026-08-03T09:56:58.000Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"id\":\"ctc_1\",\"call_id\":\"call_1\",\"name\":\"exec\",\"input\":\"{\\\"cmd\\\":\\\"ls ~/.codex\\\"}\"}}\n",
        "{\"timestamp\":\"2026-08-03T09:56:59.000Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call_output\",\"call_id\":\"call_1\",\"output\":\"sessions\\n\"}}\n",
        "{\"timestamp\":\"2026-08-03T09:57:00.153Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"记录在 ~/.codex/sessions 下\"}]}}\n",
    );

    fn codex_source() -> &'static SessionSource {
        SESSION_SOURCES
            .iter()
            .find(|s| s.agent_id == "codex")
            .expect("codex source registered")
    }

    fn codex_preview(records: &[serde_json::Value]) -> Option<LocalSession> {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("rollout-file-stem.jsonl");
        let content = records.iter().map(|e| format!("{e}\n")).collect::<String>();
        fs::write(&path, content).unwrap();
        parse_session_file(&path, codex_source(), "synthetic")
    }

    fn codex_meta() -> serde_json::Value {
        serde_json::json!({"type":"session_meta","payload":{"id":"legacy-id"}})
    }

    fn codex_response_user(text: &str) -> serde_json::Value {
        serde_json::json!({"type":"response_item","payload":{
            "type":"message","role":"user",
            "content":[{"type":"input_text","text":text}]
        }})
    }

    fn codex_user_event(text: &str) -> serde_json::Value {
        serde_json::json!({"type":"event_msg","payload":{
            "type":"user_message","message":text
        }})
    }

    #[test]
    fn discovery_reads_json_headers_across_whitespace_and_escapes() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("fallback.jsonl");
        let claude = [
            r#"{"type":"user","sessionId":"session","message":{"content":"question"}}"#,
            r#"{"type":"assistant","message":{"content":"answer"}}"#,
        ];
        let codex = [
            r#"{"type":"session_meta","payload":{"session_id":"session"}}"#,
            r#"{"type":"response_item","payload":{"type":"message","role":"user","content":"context"}}"#,
            r#"{"type":"event_msg","payload":{"type":"user_message","message":"question"}}"#,
            r#"{"type":"response_item","payload":{"type":"message","role":"assistant","content":"answer"}}"#,
        ];
        for (source, records) in [
            (&SESSION_SOURCES[0], claude.as_slice()),
            (codex_source(), codex.as_slice()),
        ] {
            for (case, separator, padding) in [
                ("compact", ":", ""),
                ("space-before-colon", " : ", ""),
                ("tab-separated", "\t:\t", ""),
                ("padded", "   :    ", "  "),
                ("escaped", ":", ""),
            ] {
                let mut content = records
                    .iter()
                    .map(|record| format!("{padding}{}{padding}\n", record.replace(':', separator)))
                    .collect::<String>();
                if case == "escaped" {
                    content = content
                        .replace("type", r"t\u0079pe")
                        .replace("user", r"us\u0065r")
                        .replace("session", r"sess\u0069on");
                }
                fs::write(&path, content).unwrap();
                let session = parse_session_file(&path, source, "test")
                    .unwrap_or_else(|| panic!("missing {} session for {case}", source.agent_id));
                let detail = crate::local::collector::converter::convert_jsonl_to_atif(&path)
                    .unwrap_or_else(|err| {
                        panic!(
                            "detail conversion failed for {} {case}: {err}",
                            source.agent_id
                        )
                    });
                assert_eq!(session.session_id, "session", "{case}");
                assert_eq!(detail.session_id.as_deref(), Some("session"), "{case}");
                assert_eq!(session.first_message, "question", "{case}");
                assert_eq!(session.message_count, 2, "{case}");
                assert_eq!(detail.steps.len(), 2, "{case}");
                assert_eq!(detail.steps[0].message, "question", "{case}");
            }
        }
    }

    #[test]
    fn discovery_ignores_quoted_messages_and_nested_tool_output() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("session.jsonl");
        let content = [
            r#"{"type":"user","message":{"content":"question"}}"#,
            r#"{"type":"system","text":"{\"type\":\"assistant\",\"role\":\"assistant\"}"}"#,
            r#"{"type":"tool_result","result":{"type":"assistant","role":"assistant"}}"#,
            r#"{"type":"response_item","payload":{"type":"function_call_output","role":"assistant","output":"done"}}"#,
        ]
        .join("\n");
        fs::write(&path, &content).unwrap();
        for source in [&SESSION_SOURCES[0], codex_source()] {
            assert_eq!(
                parse_session_file(&path, source, "test")
                    .unwrap()
                    .message_count,
                1
            );
        }
        let foreign = r#"{"type":"response_item","payload":{"type":"message","role":"assistant"}}"#;
        fs::write(&path, format!("{content}\n{foreign}")).unwrap();
        assert_eq!(
            parse_session_file(&path, &SESSION_SOURCES[0], "test")
                .unwrap()
                .message_count,
            1
        );
    }

    #[test]
    fn codex_messages_skip_injected_preview_text() {
        let records = [
            codex_meta(),
            codex_response_user("<hook_context>injected</hook_context>"),
            codex_response_user("legacy question"),
            serde_json::json!({
                "type": "response_item",
                "payload": {"type": "message", "role": "assistant", "content": "answer"}
            }),
        ];
        let session = codex_preview(&records).unwrap();
        let content = records.iter().map(|e| format!("{e}\n")).collect::<String>();
        let detail =
            crate::local::collector::converter::convert_jsonl_content_to_atif(&content).unwrap();
        assert_eq!(session.first_message, "legacy question");
        assert_eq!(session.message_count, 3);
        assert_eq!(detail.steps.len(), 3);
        assert_eq!(detail.steps[1].message, "legacy question");
        assert_eq!(detail.steps[2].message, "answer");
        assert!(
            codex_preview(&[
                serde_json::json!({"role":"user","content":"unsupported top-level role"}),
                serde_json::json!({"type":"message","role":"user","content":"unsupported"}),
            ])
            .is_none()
        );
        assert!(codex_preview(&[codex_user_event("<session_context>injected")]).is_none());
    }

    #[test]
    fn discovery_tolerates_mistyped_optional_fields_and_duplicate_keys() {
        let dir = tempfile::tempdir().unwrap();
        let claude_path = dir.path().join("mistyped.jsonl");
        fs::write(
            &claude_path,
            concat!(
                r#"{"type":"user","sessionId":123,"payload":"raw","message":{"content":"mistyped id"}}"#,
                "\n",
                r#"{"type":"assistant","payload":[],"message":{"content":"second"}}"#,
                "\n",
            ),
        )
        .unwrap();
        let mistyped = parse_session_file(&claude_path, &SESSION_SOURCES[0], "test").unwrap();
        assert_eq!(mistyped.session_id, "mistyped");
        assert_eq!(mistyped.first_message, "mistyped id");
        assert_eq!(mistyped.message_count, 2);

        let dup_path = dir.path().join("duplicate-keys.jsonl");
        fs::write(
            &dup_path,
            r#"{"type":"user","sessionId":"old","sessionId":"new","message":{"content":"dup question"}}"#,
        )
        .unwrap();
        let dup = parse_session_file(&dup_path, &SESSION_SOURCES[0], "test").unwrap();
        assert_eq!(dup.session_id, "new");
        assert_eq!(dup.first_message, "dup question");

        let overwritten_non_str = dir.path().join("dup-non-string.jsonl");
        fs::write(
            &overwritten_non_str,
            r#"{"type":"user","sessionId":"old","sessionId":123,"message":{"content":"overwritten"}}"#,
        )
        .unwrap();
        let overwritten =
            parse_session_file(&overwritten_non_str, &SESSION_SOURCES[0], "test").unwrap();
        assert_eq!(overwritten.session_id, "dup-non-string");

        let array_payload = [
            codex_meta(),
            serde_json::json!({"type":"event_msg","payload":["user_message", null, null, null]}),
            codex_response_user("legacy ok"),
        ];
        let legacy = codex_preview(&array_payload).unwrap();
        assert_eq!(legacy.session_id, "legacy-id");
        assert_eq!(legacy.first_message, "legacy ok");
        assert_eq!(legacy.message_count, 1);
    }

    #[test]
    fn discovery_session_id_prefers_authoritative_metadata_over_tool_or_message_ids() {
        let codex_records = [
            serde_json::json!({
                "type": "response_item",
                "payload": {"type": "function_call_output", "session_id": "foreign-tool-id", "output": "ok"}
            }),
            serde_json::json!({"type": "session_meta", "payload": {"session_id": "real-codex-id"}}),
            serde_json::json!({"type": "user", "sessionId": "stray-user-id", "message": {"content": "stray"}}),
            codex_user_event("real question"),
        ];
        let codex_session = codex_preview(&codex_records).unwrap();
        assert_eq!(codex_session.session_id, "real-codex-id");
        assert_eq!(codex_session.first_message, "real question");
        assert_eq!(codex_session.message_count, 1);

        let dir = tempfile::tempdir().unwrap();
        let claude_path = dir.path().join("fallback.jsonl");
        let content = concat!(
            r#"{"type":"user","sessionId":"msg-fallback","message":{"content":"question"}}"#,
            "\n",
            r#"{"type":"runtime-config","sessionId":"cfg-authoritative"}"#,
            "\n",
        );
        fs::write(&claude_path, content).unwrap();
        let claude_session = parse_session_file(&claude_path, &SESSION_SOURCES[0], "test").unwrap();
        let claude_detail =
            crate::local::collector::converter::convert_jsonl_to_atif(&claude_path).unwrap();
        assert_eq!(claude_session.session_id, "cfg-authoritative");
        assert_eq!(
            claude_detail.session_id.as_deref(),
            Some("cfg-authoritative")
        );
    }

    #[test]
    fn codex_compat_lists_legacy_response_users_with_metadata_identity() {
        let records = [codex_meta(), codex_response_user("legacy request")];
        let preview = codex_preview(&records).expect("supported legacy input must be listed");
        let content = records.iter().map(|e| format!("{e}\n")).collect::<String>();
        let doc =
            crate::local::collector::converter::convert_jsonl_content_to_atif(&content).unwrap();
        assert_eq!(preview.session_id, "legacy-id");
        assert_eq!(Some(preview.session_id), doc.session_id);
        assert_eq!(preview.first_message, "legacy request");
        assert_eq!(preview.message_count, 1);
        assert_eq!(doc.steps[0].message, preview.first_message);
    }

    #[test]
    fn codex_compat_prefers_authoritative_user_events_over_injected_context() {
        let records = [
            codex_meta(),
            codex_response_user("injected environment context"),
            codex_user_event("real human request"),
        ];
        let preview = codex_preview(&records).unwrap();
        assert_eq!(preview.session_id, "legacy-id");
        assert_eq!(preview.first_message, "real human request");
        assert_eq!(preview.message_count, 1);
    }

    #[test]
    fn codex_compat_empty_authoritative_user_does_not_promote_context() {
        assert!(
            codex_preview(&[
                codex_meta(),
                codex_response_user("injected environment context"),
                codex_user_event(""),
            ])
            .is_none()
        );
    }

    #[test]
    fn codex_compat_large_file_does_not_promote_injected_context() {
        let context = "x".repeat(5 * 1024 * 1024 + 1);
        assert!(
            codex_preview(&[
                codex_meta(),
                codex_response_user(&context),
                codex_user_event(""),
            ])
            .is_none()
        );
    }

    #[test]
    fn codex_compat_prefers_session_id_and_ignores_non_user_events() {
        let meta = serde_json::json!({"type":"session_meta","payload":{
            "id":"legacy-id","session_id":"current-id"
        }});
        let preview = codex_preview(&[meta, codex_user_event("human")]).unwrap();
        assert_eq!(preview.session_id, "current-id");
        assert!(
            codex_preview(&[
                codex_meta(),
                serde_json::json!({"type":"event_msg","payload":{
                    "type":"background_event","message":"not human"
                }}),
            ])
            .is_none()
        );
    }

    #[test]
    fn codex_rollouts_under_date_dirs_are_listed() {
        // Codex writes rollouts to sessions/YYYY/MM/DD/rollout-*.jsonl, three
        // levels below the flat root; the flat scan must descend into the
        // date subdirectories or no real Codex session is ever listed.
        let tmp = std::env::temp_dir().join("agentsight_codex_date_dirs");
        let _ = std::fs::remove_dir_all(&tmp);
        let day = tmp.join("2026/08/03");
        std::fs::create_dir_all(&day).unwrap();
        std::fs::write(
            day.join("rollout-2026-08-03T09-56-48-019fc70d.jsonl"),
            CODEX_ROLLOUT,
        )
        .unwrap();

        let mut sessions = Vec::new();
        scan_source(&tmp, codex_source(), &mut sessions);
        assert_eq!(
            sessions.len(),
            1,
            "a rollout in the date tree must be found: {sessions:?}"
        );
        let session = &sessions[0];
        assert_eq!(
            session.session_id, "019fc70d-ebc4-77f2-9a5c-937b8ff496c5",
            "session_meta payload.session_id must be picked up"
        );
        assert_eq!(session.agent_id, "codex");
        assert_eq!(session.first_message, "会话记录存在哪个文件里面");
        // One user_message event plus one assistant response_item.
        assert_eq!(session.message_count, 2);

        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn codex_envelope_session_is_parsed_from_the_flat_root() {
        // Even directly under the root, a Codex rollout is an envelope
        // stream: the user text lives in event_msg/user_message payloads, so
        // the Claude-style fast scan alone would drop the session from the
        // listing entirely.
        let tmp = std::env::temp_dir().join("agentsight_codex_flat_root");
        let _ = std::fs::remove_dir_all(&tmp);
        std::fs::create_dir_all(&tmp).unwrap();
        let file = tmp.join("rollout-direct.jsonl");
        std::fs::write(&file, CODEX_ROLLOUT).unwrap();

        let session = parse_session_file(&file, codex_source(), "(default)")
            .expect("a rollout with a user message must be listed");
        assert_eq!(
            session.session_id, "019fc70d-ebc4-77f2-9a5c-937b8ff496c5",
            "session_meta payload.session_id must be picked up"
        );
        assert_eq!(session.first_message, "会话记录存在哪个文件里面");
        assert_eq!(session.message_count, 2);

        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn codex_rollout_without_user_message_is_dropped() {
        // A rollout holding only session metadata and assistant output has
        // no human input to preview; the listing keeps skipping it.
        let tmp = std::env::temp_dir().join("agentsight_codex_no_user");
        let _ = std::fs::remove_dir_all(&tmp);
        std::fs::create_dir_all(&tmp).unwrap();
        let file = tmp.join("rollout-no-user.jsonl");
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:56:48.054Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-meta\",\"cwd\":\"/w/app\",\"cli_version\":\"0.146.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:57:00.153Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"hi\"}]}}\n",
        );
        std::fs::write(&file, content).unwrap();

        assert!(parse_session_file(&file, codex_source(), "(default)").is_none());

        let _ = std::fs::remove_dir_all(&tmp);
    }
}

// R12 regression tests
#[cfg(test)]
mod r12_gemini_preview {
    use super::*;
    use serde_json::{Value, json};

    fn preview(events: &[Value]) -> Option<LocalSession> {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("session.jsonl");
        let content = events
            .iter()
            .map(|event| format!("{event}\n"))
            .collect::<String>();
        fs::write(&path, content).unwrap();
        let source = SESSION_SOURCES
            .iter()
            .find(|source| source.agent_id == "gemini-cli")
            .unwrap();
        parse_session_file(&path, source, "project")
    }
    fn metadata() -> Value {
        json!({"sessionId":"session","projectHash":"project"})
    }
    fn user(id: &str, text: &str) -> Value {
        json!({"id":id,"type":"user","content":text})
    }

    #[test]
    fn rewound_user_is_not_the_preview_or_count() {
        let session = preview(&[
            metadata(),
            user("old", "discarded request"),
            json!({"id":"a","type":"gemini","content":"discarded answer"}),
            json!({"$rewindTo":"old"}),
            user("new", "replacement request"),
        ])
        .unwrap();
        assert_eq!(session.first_message, "replacement request");
        assert_eq!(session.message_count, 1);
        assert_eq!(session.session_id, "session");
    }

    #[test]
    fn patches_sets_and_upserts_match_visible_conversation() {
        for correction in [
            json!({"$patch":{"id":"u","content":"updated"}}),
            json!({"$set":{"messages":[user("u","updated")]}}),
            user("u", "updated"),
        ] {
            let session = preview(&[metadata(), user("u", "stale"), correction]).unwrap();
            assert_eq!(session.first_message, "updated");
            assert_eq!(session.message_count, 1);
        }
    }

    #[test]
    fn empty_or_context_only_replay_disappears() {
        for correction in [
            json!({"$rewindTo":"u"}),
            json!({"$set":{"messages":[]}}),
            json!({"$patch":{"removeIds":["u"]}}),
            json!({"$patch":{"id":"u","content":"<session_context>private</session_context>"}}),
        ] {
            assert!(preview(&[metadata(), user("u", "stale"), correction]).is_none());
        }
    }

    #[test]
    fn legacy_json_is_discovered_and_previews_whole_document() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("session.json");
        let document = json!({"sessionId":"legacy","projectHash":"p","messages":[user("u","legacy request")],"custom":["scalar"]});
        fs::write(&path, serde_json::to_string_pretty(&document).unwrap()).unwrap();
        let source = SESSION_SOURCES
            .iter()
            .find(|s| s.agent_id == "gemini-cli")
            .unwrap();
        let mut sessions = Vec::new();
        scan_project_dir(dir.path(), source, "project", &mut sessions);
        assert_eq!(sessions.len(), 1);
        assert_eq!(sessions[0].first_message, "legacy request");
        assert_eq!(sessions[0].session_id, "legacy");
        assert_eq!(sessions[0].message_count, 1);
        let other = SESSION_SOURCES
            .iter()
            .find(|s| s.agent_id == "claude-code")
            .unwrap();
        let mut foreign = Vec::new();
        scan_project_dir(dir.path(), other, "project", &mut foreign);
        assert!(foreign.is_empty(), "JSON support is scoped to Gemini");
    }
}
