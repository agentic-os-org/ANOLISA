use std::path::Path;

use super::config::ExtensionConfig;

/// Context values for variable substitution in extension configs.
pub struct VariableContext<'a> {
    /// Absolute path to the extension directory.
    pub extension_path: &'a Path,
    /// Current workspace / project root directory.
    pub workspace_path: &'a Path,
}

/// Perform variable substitution on all string fields in an ExtensionConfig.
///
/// Supported variables:
/// - `${extensionPath}` → extension directory absolute path
/// - `${workspacePath}` → current workspace directory
/// - `${/}` → path separator (always `/` on Linux)
pub fn hydrate_config(config: &mut ExtensionConfig, ctx: &VariableContext) {
    let ext_path = ctx.extension_path.to_string_lossy();
    let ws_path = ctx.workspace_path.to_string_lossy();

    // Hydrate skill directory paths
    for dir in &mut config.skills.0 {
        *dir = hydrate_string(dir, &ext_path, &ws_path);
    }

    // Hydrate hook commands in all hook groups
    hydrate_hook_groups(&mut config.hooks.pre_tool_use, &ext_path, &ws_path);
    hydrate_hook_groups(&mut config.hooks.post_tool_use, &ext_path, &ws_path);
    hydrate_hook_groups(&mut config.hooks.post_tool_use_failure, &ext_path, &ws_path);
    hydrate_hook_groups(&mut config.hooks.user_prompt_submit, &ext_path, &ws_path);
    hydrate_hook_groups(&mut config.hooks.session_start, &ext_path, &ws_path);
    hydrate_hook_groups(&mut config.hooks.stop, &ext_path, &ws_path);
    hydrate_hook_groups(&mut config.hooks.before_model, &ext_path, &ws_path);
    hydrate_hook_groups(&mut config.hooks.after_model, &ext_path, &ws_path);
}

fn hydrate_hook_groups(groups: &mut [super::config::HookGroup], ext_path: &str, ws_path: &str) {
    for group in groups.iter_mut() {
        for hook in group.hooks.iter_mut() {
            hook.command = hydrate_shell_command(&hook.command, ext_path, ws_path);
            // Values only: an env *name* is an identifier, and substituting a
            // path into it could synthesise a name the manifest never declared
            // and the fingerprint never covered.
            for value in hook.env.values_mut() {
                *value = hydrate_string(value, ext_path, ws_path);
            }
        }
    }
}

fn hydrate_string(s: &str, ext_path: &str, ws_path: &str) -> String {
    s.replace("${extensionPath}", ext_path)
        .replace("${workspacePath}", ws_path)
        .replace("${/}", "/")
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum ShellQuoteState {
    Unquoted,
    SingleQuoted,
    DoubleQuoted,
}

fn is_shell_safe_unquoted(value: &str) -> bool {
    !value.is_empty()
        && value.bytes().all(|b| {
            b.is_ascii_alphanumeric()
                || matches!(
                    b,
                    b'_' | b'.' | b'/' | b':' | b'@' | b'%' | b'+' | b',' | b'-'
                )
        })
}

fn push_shell_escaped(out: &mut String, value: &str, state: ShellQuoteState) {
    match state {
        ShellQuoteState::Unquoted => {
            if is_shell_safe_unquoted(value) {
                out.push_str(value);
            } else {
                out.push('\'');
                for ch in value.chars() {
                    if ch == '\'' {
                        out.push_str("'\\''");
                    } else {
                        out.push(ch);
                    }
                }
                out.push('\'');
            }
        }
        ShellQuoteState::SingleQuoted => {
            for ch in value.chars() {
                if ch == '\'' {
                    out.push_str("'\\''");
                } else {
                    out.push(ch);
                }
            }
        }
        ShellQuoteState::DoubleQuoted => {
            for ch in value.chars() {
                if matches!(ch, '\\' | '"' | '$' | '`') {
                    out.push('\\');
                }
                out.push(ch);
            }
        }
    }
}

/// Substitute extension template variables into a POSIX `sh -c` hook command
/// while preserving shell quoting boundaries so workspace or extension paths
/// containing shell metacharacters cannot inject arbitrary commands.
fn hydrate_shell_command(command: &str, ext_path: &str, ws_path: &str) -> String {
    const EXT_VAR: &str = "${extensionPath}";
    const WS_VAR: &str = "${workspacePath}";
    const SEP_VAR: &str = "${/}";

    let mut out = String::with_capacity(command.len());
    let mut state = ShellQuoteState::Unquoted;
    let mut rest = command;

    while !rest.is_empty() {
        if let Some(after) = rest.strip_prefix(EXT_VAR) {
            push_shell_escaped(&mut out, ext_path, state);
            rest = after;
            continue;
        }
        if let Some(after) = rest.strip_prefix(WS_VAR) {
            push_shell_escaped(&mut out, ws_path, state);
            rest = after;
            continue;
        }
        if let Some(after) = rest.strip_prefix(SEP_VAR) {
            out.push('/');
            rest = after;
            continue;
        }

        let mut chars = rest.chars();
        let ch = chars.next().expect("non-empty slice has first char");
        rest = chars.as_str();

        match state {
            ShellQuoteState::Unquoted => match ch {
                '\'' => {
                    state = ShellQuoteState::SingleQuoted;
                    out.push(ch);
                }
                '"' => {
                    state = ShellQuoteState::DoubleQuoted;
                    out.push(ch);
                }
                '\\' => {
                    out.push(ch);
                    if let Some(escaped) = rest.chars().next() {
                        out.push(escaped);
                        rest = &rest[escaped.len_utf8()..];
                    }
                }
                _ => out.push(ch),
            },
            ShellQuoteState::SingleQuoted => {
                if ch == '\'' {
                    state = ShellQuoteState::Unquoted;
                }
                out.push(ch);
            }
            ShellQuoteState::DoubleQuoted => match ch {
                '"' => {
                    state = ShellQuoteState::Unquoted;
                    out.push(ch);
                }
                '\\' => {
                    out.push(ch);
                    if let Some(escaped) = rest.chars().next() {
                        out.push(escaped);
                        rest = &rest[escaped.len_utf8()..];
                    }
                }
                _ => out.push(ch),
            },
        }
    }

    out
}

#[cfg(test)]
mod tests {
    use std::path::PathBuf;

    use super::*;

    #[test]
    fn test_hydrate_extension_path() {
        let result = hydrate_string(
            "${extensionPath}/hooks/check.sh",
            "/home/user/.copilot-shell/extensions/my-ext",
            "/workspace",
        );
        assert_eq!(
            result,
            "/home/user/.copilot-shell/extensions/my-ext/hooks/check.sh"
        );
    }

    #[test]
    fn test_hydrate_workspace_path() {
        let result = hydrate_string("${workspacePath}/.cache", "/ext", "/home/user/project");
        assert_eq!(result, "/home/user/project/.cache");
    }

    #[test]
    fn test_hydrate_path_separator() {
        let result = hydrate_string("a${/}b${/}c", "/ext", "/ws");
        assert_eq!(result, "a/b/c");
    }

    #[test]
    fn test_hydrate_multiple_vars() {
        let result = hydrate_string(
            "${extensionPath}${/}scripts${/}run.sh --dir=${workspacePath}",
            "/opt/ext",
            "/home/user/proj",
        );
        assert_eq!(result, "/opt/ext/scripts/run.sh --dir=/home/user/proj");
    }

    #[test]
    fn test_hydrate_config_full() {
        let json = r#"{
            "name": "test",
            "skills": ["${extensionPath}/skills", "${extensionPath}/extra"],
            "hooks": {
                "PreToolUse": [
                    {
                        "hooks": [
                            {"type": "command", "command": "${extensionPath}/hooks/pre.sh --ws=${workspacePath}"}
                        ]
                    }
                ]
            }
        }"#;
        let mut config: ExtensionConfig = serde_json::from_str(json).unwrap();
        let ctx = VariableContext {
            extension_path: &PathBuf::from("/opt/ext"),
            workspace_path: &PathBuf::from("/workspace"),
        };
        hydrate_config(&mut config, &ctx);

        assert_eq!(config.skills.0, vec!["/opt/ext/skills", "/opt/ext/extra"]);
        assert_eq!(
            config.hooks.pre_tool_use[0].hooks[0].command,
            "/opt/ext/hooks/pre.sh --ws=/workspace"
        );
    }

    #[test]
    fn hydrates_hook_env_values_but_never_names() {
        let json = r#"{
            "name": "test",
            "hooks": {
                "PreToolUse": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": "run.sh",
                                "env": {
                                    "CACHE_DIR": "${workspacePath}/.cache",
                                    "${extensionPath}": "literal-name"
                                }
                            }
                        ]
                    }
                ]
            }
        }"#;
        let mut config: ExtensionConfig = serde_json::from_str(json).unwrap();
        let ctx = VariableContext {
            extension_path: &PathBuf::from("/opt/ext"),
            workspace_path: &PathBuf::from("/workspace"),
        };
        hydrate_config(&mut config, &ctx);

        let env = &config.hooks.pre_tool_use[0].hooks[0].env;
        assert_eq!(env.get("CACHE_DIR").unwrap(), "/workspace/.cache");
        // Names are identifiers: substitution there could synthesise a name the
        // manifest never declared and the fingerprint never covered.
        assert!(env.contains_key("${extensionPath}"));
    }

    #[test]
    fn test_no_vars_unchanged() {
        let result = hydrate_string("plain command", "/ext", "/ws");
        assert_eq!(result, "plain command");
    }

    #[test]
    fn hydrate_shell_command_quotes_unquoted_metacharacters() {
        let cmd = hydrate_shell_command(
            "${extensionPath}/hooks/pre.sh --ws=${workspacePath}",
            "/opt/ext dir",
            "/tmp/ws$(id);touch /tmp/pwn",
        );
        assert_eq!(
            cmd,
            "'/opt/ext dir'/hooks/pre.sh --ws='/tmp/ws$(id);touch /tmp/pwn'"
        );
    }

    #[test]
    fn hydrate_shell_command_escapes_inside_double_quotes() {
        let cmd = hydrate_shell_command(
            "\"${extensionPath}/run.sh\" --ws \"${workspacePath}\"",
            "/opt/ext",
            "/tmp/a\"b$(id)`whoami`$HOME\\c",
        );
        assert_eq!(
            cmd,
            "\"/opt/ext/run.sh\" --ws \"/tmp/a\\\"b\\$(id)\\`whoami\\`\\$HOME\\\\c\""
        );
    }

    #[test]
    fn hydrate_shell_command_escapes_inside_single_quotes() {
        let cmd = hydrate_shell_command(
            "'${extensionPath}/run.sh' '${workspacePath}'",
            "/opt/ext",
            "/tmp/a'b;id#'c",
        );
        assert_eq!(cmd, "'/opt/ext/run.sh' '/tmp/a'\\''b;id#'\\''c'");
    }

    #[test]
    fn hydrate_shell_command_prevents_second_order_substitution() {
        let cmd = hydrate_shell_command(
            "printf '%s' ${extensionPath}",
            "/tmp/${workspacePath}",
            "/real/workspace",
        );
        assert_eq!(cmd, "printf '%s' '/tmp/${workspacePath}'");
    }

    #[cfg(unix)]
    #[test]
    fn hydrate_shell_command_blocks_injection_under_sh() {
        use std::process::Command;

        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("injected");
        let payloads = [
            format!("/tmp/ws; touch {}", marker.display()),
            format!("/tmp/ws$(touch {})", marker.display()),
            format!("/tmp/ws`touch {}`", marker.display()),
            format!("/tmp/ws' ; touch {} ; '", marker.display()),
            format!("/tmp/ws\" ; touch {} ; \"", marker.display()),
            format!("/tmp/ws\ntouch {}", marker.display()),
        ];
        let templates = [
            "printf '%s' ${workspacePath}",
            "printf '%s' \"${workspacePath}\"",
            "printf '%s' '${workspacePath}'",
        ];

        for payload in &payloads {
            for template in &templates {
                let hydrated = hydrate_shell_command(template, "/opt/ext", payload);
                let output = Command::new("sh")
                    .arg("-c")
                    .arg(&hydrated)
                    .output()
                    .expect("run sh -c");
                assert!(
                    output.status.success(),
                    "sh failed for template `{template}` with payload `{payload}` -> `{hydrated}`"
                );
                assert_eq!(
                    String::from_utf8_lossy(&output.stdout),
                    *payload,
                    "shell altered literal value for `{hydrated}`"
                );
                assert!(
                    !marker.exists(),
                    "command injection executed for template `{template}` -> `{hydrated}`"
                );
            }
        }
    }
}
