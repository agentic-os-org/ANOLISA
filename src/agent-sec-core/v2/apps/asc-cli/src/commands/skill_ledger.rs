//! Skill security commands; trust operations use the daemon and assessments run locally.

use crate::InputError;
use asc_daemon_protocol::{DaemonRequest, method};
use clap::{Args, Subcommand};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::fs;
use std::io::{self, Read as _, Write};
use std::os::unix::fs::DirBuilderExt as _;
use std::path::{Component, Path, PathBuf};

#[derive(Debug, Args)]
pub(crate) struct Selection {
    /// Skill path; omitted only with --all.
    skill_dir: Option<PathBuf>,
    /// Include registered Skills and daemon-authorized default directories.
    #[arg(long)]
    all: bool,
}

#[derive(Debug, Subcommand)]
pub(crate) enum SkillLedgerCommand {
    /// Plan and run local safety assessments without a daemon.
    Score(super::SkillScoreCommand),
    /// Initialize the daemon system key and scan a baseline.
    Init {
        /// Initialize only the key.
        #[arg(long)]
        no_baseline: bool,
        /// Unsupported compatibility flag; key rotation is not available.
        #[arg(long)]
        force_keys: bool,
        /// Comma-separated built-in scanners.
        #[arg(long)]
        scanners: Option<String>,
        /// Additional exact Skill roots for the baseline, repeatable.
        #[arg(long = "skill-dir")]
        skill_dirs: Vec<PathBuf>,
    },
    /// Check current content against its signed record.
    Check(Selection),
    /// Analyze content without changing keys or Ledger state.
    Analyze {
        skill_dir: Option<PathBuf>,
        #[arg(long, default_value = "json")]
        format: String,
    },
    /// Scan current content and record signed results.
    Scan {
        #[command(flatten)]
        selection: Selection,
        #[arg(long)]
        force: bool,
        #[arg(long)]
        scanners: Option<String>,
    },
    /// Import external findings into the signed Ledger.
    Certify {
        skill_dir: PathBuf,
        #[arg(long)]
        findings: Option<PathBuf>,
        #[arg(long, default_value = "skill-vetter")]
        scanner: String,
        #[arg(long)]
        scanner_version: Option<String>,
        #[arg(long)]
        delete_findings: bool,
    },
    /// Query system key readiness and registered Skill health.
    Status {
        #[arg(long, short)]
        verbose: bool,
    },
    /// Verify every recorded version and optionally its snapshot.
    Audit {
        skill_dir: PathBuf,
        #[arg(long)]
        verify_snapshots: bool,
    },
    /// List daemon-configured scanners.
    ListScanners,
    /// Apply allow, `always_allow`, block or rollback, or clear a decision.
    Decide {
        skill_dir: PathBuf,
        #[arg(long)]
        action: Option<String>,
        #[arg(long)]
        version: Option<String>,
        #[arg(long)]
        reason: Option<String>,
        #[arg(long)]
        clear: bool,
    },
    /// Inspect selected activation and source consistency.
    Show {
        skill_dir: PathBuf,
        #[arg(long)]
        policy: Option<String>,
    },
    #[command(hide = true)]
    ResolveQwenSkill(QwenSkillQuery),
    /// Export a verified snapshot to an empty directory owned by this caller.
    Export {
        skill_dir: PathBuf,
        #[arg(long, default_value = "latest")]
        version: String,
        #[arg(long)]
        output: PathBuf,
        #[arg(long)]
        policy: Option<String>,
    },
    /// Retry publishing the selected activation.
    Activate { skill_dir: PathBuf },
    /// List retained rollback backups; delete only explicitly named copies.
    Backups {
        skill_dir: PathBuf,
        /// rollback-<64 hex digits> backup name to delete; repeatable.
        #[arg(long = "remove")]
        remove: Vec<String>,
    },
    /// Unsupported compatibility command; key rotation is not available.
    RotateKeys,
}

/// Local name lookup for the Qwen hook; authorization stays with daemon-backed show.
#[derive(Debug, Args)]
pub struct QwenSkillQuery {
    #[arg(long, value_name = "DIRECTORY")]
    cwd: PathBuf,
    #[arg(last = true)]
    name: String,
}

impl QwenSkillQuery {
    pub(super) fn render(&self, output: &mut impl Write) -> io::Result<u8> {
        let mut diagnostics = BTreeSet::new();
        let mut result = match self.lookup(&mut diagnostics) {
            Ok(directory) => json!({"status":"matched", "directory":directory}),
            Err(status) => json!({"status":status}),
        };
        if !diagnostics.is_empty() {
            result["diagnostics"] = json!(diagnostics);
        }
        serde_json::to_writer(&mut *output, &result)?;
        writeln!(output)?;
        Ok(0)
    }

    fn lookup(&self, diagnostics: &mut BTreeSet<&'static str>) -> Result<PathBuf, &'static str> {
        if !valid_qwen_name(&self.name) {
            return Err("invalid_skill_name");
        }
        let cwd = std::path::absolute(&self.cwd).map_err(|_| "invalid_cwd")?;
        let home = dirs::home_dir().ok_or("invalid_qwen_home")?;
        let user = qwen_home(&cwd, &home, std::env::var_os("QWEN_HOME").as_deref());
        let project = cwd.join(".qwen");
        let (directory, frontmatter_disabled) =
            qwen_select(&project, &user, &self.name, diagnostics)?;
        if frontmatter_disabled {
            return Err("model_invocation_disabled");
        }
        let settings =
            qwen_settings_paths(&cwd, &home, &project, &user, |key| std::env::var_os(key))?;
        if qwen_settings_disable(&settings, &self.name, |key| std::env::var(key).ok())? {
            return Err("skill_disabled_by_settings");
        }
        Ok(directory)
    }
}

fn qwen_home(cwd: &Path, home: &Path, configured: Option<&std::ffi::OsStr>) -> PathBuf {
    let Some(configured) = configured.filter(|value| !value.is_empty()) else {
        return home.join(".qwen");
    };
    if let Some(value) = configured.to_str() {
        if value == "~" {
            return home.to_owned();
        }
        if let Some(suffix) = value
            .strip_prefix("~/")
            .or_else(|| value.strip_prefix("~\\"))
        {
            return home.join(suffix.split(['/', '\\']).collect::<PathBuf>());
        }
    }
    cwd.join(configured)
}

fn qwen_select(
    project: &Path,
    user: &Path,
    name: &str,
    diagnostics: &mut BTreeSet<&'static str>,
) -> Result<(PathBuf, bool), &'static str> {
    for base in [project, user] {
        if let Some(selected) = qwen_match(&base.join("skills"), name, diagnostics)? {
            return Ok(selected);
        }
    }
    Err("unsupported_or_unresolved")
}

fn qwen_settings_paths(
    cwd: &Path,
    home: &Path,
    project: &Path,
    user: &Path,
    env: impl Fn(&str) -> Option<std::ffi::OsString>,
) -> Result<Vec<PathBuf>, &'static str> {
    let setting_override = |key| {
        env(key)
            .filter(|path| !path.is_empty())
            .map(|path| cwd.join(path))
    };
    let system = setting_override("QWEN_CODE_SYSTEM_SETTINGS_PATH").unwrap_or_else(|| {
        PathBuf::from(if cfg!(target_os = "macos") {
            "/Library/Application Support/QwenCode/settings.json"
        } else {
            "/etc/qwen-code/settings.json"
        })
    });
    let defaults = setting_override("QWEN_CODE_SYSTEM_DEFAULTS_PATH")
        .unwrap_or_else(|| system.with_file_name("system-defaults.json"));
    let home = home
        .canonicalize()
        .map_err(|_| "skill_visibility_unknown")?;
    let workspace = cwd.canonicalize().unwrap_or_else(|_| cwd.to_owned());
    let mut paths = vec![defaults, user.join("settings.json")];
    if workspace != home {
        paths.push(project.join("settings.json"));
    }
    paths.push(system);
    Ok(paths)
}

fn qwen_settings_disable(
    paths: &[PathBuf],
    name: &str,
    env: impl Fn(&str) -> Option<String>,
) -> Result<bool, &'static str> {
    use rustix::fs::{Mode, OFlags, open};

    const UNKNOWN: &str = "skill_visibility_unknown";
    const SETTINGS_LIMIT: u64 = 1024 * 1024;
    let name = name.to_lowercase();
    let mut disabled = false;
    for path in paths {
        let file = match open(
            path,
            OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NONBLOCK,
            Mode::empty(),
        ) {
            Ok(fd) => fs::File::from(fd),
            Err(rustix::io::Errno::NOENT) => continue,
            Err(_) => return Err(UNKNOWN),
        };
        if !file.metadata().is_ok_and(|metadata| metadata.is_file()) {
            return Err(UNKNOWN);
        }
        let mut content = Vec::new();
        file.take(SETTINGS_LIMIT + 1)
            .read_to_end(&mut content)
            .map_err(|_| UNKNOWN)?;
        if content.len() as u64 > SETTINGS_LIMIT || std::str::from_utf8(&content).is_err() {
            return Err(UNKNOWN);
        }
        strip_qwen_json_comments(&mut content).ok_or(UNKNOWN)?;
        let fields: serde_json::Map<String, Value> =
            serde_json::from_slice(&content).map_err(|_| UNKNOWN)?;
        if let Some(names) = fields
            .get("skills")
            .and_then(|skills| skills.get("disabled"))
            .and_then(Value::as_array)
        {
            for value in names.iter().filter_map(Value::as_str) {
                let expanded = expand_qwen_vars(value, &env).ok_or(UNKNOWN)?;
                disabled |= expanded.trim().to_lowercase() == name;
            }
        }
    }
    Ok(disabled)
}

fn strip_qwen_json_comments(source: &mut [u8]) -> Option<()> {
    let mut i = 0;
    while i < source.len() {
        match source.get(i..i + 2) {
            _ if source[i] == b'"' => {
                i += 1;
                while let Some(&byte) = source.get(i) {
                    i += 1;
                    if byte == b'"' {
                        break;
                    }
                    if byte == b'\\' {
                        i += 1;
                    }
                }
            }
            Some(b"//") => {
                let length = source[i + 2..]
                    .iter()
                    .position(|&byte| matches!(byte, b'\r' | b'\n'))
                    .unwrap_or(source.len() - i - 2)
                    + 2;
                source[i..i + length].fill(b' ');
                i += length;
            }
            Some(b"/*") => {
                let length = source[i + 2..].windows(2).position(|pair| pair == b"*/")? + 4;
                source[i..i + length].fill(b' ');
                i += length;
            }
            _ => i += 1,
        }
    }
    Some(())
}

fn expand_qwen_vars(mut rest: &str, env: impl Fn(&str) -> Option<String>) -> Option<String> {
    const MAX_EXPANDED_BYTES: usize = 1024 * 1024;
    let mut result = String::new();
    while let Some(dollar) = rest.find('$') {
        result.push_str(&rest[..dollar]);
        rest = &rest[dollar + 1..];
        let reference = if let Some(braced) = rest.strip_prefix('{') {
            braced
                .find('}')
                .filter(|&end| end > 0)
                .map(|end| (&braced[..end], end + 2))
        } else {
            let end = rest
                .bytes()
                .take_while(|byte| byte.is_ascii_alphanumeric() || *byte == b'_')
                .count();
            (end > 0).then(|| (&rest[..end], end))
        };
        if let Some((key, length)) = reference {
            if let Some(value) = env(key) {
                if result.len() + value.len() > MAX_EXPANDED_BYTES {
                    return None;
                }
                result.push_str(&value);
            } else {
                result.push('$');
                result.push_str(&rest[..length]);
            }
            rest = &rest[length..];
        } else {
            result.push('$');
        }
    }
    if result.len() + rest.len() > MAX_EXPANDED_BYTES {
        return None;
    }
    result.push_str(rest);
    Some(result)
}

fn valid_qwen_name(name: &str) -> bool {
    use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

    !matches!(name, "" | "." | "..")
        && name.chars().all(|ch| {
            "_:.-".contains(ch)
                || matches!(
                    ch.general_category_group(),
                    GeneralCategoryGroup::Letter | GeneralCategoryGroup::Number
                )
        })
}

fn qwen_match(
    root: &Path,
    name: &str,
    diagnostics: &mut BTreeSet<&'static str>,
) -> Result<Option<(PathBuf, bool)>, &'static str> {
    use rustix::fs::{Mode, OFlags, open};

    const INACCESSIBLE: &str = "inaccessible_skill_root";
    let root = match root.canonicalize() {
        Ok(root) => root,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(_) => return Err(INACCESSIBLE),
    };
    let root_fd = open(
        &root,
        OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::DIRECTORY,
        Mode::empty(),
    )
    .map_err(|_| INACCESSIBLE)?;
    let mut matched = None;
    for (index, entry) in root.read_dir().map_err(|_| INACCESSIBLE)?.enumerate() {
        if index >= 1024 {
            return Err("skill_lookup_limit");
        }
        let entry = entry.map_err(|_| INACCESSIBLE)?;
        let Ok(directory) = entry.path().canonicalize() else {
            diagnostics.insert("invalid_skill_candidate");
            continue;
        };
        if !directory.starts_with(&root) {
            diagnostics.insert("symlink_outside_skill_root");
            continue;
        }
        match directory.metadata() {
            Ok(metadata) if metadata.is_dir() => (),
            Ok(_) => continue,
            Err(_) => {
                diagnostics.insert("invalid_skill_candidate");
                continue;
            }
        }
        let Ok(manifest) = directory.join("SKILL.md").canonicalize() else {
            diagnostics.insert("invalid_skill_candidate");
            continue;
        };
        let Ok(relative) = manifest.strip_prefix(&root) else {
            diagnostics.insert("skill_file_outside_skill_root");
            continue;
        };
        let metadata = match qwen_manifest(&root_fd, relative) {
            Ok(Some(metadata)) => metadata,
            Ok(None) => continue,
            Err(code) => {
                diagnostics.insert(code);
                continue;
            }
        };
        let declared = match &metadata["name"] {
            Value::String(name) => name.clone(),
            Value::Bool(value) => value.to_string(),
            Value::Number(value) if value.is_f64() => {
                value.as_f64().map_or_else(String::new, |n| n.to_string())
            }
            Value::Number(value) => value.to_string(),
            _ => continue,
        };
        let description = &metadata["description"];
        if declared != name || description.is_null() || description.as_str() == Some("") {
            continue;
        }
        if matched.is_some() {
            return Err("ambiguous_same_level");
        }
        let visibility = &metadata["disable-model-invocation"];
        matched = Some((directory, visibility == true || visibility == "true"));
    }
    Ok(matched)
}

fn qwen_manifest(
    root: &rustix::fd::OwnedFd,
    relative: &Path,
) -> Result<Option<Value>, &'static str> {
    use rustix::fs::{Mode, OFlags, openat};

    const LIMIT: u64 = 64 * 1024;
    const INVALID: &str = "invalid_skill_candidate";
    let read_only = OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::NONBLOCK;
    let dir_only = read_only | OFlags::DIRECTORY;
    let mut parent = None;
    let mut components = relative.components().peekable();
    while let Some(Component::Normal(part)) = components.next() {
        let last = components.peek().is_none();
        let fd = openat(
            parent.as_ref().unwrap_or(root),
            part,
            if last { read_only } else { dir_only },
            Mode::empty(),
        )
        .map_err(|_| INVALID)?;
        if !last {
            parent = Some(fd);
            continue;
        }
        let file = fs::File::from(fd);
        if !file.metadata().map_err(|_| INVALID)?.is_file() {
            return Err(INVALID);
        }
        let mut bytes = Vec::new();
        file.take(LIMIT + 1)
            .read_to_end(&mut bytes)
            .map_err(|_| INVALID)?;
        return qwen_frontmatter(&bytes, LIMIT);
    }
    Err(INVALID)
}

fn qwen_frontmatter(bytes: &[u8], limit: u64) -> Result<Option<Value>, &'static str> {
    let mut lines = bytes.split_inclusive(|byte| *byte == b'\n');
    let Some(first) = lines.next() else {
        return Ok(None);
    };
    let start = first.len();
    let first = first.strip_prefix(b"\xef\xbb\xbf").unwrap_or(first);
    if first.trim_ascii_end() != b"---" {
        return Ok(None);
    }
    let mut offset = start;
    for line in lines {
        let end = offset;
        offset += line.len();
        if offset as u64 > limit {
            break;
        }
        // A leading indent is YAML content, even if the line ends in dashes.
        if line.trim_ascii_end() == b"---" {
            return Ok(std::str::from_utf8(&bytes[start..end])
                .ok()
                .and_then(|source| {
                    asc_capability_skill_sec::scanner::qwen_metadata(source)
                        .or_else(|| qwen_simple_frontmatter(source))
                }));
        }
    }
    if bytes.len() as u64 > limit {
        return Err("skill_frontmatter_limit");
    }
    Ok(None)
}

fn qwen_simple_value(value: &str) -> Option<Value> {
    match value {
        "true" => Some(Value::Bool(true)),
        "false" => Some(Value::Bool(false)),
        "null" => None,
        _ => Some(Value::String(
            value
                .strip_prefix('"')
                .and_then(|inner| inner.strip_suffix('"'))
                .map_or_else(
                    || value.to_owned(),
                    |inner| inner.replace("\\\"", "\"").replace("\\\\", "\\"),
                ),
        )),
    }
}

fn qwen_simple_frontmatter(source: &str) -> Option<Value> {
    let filtered: Vec<&str> = source
        .lines()
        .filter(|line| {
            let trimmed = line.trim();
            !trimmed.is_empty() && !trimmed.starts_with('#')
        })
        .collect();
    let mut fields = serde_json::Map::new();
    let mut array_key: Option<String> = None;
    let mut array_items = Vec::new();
    let mut object_key: Option<String> = None;

    for (index, line) in filtered.iter().copied().enumerate() {
        if let Some(item) = line.strip_prefix("  - ")
            && array_key.is_some()
        {
            if let Some(parsed) = qwen_simple_value(item.trim()) {
                array_items.push(parsed);
            }
            continue;
        }
        if let Some(key) = array_key.take() {
            fields.insert(key, Value::Array(std::mem::take(&mut array_items)));
        }
        if object_key.is_some() && line.starts_with("  ") {
            continue;
        }
        if let Some(key) = object_key.take() {
            fields.insert(key, Value::Object(serde_json::Map::new()));
        }
        let Some((raw_key, raw_value)) = line.split_once(':') else {
            continue;
        };
        let key = raw_key.trim();
        if key.is_empty() {
            continue;
        }
        let value = raw_value.trim();
        if value.is_empty() {
            if let Some(next) = filtered.get(index + 1) {
                if next.starts_with("  - ") {
                    array_key = Some(key.to_owned());
                } else if next.starts_with("  ") {
                    object_key = Some(key.to_owned());
                }
            }
        } else if let Some(parsed) = qwen_simple_value(value) {
            fields.insert(key.to_owned(), parsed);
        } else {
            fields.remove(key);
        }
    }
    if let Some(key) = array_key {
        fields.insert(key, Value::Array(array_items));
    }
    if let Some(key) = object_key {
        fields.insert(key, Value::Object(serde_json::Map::new()));
    }
    (!fields.is_empty()).then_some(Value::Object(fields))
}

impl SkillLedgerCommand {
    pub(crate) fn request(&self) -> Result<DaemonRequest, InputError> {
        let params = match self {
            Self::Score(_) | Self::ResolveQwenSkill(_) => return Err(InputError::LocalCommand),
            Self::Init {
                no_baseline,
                force_keys,
                scanners,
                skill_dirs,
            } => init_params(*no_baseline, *force_keys, scanners.as_deref(), skill_dirs)?,
            Self::Check(selection) => selection.params("check")?,
            Self::Scan {
                selection,
                force,
                scanners,
            } => selection.scan_params(*force, scanners.as_deref())?,
            Self::Analyze { skill_dir, format } => {
                if !format.eq_ignore_ascii_case("json") {
                    return Err(InputError::AnalyzeInput {
                        code: "unsupported-format",
                        message: "Output format must be 'json'.",
                    });
                }
                let path = skill_dir.as_ref().ok_or(InputError::AnalyzeInput {
                    code: "skill-dir-required",
                    message: "Skill directory is required.",
                })?;
                json!({"command":"analyze","skillDir":absolute(path)?})
            }
            Self::Certify {
                skill_dir,
                findings,
                scanner,
                scanner_version,
                ..
            } => {
                let path = findings.as_ref().ok_or_else(|| {
                    InputError::SkillSec(
                        "--findings is required for certify; use scan for built-in scanners".into(),
                    )
                })?;
                json!({"command":"certify","skillDir":absolute(skill_dir)?,"scanner":scanner,"scannerVersion":scanner_version,"findings":read_findings(path)?})
            }
            Self::Status { verbose } => json!({"command":"status","verbose":verbose}),
            Self::Audit {
                skill_dir,
                verify_snapshots,
            } => {
                json!({"command":"audit","skillDir":absolute(skill_dir)?,"verifySnapshots":verify_snapshots})
            }
            Self::ListScanners => json!({"command":"list-scanners"}),
            Self::Decide {
                skill_dir,
                action,
                version,
                reason,
                clear,
            } => {
                if *clear == action.is_some() {
                    return Err(InputError::SkillSec(
                        "select --clear or --action, exclusively".into(),
                    ));
                }
                json!({"command":"decide","skillDir":absolute(skill_dir)?,"action":action,"version":version,"reason":reason,"clear":clear})
            }
            Self::Show { skill_dir, policy } => {
                check_policy(policy.as_deref())?;
                json!({"command":"show","skillDir":absolute(skill_dir)?})
            }
            Self::Export {
                skill_dir,
                version,
                output,
                policy,
            } => {
                check_policy(policy.as_deref())?;
                let output = absolute(output)?;
                // The caller, not the root daemon, creates output parents under its own permissions.
                if !output.exists() {
                    fs::DirBuilder::new()
                        .recursive(true)
                        .mode(0o700)
                        .create(&output)?;
                }
                json!({"command":"export","skillDir":absolute(skill_dir)?,"version":version,"output":output})
            }
            Self::Activate { skill_dir } => {
                json!({"command":"activate","skillDir":absolute(skill_dir)?})
            }
            Self::Backups { skill_dir, remove } => backups_params(skill_dir, remove)?,
            Self::RotateKeys => {
                return Err(InputError::SkillSec("key rotation is not supported".into()));
            }
        };
        serde_json::from_value::<asc_action_types::SkillSecCommand>(params.clone())
            .map_err(|error| InputError::SkillSec(error.to_string()))?;
        Ok(DaemonRequest {
            method: method::ACTION_SKILL_SEC.into(),
            params,
            trace_context: None,
            compatibility: None,
        })
    }

    pub(crate) fn after_success(&self, request: &DaemonRequest, output: &mut Value) {
        if let Self::Certify {
            findings: Some(path),
            delete_findings: true,
            ..
        } = self
        {
            // Certification is committed. Local cleanup cannot change its exit status.
            let result = (|| -> Result<(), InputError> {
                let path = expanded_path(path)?;
                let metadata = fs::symlink_metadata(&path)?;
                if !metadata.is_file() || read_findings(&path)? != request.params["findings"] {
                    return Err(InputError::SkillSec(
                        "findings file changed and was not deleted".into(),
                    ));
                }
                fs::remove_file(path)?;
                Ok(())
            })();
            output["findingsDeleted"] = json!(result.is_ok());
            if let Err(error) = result {
                // The generic input error labels I/O as Policy input; cleanup has its own context.
                let message = match error {
                    InputError::Read(error) => error.to_string(),
                    InputError::Json(error) => error.to_string(),
                    error => error.to_string(),
                };
                output["findingsDeleteError"] = json!(message);
            }
        }
    }
}

impl Selection {
    fn scan_params(&self, force: bool, scanners: Option<&str>) -> Result<Value, InputError> {
        let mut params = self.params("scan")?;
        params["force"] = json!(force);
        params["scanners"] = json!(names(scanners));
        Ok(params)
    }

    fn params(&self, command: &str) -> Result<Value, InputError> {
        if self.all == self.skill_dir.is_some() {
            return Err(InputError::SkillSec(
                "select a Skill path or --all, exclusively".into(),
            ));
        }
        Ok(
            json!({"command":command,"skillDir":self.skill_dir.as_ref().map(|p| absolute(p)).transpose()?,"all":self.all,"skillDirs":[]}),
        )
    }
}

fn init_params(
    no_baseline: bool,
    force_keys: bool,
    scanners: Option<&str>,
    skill_dirs: &[PathBuf],
) -> Result<Value, InputError> {
    if force_keys {
        return Err(InputError::SkillSec("force-keys is not supported".into()));
    }
    let mut roots = Vec::new();
    if !no_baseline {
        roots.extend(
            skill_dirs
                .iter()
                .map(|p| absolute(p))
                .collect::<Result<Vec<_>, _>>()?,
        );
    }
    Ok(
        json!({"command":"init","baseline":!no_baseline,"forceKeys":force_keys,"skillDirs":roots,"scanners":names(scanners)}),
    )
}

fn backups_params(skill_dir: &Path, remove: &[String]) -> Result<Value, InputError> {
    Ok(json!({"command":"backups","skillDir":absolute(skill_dir)?,"remove":remove}))
}

fn names(value: Option<&str>) -> Option<Vec<String>> {
    value.map(|s| {
        s.split(',')
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(String::from)
            .collect()
    })
}

fn check_policy(policy: Option<&str>) -> Result<(), InputError> {
    if policy.is_some_and(|p| p != "pass_warn_only") {
        return Err(InputError::SkillSec(
            "only pass_warn_only activation policy is supported".into(),
        ));
    }
    Ok(())
}

fn read_findings(path: &Path) -> Result<Value, InputError> {
    let file = fs::File::from(
        rustix::fs::open(
            expanded_path(path)?,
            rustix::fs::OFlags::RDONLY | rustix::fs::OFlags::NONBLOCK | rustix::fs::OFlags::CLOEXEC,
            rustix::fs::Mode::empty(),
        )
        .map_err(std::io::Error::from)?,
    );
    if !file.metadata()?.is_file() {
        return Err(InputError::SkillSec(
            "findings must be a regular JSON file".into(),
        ));
    }
    let mut bytes = Vec::new();
    file.take(2 * 1024 * 1024 + 1).read_to_end(&mut bytes)?;
    if bytes.len() > 2 * 1024 * 1024 {
        return Err(InputError::SkillSec(
            "findings exceed the 2 MiB import limit".into(),
        ));
    }
    Ok(serde_json::from_slice(&bytes)?)
}

fn expanded_path(path: &Path) -> Result<PathBuf, InputError> {
    let text = path
        .to_str()
        .ok_or_else(|| InputError::SkillSec("Skill paths must be UTF-8".into()))?;
    let path = if text == "~" || text.starts_with("~/") {
        let home = std::env::var_os("HOME")
            .ok_or_else(|| InputError::SkillSec("HOME is unavailable for path expansion".into()))?;
        PathBuf::from(home).join(text.strip_prefix("~/").unwrap_or(""))
    } else {
        path.to_path_buf()
    };
    // Filesystem inputs must resolve symlinks before traversing subsequent `..` components.
    Ok(if path.is_absolute() {
        path
    } else {
        std::env::current_dir()?.join(path)
    })
}

fn absolute(path: &Path) -> Result<PathBuf, InputError> {
    let full = expanded_path(path)?;
    let mut normalized = PathBuf::new();
    for component in full.components() {
        match component {
            Component::ParentDir => {
                normalized.pop();
            }
            Component::CurDir => {}
            other => normalized.push(other.as_os_str()),
        }
    }
    if normalized == Path::new("/") || !normalized.is_absolute() {
        return Err(InputError::SkillSec(
            "Skill path must name a directory below root".into(),
        ));
    }
    Ok(normalized)
}

#[cfg(test)]
mod tests {
    use crate::Cli;
    use serde_json::json;
    use std::collections::BTreeSet;
    use std::fs;
    use std::os::unix::fs::{PermissionsExt as _, symlink};
    use std::path::Path;

    fn write_qwen_skill(root: &Path, dirname: &str, metadata: &str) -> std::path::PathBuf {
        let skill = root.join(dirname);
        fs::create_dir_all(&skill).unwrap();
        fs::write(
            skill.join("SKILL.md"),
            format!("---\n{metadata}\n---\n# Sample\n"),
        )
        .unwrap();
        skill
    }

    #[test]
    fn qwen_lookup_uses_the_first_tier_with_a_unique_declared_name() {
        let directory = tempfile::tempdir().unwrap();
        let project = directory.path().join("project");
        let user = directory.path().join("user");
        let metadata = "name: greeting\ndescription: Example";
        let general = write_qwen_skill(&user.join("skills"), "user-folder", metadata);
        let lookup = || super::qwen_select(&project, &user, "greeting", &mut BTreeSet::new());
        assert_eq!(lookup(), Ok((general.canonicalize().unwrap(), false)));
        let specific = write_qwen_skill(
            &project.join("skills"),
            "project-folder",
            &format!("{metadata}\ndisable-model-invocation: true"),
        );
        assert_eq!(lookup(), Ok((specific.canonicalize().unwrap(), true)));
        write_qwen_skill(&project.join("skills"), "another-folder", metadata);
        assert_eq!(lookup(), Err("ambiguous_same_level"));
        fs::remove_dir_all(project.join("skills")).unwrap();
        fs::write(project.join("skills"), "not a root").unwrap();
        assert_eq!(lookup(), Err("inaccessible_skill_root"));
        fs::remove_file(project.join("skills")).unwrap();
        fs::remove_dir_all(&user).unwrap();
        assert_eq!(lookup(), Err("unsupported_or_unresolved"));
    }

    #[test]
    fn qwen_home_uses_workspace_relative_and_home_relative_overrides() {
        use std::ffi::OsStr;

        let cwd = Path::new("/workspace");
        let home = Path::new("/home/member");
        for (input, expected) in [
            (None, "/home/member/.qwen"),
            (Some(""), "/home/member/.qwen"),
            (Some("~"), "/home/member"),
            (Some("~/a/b"), "/home/member/a/b"),
            (Some("~\\a\\b"), "/home/member/a/b"),
            (Some("config/qwen"), "/workspace/config/qwen"),
            (Some("/custom/qwen"), "/custom/qwen"),
        ] {
            assert_eq!(
                super::qwen_home(cwd, home, input.map(OsStr::new)),
                Path::new(expected)
            );
        }
    }

    #[test]
    fn qwen_settings_scopes_and_overrides_follow_the_host() {
        let temp = tempfile::tempdir().unwrap();
        let cwd = temp.path().join("workspace");
        let home = temp.path().join("home");
        fs::create_dir(&home).unwrap();
        let user = home.join("custom-qwen");
        let project = cwd.join(".qwen");
        let overrides = |name: &str| match name {
            "QWEN_CODE_SYSTEM_SETTINGS_PATH" => Some("etc/settings.json".into()),
            "QWEN_CODE_SYSTEM_DEFAULTS_PATH" => Some("defaults.json".into()),
            _ => None,
        };
        assert_eq!(
            super::qwen_settings_paths(&cwd, &home, &project, &user, overrides),
            Ok(vec![
                cwd.join("defaults.json"),
                user.join("settings.json"),
                project.join("settings.json"),
                cwd.join("etc/settings.json")
            ])
        );
        let same_directory =
            super::qwen_settings_paths(&home, &home, &home.join(".qwen"), &user, |_| None).unwrap();
        assert_eq!(same_directory.len(), 3);
        assert_eq!(same_directory[1], user.join("settings.json"));
        assert_eq!(
            same_directory[0],
            same_directory[2].with_file_name("system-defaults.json")
        );
    }

    #[test]
    fn qwen_visibility_uses_all_settings_scopes_and_preserves_unknown_status() {
        let temp = tempfile::tempdir().unwrap();
        let paths = [
            "defaults.json",
            "user.json",
            "workspace.json",
            "system.json",
        ]
        .map(|name| temp.path().join(name));
        let env = |key: &str| match key {
            "EXAMPLE" => Some("greeting".to_owned()),
            _ => None,
        };
        assert_eq!(
            super::qwen_settings_disable(&paths, "greeting", env),
            Ok(false)
        );
        fs::write(&paths[0], r#"{ "skills": { "disabled": [" $EXAMPLE "] } }"#).unwrap();
        fs::write(&paths[1], r#"{ /* note */ "skills": { "disabled": [" ${EXAMPLE}-extra ", 7] }, "url": "https://example.test/a/*b*/" }"#).unwrap();
        fs::write(
            &paths[2],
            "{// sample\n\"skills\": {\"disabled\": [\"editor\"]}} ",
        )
        .unwrap();
        assert_eq!(
            super::qwen_settings_disable(&paths, "GREETING", env),
            Ok(true)
        );
        assert_eq!(
            super::qwen_settings_disable(&paths, "greeting-extra", env),
            Ok(true)
        );
        assert_eq!(
            super::qwen_settings_disable(&paths, "editor", env),
            Ok(true)
        );
        assert_eq!(
            super::qwen_settings_disable(&paths, "formatter", env),
            Ok(false)
        );
        for invalid in ["{", "[]", "{/* unterminated", "{\"v\":NaN}"] {
            fs::write(&paths[3], invalid).unwrap();
            assert_eq!(
                super::qwen_settings_disable(&paths, "greeting", env),
                Err("skill_visibility_unknown")
            );
        }
    }

    #[test]
    fn qwen_settings_rejects_unreadable_and_non_regular_paths() {
        let temp = tempfile::tempdir().unwrap();
        let env = |_: &str| None;
        let directory = temp.path().join("settings-dir");
        fs::create_dir(&directory).unwrap();
        assert_eq!(
            super::qwen_settings_disable(std::slice::from_ref(&directory), "greeting", env),
            Err("skill_visibility_unknown")
        );
        let blocking_file = temp.path().join("not-a-directory");
        fs::write(&blocking_file, "{}").unwrap();
        let inaccessible = blocking_file.join("settings.json");
        assert_eq!(
            super::qwen_settings_disable(std::slice::from_ref(&inaccessible), "greeting", env),
            Err("skill_visibility_unknown")
        );
        let first = temp.path().join("settings-loop-a");
        let second = temp.path().join("settings-loop-b");
        symlink(&second, &first).unwrap();
        symlink(&first, &second).unwrap();
        assert_eq!(
            super::qwen_settings_disable(std::slice::from_ref(&first), "greeting", env),
            Err("skill_visibility_unknown")
        );
    }

    #[test]
    fn qwen_lookup_rejects_path_like_names_before_reading_the_workspace() {
        for name in ["../escape", "/absolute", "a/b", "a\\b"] {
            let mut diagnostics = BTreeSet::new();
            let query = super::QwenSkillQuery {
                cwd: Path::new("/workspace").to_path_buf(),
                name: name.to_owned(),
            };
            assert_eq!(query.lookup(&mut diagnostics), Err("invalid_skill_name"));
            assert!(diagnostics.is_empty());
        }
    }

    #[test]
    fn qwen_frontmatter_disable_model_invocation_uses_core_schema_truth_values() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        for (value, expected) in [
            (None, false),
            (Some("false"), false),
            (Some("\"false\""), false),
            (Some("true"), true),
            (Some("TRUE"), true),
            (Some("\"true\""), true),
            (Some("'true'"), true),
        ] {
            let metadata = match value {
                Some(value) => format!(
                    "name: greeting\ndescription: Example\ndisable-model-invocation: {value}"
                ),
                None => "name: greeting\ndescription: Example".to_owned(),
            };
            let skill = write_qwen_skill(root, "example-folder", &metadata);
            let mut diagnostics = BTreeSet::new();
            assert_eq!(
                super::qwen_match(root, "greeting", &mut diagnostics),
                Ok(Some((skill.canonicalize().unwrap(), expected))),
                "disable-model-invocation: {value:?}"
            );
            assert!(diagnostics.is_empty());
        }
    }

    #[test]
    fn qwen_lookup_confines_manifests_to_the_selected_root() {
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path().join("skills");
        fs::create_dir(&root).unwrap();
        let data = "name: greeting\ndescription: Example";
        let target = write_qwen_skill(directory.path(), "outside", data);
        symlink(&target, root.join("outside-link")).unwrap();
        fs::create_dir(root.join("manifest-link")).unwrap();
        symlink(target.join("SKILL.md"), root.join("manifest-link/SKILL.md")).unwrap();
        symlink(root.join("missing"), root.join("broken-link")).unwrap();
        symlink(root.join("loop"), root.join("loop")).unwrap();
        fs::write(root.join("regular-file"), data).unwrap();
        let mut diagnostics = BTreeSet::new();
        assert_eq!(
            super::qwen_match(&root, "greeting", &mut diagnostics),
            Ok(None)
        );
        assert_eq!(
            diagnostics,
            [
                "invalid_skill_candidate",
                "skill_file_outside_skill_root",
                "symlink_outside_skill_root"
            ]
            .into()
        );
        let inner = write_qwen_skill(&root.join("nested"), "inner", data);
        symlink(&inner, root.join("inner-link")).unwrap();
        assert_eq!(
            super::qwen_match(&root, "greeting", &mut diagnostics),
            Ok(Some((inner.canonicalize().unwrap(), false)))
        );
    }

    #[test]
    fn qwen_lookup_selects_the_same_directory_for_equivalent_metadata() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        for metadata in [
            "name: greeting\ndescription: Example",
            "\"name\": greeting\n\"description\": Example",
            "{name: greeting, description: Example}",
            "name: &greeting greeting\ndescription: Example",
            "name: >-\n  greeting\ndescription: Example",
        ] {
            let skill = write_qwen_skill(root, "example-folder", metadata);
            let mut diagnostics = BTreeSet::new();
            assert_eq!(
                super::qwen_match(root, "greeting", &mut diagnostics),
                Ok(Some((skill.canonicalize().unwrap(), false)))
            );
            assert!(diagnostics.is_empty());
        }
    }

    #[test]
    fn qwen_lookup_reports_incomplete_entry_without_losing_valid_match() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        let skill = write_qwen_skill(
            root,
            "example-folder",
            "name: greeting\ndescription: Example",
        );
        let unfinished = root.join("unfinished");
        fs::create_dir(&unfinished).unwrap();
        fs::write(
            unfinished.join("SKILL.md"),
            format!("---\ndescription: {}", "a".repeat(64 * 1024)),
        )
        .unwrap();
        fs::create_dir_all(root.join("not-a-manifest/SKILL.md")).unwrap();
        let mut diagnostics = BTreeSet::new();
        assert_eq!(
            super::qwen_match(root, "greeting", &mut diagnostics),
            Ok(Some((skill.canonicalize().unwrap(), false)))
        );
        assert_eq!(
            diagnostics,
            ["invalid_skill_candidate", "skill_frontmatter_limit"].into()
        );
    }

    #[test]
    fn qwen_lookup_distinguishes_root_errors_from_missing_roots() {
        let temp = tempfile::tempdir().unwrap();
        let missing = temp.path().join("missing");
        let not_a_directory = temp.path().join("file");
        fs::write(&not_a_directory, "example").unwrap();
        let mut diagnostics = BTreeSet::new();
        assert_eq!(
            super::qwen_match(&missing, "greeting", &mut diagnostics),
            Ok(None)
        );
        assert_eq!(
            super::qwen_match(&not_a_directory, "greeting", &mut diagnostics),
            Err("inaccessible_skill_root")
        );
        assert!(diagnostics.is_empty());
    }

    #[test]
    fn qwen_frontmatter_is_line_delimited_and_bounded() {
        let body = b"\xef\xbb\xbf--- \t\r\nname: greeting\r\ndescription: |-\r\n  Example\r\n  ---\r\n---\t \r\n# Body";
        let metadata = super::qwen_frontmatter(body, 256).unwrap().unwrap();
        assert_eq!(metadata["description"], "Example\n---");
        let closed = b"---\nname: greeting\n--- \t";
        let limit = closed.len() as u64;
        assert_eq!(
            super::qwen_frontmatter(closed, limit).unwrap().unwrap()["name"],
            "greeting"
        );
        assert_eq!(
            super::qwen_frontmatter(closed, limit - 1),
            Err("skill_frontmatter_limit")
        );
        let mut open_header = b"---\n".to_vec();
        open_header.resize(65, b' ');
        assert_eq!(
            super::qwen_frontmatter(&open_header, 64),
            Err("skill_frontmatter_limit")
        );
        assert_eq!(super::qwen_frontmatter(b"# No metadata\n", 64), Ok(None));
    }

    #[test]
    fn qwen_lookup_preserves_top_level_fields_across_nested_and_block_scalars() {
        let directory = tempfile::tempdir().unwrap();
        let project = directory.path().join("project");
        let user = directory.path().join("user");
        for (metadata, expected_disabled) in [
            (
                "name: greeting\ndescription: \"safe # not comment\" # trailing\nmetadata:\n  name: decoy\n  disable-model-invocation: true",
                false,
            ),
            (
                "description: |\n  name: decoy\n  disable-model-invocation: true\n\n  ---\nname: greeting\ndisable-model-invocation: false",
                false,
            ),
            (
                "description: >\n  name: decoy\n  disable-model-invocation: false\n  ---\nname: greeting\ndisable-model-invocation: true",
                true,
            ),
            ("name: greeting\ndescription: |\n  # literal heading", false),
        ] {
            let skill = write_qwen_skill(&project.join("skills"), "project-skill", metadata);
            let mut diagnostics = BTreeSet::new();
            assert_eq!(
                super::qwen_select(&project, &user, "greeting", &mut diagnostics),
                Ok((skill.canonicalize().unwrap(), expected_disabled)),
                "metadata:\n{metadata}"
            );
            assert!(diagnostics.is_empty());
        }

        // A comment-only plain description in the project tier does not shadow a valid user skill.
        write_qwen_skill(
            &project.join("skills"),
            "project-skill",
            "name: greeting\ndescription:\n  # comment only",
        );
        let fallback = write_qwen_skill(
            &user.join("skills"),
            "user-skill",
            "name: greeting\ndescription: User tier fallback",
        );
        assert_eq!(
            super::qwen_select(&project, &user, "greeting", &mut BTreeSet::new()),
            Ok((fallback.canonicalize().unwrap(), false))
        );
    }

    #[test]
    fn qwen_frontmatter_falls_back_to_simple_parser_when_yaml_is_malformed() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        for (metadata, expected_disabled) in [
            ("  seed: value\nname: greeting\ndescription: ok", false),
            ("\tname: greeting\n\tdescription: ok", false),
            ("name: greeting\n\tdescription: ok", false),
            (
                "  \tname: \"greeting\"\n  \tdescription: \"say \\\"hi\\\" \\\\ ok\"",
                false,
            ),
            (
                "  seed: value\nname: greeting\ndescription: ok\nmetadata:\n  name: decoy\n  disable-model-invocation: true",
                false,
            ),
            (
                "\tname: greeting\n\tdescription: ok\n\tmetadata:\n  disable-model-invocation: true",
                false,
            ),
            (
                "metadata:\n  broken: \"unclosed\nname: greeting\ndescription: Run check: fast\ndisable-model-invocation: false",
                false,
            ),
            (
                "\tname: greeting\n\tdescription: ok\n\tdisable-model-invocation: true",
                true,
            ),
        ] {
            let skill = write_qwen_skill(root, "example-folder", metadata);
            let mut diagnostics = BTreeSet::new();
            assert_eq!(
                super::qwen_match(root, "greeting", &mut diagnostics),
                Ok(Some((skill.canonicalize().unwrap(), expected_disabled))),
                "metadata:\n{metadata}"
            );
            assert!(diagnostics.is_empty());
        }

        for rejected in [
            "\tname: greeting\n\tdescription:",
            "\tname: greeting\n\tdescription: null",
            "\tname: greeting\n\tdescription: ok\n\tdescription: null",
        ] {
            write_qwen_skill(root, "example-folder", rejected);
            assert_eq!(
                super::qwen_match(root, "greeting", &mut BTreeSet::new()),
                Ok(None),
                "rejected:\n{rejected}"
            );
        }

        let parsed = super::qwen_frontmatter(
            b"---\n\t# comment\n\t: empty-key\n\torphan line\n\tnotes:\n\ttags:\n  - \"one\"\n  - null\n  - two\n\tname: greeting\n\tdescription: \"say \\\"hi\\\" \\\\ ok\"\n\tdisable-model-invocation: true\n\tdisable-model-invocation: null\n\ttrailing:\n  nested: 1\n---\n",
            512,
        )
        .unwrap()
        .unwrap();
        assert_eq!(parsed["name"], "greeting");
        assert_eq!(parsed["description"], "say \"hi\" \\ ok");
        assert_eq!(parsed["tags"], json!(["one", "two"]));
        assert_eq!(parsed["trailing"], json!({}));
        assert!(parsed.get("disable-model-invocation").is_none());

        let eof_array =
            super::qwen_frontmatter(b"---\n\tname: greeting\n\ttags:\n  - alpha\n---\n", 256)
                .unwrap()
                .unwrap();
        assert_eq!(eof_array["tags"], json!(["alpha"]));
        assert_eq!(
            super::qwen_frontmatter(b"---\n\t@invalid\n---\n", 128),
            Ok(None)
        );
    }

    #[test]
    fn findings_preserve_filesystem_errors_and_bounded_regular_file_reads() {
        let directory = std::env::temp_dir().join(format!("asc-findings-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&directory).unwrap();
        let findings = directory.join("findings.json");
        fs::write(&findings, "[]").unwrap();
        let invalid = directory.join("invalid.json");
        fs::write(&invalid, "not JSON").unwrap();
        #[cfg(target_os = "linux")]
        {
            let fifo = directory.join("fifo");
            rustix::fs::mkfifoat(
                rustix::fs::CWD,
                &fifo,
                rustix::fs::Mode::RUSR | rustix::fs::Mode::WUSR,
            )
            .unwrap();
            assert!(super::read_findings(&fifo).is_err());
        }
        for path in [
            directory.clone(),
            directory.join("missing/../findings.json"),
            directory.join("findings.json/../findings.json"),
            directory.join("findings.json/"),
            directory.join("findings.json/."),
            invalid,
        ] {
            assert!(super::read_findings(&path).is_err(), "{}", path.display());
        }
        let mut bytes = vec![b' '; 2 * 1024 * 1024];
        bytes[..2].copy_from_slice(b"[]");
        fs::write(&findings, &bytes).unwrap();
        assert_eq!(super::read_findings(&findings).unwrap(), json!([]));
        bytes.push(b' ');
        fs::write(&findings, &bytes).unwrap();
        assert!(super::read_findings(&findings).is_err());
        fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn aggregate_commands_leave_discovery_to_daemon_and_keep_explicit_init_roots() {
        for args in [vec!["init"], vec!["scan", "--all"], vec!["check", "--all"]] {
            let argv: Vec<_> = [vec!["agent-sec-cli", "skillsec"], args].concat();
            assert_eq!(
                Cli::parse_from(argv).unwrap().request().unwrap().params["skillDirs"],
                json!([])
            );
        }
        let request = Cli::parse_from([
            "agent-sec-cli",
            "skillsec",
            "init",
            "--skill-dir",
            "/explicit/skill",
        ])
        .unwrap()
        .request()
        .unwrap();
        assert_eq!(request.params["skillDirs"], json!(["/explicit/skill"]));
    }

    #[test]
    fn export_creates_private_directories_and_preserves_existing_permissions() {
        let directory = std::env::temp_dir().join(format!("asc-export-{}", uuid::Uuid::new_v4()));
        let output = directory.join("nested/export");
        let prepare = || {
            Cli::parse_from([
                "agent-sec-cli",
                "skillsec",
                "export",
                "/skill",
                "--output",
                output.to_str().unwrap(),
            ])
            .unwrap()
            .request()
            .unwrap()
        };
        prepare();
        for path in [&directory, &directory.join("nested"), &output] {
            assert_eq!(
                fs::metadata(path).unwrap().permissions().mode() & 0o777,
                0o700
            );
        }
        for mode in [0o755, 0o775] {
            fs::set_permissions(&output, fs::Permissions::from_mode(mode)).unwrap();
            prepare();
            // Existing destinations remain subject to the daemon's permission checks.
            assert_eq!(
                fs::metadata(&output).unwrap().permissions().mode() & 0o777,
                mode
            );
        }
        fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn cli_prepares_current_commands_and_rejects_retired_or_conflicting_inputs() {
        let cli = Cli::parse_from(["agent-sec-cli", "skillsec", "init", "--no-baseline"]).unwrap();
        let request = cli.request().unwrap();
        assert_eq!(request.params["baseline"], false);
        assert_eq!(request.params["skillDirs"], json!([]));
        assert_eq!(request.params["timeoutMs"], 60_000);
        for arguments in [
            vec!["init-keys"],
            vec!["init", "--passphrase"],
            vec!["check", "/skill", "--all"],
            vec!["decide", "/skill", "--action", "allow", "--clear"],
        ] {
            let argv: Vec<_> = [vec!["agent-sec-cli", "skillsec"], arguments].concat();
            assert!(Cli::parse_from(argv).map_or(true, |cli| cli.request().is_err()));
        }
        let cli = Cli::parse_from([
            "agent-sec-cli",
            "skillsec",
            "scan",
            "/skill",
            "--scanners",
            " code-scanner, static-scanner ",
        ])
        .unwrap();
        assert_eq!(
            cli.request().unwrap().params["scanners"],
            json!(["code-scanner", "static-scanner"])
        );
    }
}
