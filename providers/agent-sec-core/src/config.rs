//! Provider-owned configuration; AW treats these fields as opaque JSON.

use std::collections::BTreeMap;

use serde::Deserialize;
use serde_json::Value;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Config {
    version: u8,
    pub(super) mode: Mode,
    #[serde(default)]
    pub(super) skill: bool,
    #[serde(default)]
    pub(super) unmapped_tool: UnmappedTool,
    #[serde(default)]
    pub(super) tools: BTreeMap<String, Tool>,
    #[serde(default)]
    pub(super) prompt: Option<Prompt>,
    pub(super) pii: Option<Pii>,
    #[serde(default)]
    pub(super) violation_diagnostic: bool,
    pub(super) bash_sandbox: Option<Vec<String>>,
    #[serde(default)]
    pub(super) bash_sandbox_approval: bool,
    pub(super) session: Option<Session>,
    pub(super) session_dir: Option<SessionDir>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct SessionDir {
    pub(super) mode: Mode,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Session {
    pub(super) registry_path: std::path::PathBuf,
    #[serde(default)]
    pub(super) notify_daemon: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Pii {
    pub(super) input_mode: Mode,
    pub(super) output_mode: OutputMode,
    #[serde(default)]
    pub(super) min_severity: Severity,
    #[serde(default)]
    pub(super) output_exempt_tools: Vec<String>,
    #[serde(default)]
    pub(super) output_exempt_url_hosts: Vec<String>,
}

#[derive(Clone, Copy, Default, Deserialize, PartialEq, Eq, PartialOrd, Ord)]
#[serde(rename_all = "snake_case")]
pub(super) enum Severity {
    #[default]
    Warn,
    Deny,
}

#[derive(Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(super) enum OutputMode {
    Observe,
    ReplaceResult,
    Mask,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Prompt {
    pub(super) mode: Mode,
    // ML modes require independently verified model resources and context.
    #[serde(rename = "scan_mode")]
    _scan_mode: Fast,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Fast {
    Fast,
}

#[derive(Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(super) enum Mode {
    Observe,
    Block,
}

#[derive(Default, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum UnmappedTool {
    #[default]
    Error,
    Observe,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Tool {
    pub(super) language: Language,
    pub(super) input_pointer: String,
}

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Language {
    Bash,
    Python,
}

impl Language {
    pub(super) fn as_str(self) -> &'static str {
        match self {
            Self::Bash => "bash",
            Self::Python => "python",
        }
    }
}

impl Config {
    pub(super) fn parse(value: &Value) -> Result<Self, &'static str> {
        let config: Self = serde_json::from_value(value.clone()).map_err(|_| "invalid_config")?;
        if config.bash_sandbox_approval && config.bash_sandbox.is_none() {
            return Err("invalid_bash_sandbox_config");
        }
        if config.version != 1
            || (config.tools.is_empty()
                && !config.skill
                && config.prompt.is_none()
                && config.pii.is_none()
                && !config.violation_diagnostic
                && config.bash_sandbox.is_none()
                && config.session.is_none()
                && config.session_dir.is_none()
                && !config.bash_sandbox_approval)
            || config.session.as_ref().is_some_and(|s| {
                !s.registry_path.is_absolute()
                    || s.registry_path.file_name().is_none()
                    || s.registry_path.as_os_str().as_encoded_bytes().contains(&0)
            })
            || config.tools.len() > 128
            || (config.violation_diagnostic && !cfg!(target_os = "linux"))
            || config.pii.as_ref().is_some_and(|pii| {
                pii.output_exempt_tools.len() > 128
                    || pii.output_exempt_url_hosts.len() > 128
                    || pii
                        .output_exempt_tools
                        .iter()
                        .any(|name| !valid_tool_name(name))
                    || pii
                        .output_exempt_url_hosts
                        .iter()
                        .any(|host| !valid_host(host))
            })
        {
            return Err("invalid_config");
        }
        if config.bash_sandbox.as_ref().is_some_and(|selectors| {
            selectors.is_empty()
                || selectors.len() > 128
                || selectors
                    .iter()
                    .any(|selector| !exact_shell_selector(selector))
        }) {
            return Err("invalid_bash_sandbox_config");
        }
        for (name, tool) in &config.tools {
            if name.trim().is_empty() || name.len() > 1024 || !valid_pointer(&tool.input_pointer) {
                return Err("invalid_config");
            }
        }
        Ok(config)
    }
}

fn exact_shell_selector(selector: &str) -> bool {
    selector == "bash"
        || (selector.len() <= 256
            && !selector.contains('*')
            && !selector.chars().any(char::is_control)
            && selector
                .strip_prefix("native:")
                .and_then(|native| native.split_once(':'))
                .is_some_and(|(adapter, name)| !adapter.is_empty() && !name.is_empty()))
}

fn valid_pointer(pointer: &str) -> bool {
    if pointer.len() > 1024 || (!pointer.is_empty() && !pointer.starts_with('/')) {
        return false;
    }
    let mut chars = pointer.chars();
    while let Some(value) = chars.next() {
        if value == '~' && !matches!(chars.next(), Some('0' | '1')) {
            return false;
        }
    }
    true
}

fn valid_tool_name(name: &str) -> bool {
    (1..=256).contains(&name.len())
        && name.bytes().any(|b| b.is_ascii_alphanumeric())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.:-".contains(&b))
}

fn valid_host(host: &str) -> bool {
    host.len() <= 253
        && host
            .rsplit_once('.')
            .is_some_and(|(_, suffix)| suffix.starts_with(|c: char| c.is_ascii_lowercase()))
        && host.split('.').all(|label| {
            (1..=63).contains(&label.len())
                && !label.starts_with('-')
                && !label.ends_with('-')
                && label
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        })
}
