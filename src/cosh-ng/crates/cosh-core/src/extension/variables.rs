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
enum ShellEscapeMode {
    Unquoted,
    SingleQuoted,
    DoubleQuoted,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum ShellContext {
    Unquoted,
    SingleQuoted,
    AnsiCQuoted,
    DoubleQuoted,
    CommandSub { paren_depth: usize },
    ArithmeticSub { paren_depth: usize },
    BracketArithSub { bracket_depth: usize },
    Backtick,
}

struct PendingHereDoc {
    delimiter: String,
    strip_tabs: bool,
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

fn push_shell_escaped(out: &mut String, value: &str, mode: ShellEscapeMode) {
    match mode {
        ShellEscapeMode::Unquoted => {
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
        ShellEscapeMode::SingleQuoted => {
            for ch in value.chars() {
                if ch == '\'' {
                    out.push_str("'\\''");
                } else {
                    out.push(ch);
                }
            }
        }
        ShellEscapeMode::DoubleQuoted => {
            for ch in value.chars() {
                if matches!(ch, '\\' | '"' | '$' | '`') {
                    out.push('\\');
                }
                out.push(ch);
            }
        }
    }
}

/// Parse a here-doc delimiter word immediately following `<<` (and optional `-`).
/// Returns `(PendingHereDoc, consumed_bytes)` if a valid delimiter was found.
fn parse_heredoc_delimiter(after_op: &str, strip_tabs: bool) -> Option<(PendingHereDoc, usize)> {
    let mut idx = 0;
    let bytes = after_op.as_bytes();
    while idx < bytes.len() && matches!(bytes[idx], b' ' | b'\t') {
        idx += 1;
    }
    let word_start = idx;
    let mut delimiter = String::new();
    let mut in_single = false;
    let mut in_double = false;
    while idx < bytes.len() {
        let ch = after_op[idx..].chars().next()?;
        if !in_single
            && !in_double
            && matches!(
                ch,
                ' ' | '\t' | '\n' | '\r' | ';' | '&' | '|' | '<' | '>' | ')'
            )
        {
            break;
        }
        idx += ch.len_utf8();
        if in_single {
            if ch == '\'' {
                in_single = false;
            } else {
                delimiter.push(ch);
            }
        } else if in_double {
            if ch == '"' {
                in_double = false;
            } else if ch == '\\' {
                if let Some(next) = after_op[idx..].chars().next() {
                    idx += next.len_utf8();
                    delimiter.push(next);
                }
            } else {
                delimiter.push(ch);
            }
        } else {
            match ch {
                '\'' => {
                    in_single = true;
                }
                '"' => {
                    in_double = true;
                }
                '\\' => {
                    if let Some(next) = after_op[idx..].chars().next() {
                        idx += next.len_utf8();
                        delimiter.push(next);
                    }
                }
                _ => delimiter.push(ch),
            }
        }
    }
    if idx == word_start || delimiter.is_empty() {
        return None;
    }
    Some((
        PendingHereDoc {
            delimiter,
            strip_tabs,
        },
        idx,
    ))
}

/// Substitute extension template variables into a POSIX `sh -c` hook command
/// while preserving shell quoting boundaries so workspace or extension paths
/// containing shell metacharacters cannot inject arbitrary commands.
///
/// Tracks nested `$( ... )` command substitutions (including inner double
/// quotes), `#` comments, here-documents, backtick substitutions, and
/// arithmetic expansions (`$(( ))`, `(( ))`, `$[ ]`). Any path template
/// variable inside a re-parsing or line-structured context (here-doc body,
/// backtick substitution, or arithmetic expansion) fails closed to `"false"`.
fn hydrate_shell_command(command: &str, ext_path: &str, ws_path: &str) -> String {
    const EXT_VAR: &str = "${extensionPath}";
    const WS_VAR: &str = "${workspacePath}";
    const SEP_VAR: &str = "${/}";

    let mut out = String::with_capacity(command.len());
    let mut stack = vec![ShellContext::Unquoted];
    let mut pending_heredocs: std::collections::VecDeque<PendingHereDoc> =
        std::collections::VecDeque::new();
    let mut active_heredoc: Option<PendingHereDoc> = None;
    let mut at_word_start = true;
    let mut rest = command;

    while !rest.is_empty() {
        if let Some(hd) = active_heredoc.as_ref() {
            let (line, after_line, has_newline) = match rest.find('\n') {
                Some(pos) => (&rest[..pos], &rest[pos + 1..], true),
                None => (rest, "", false),
            };
            let trimmed = if hd.strip_tabs {
                line.trim_start_matches('\t')
            } else {
                line
            };
            if trimmed == hd.delimiter {
                out.push_str(line);
                if has_newline {
                    out.push('\n');
                }
                active_heredoc = pending_heredocs.pop_front();
                at_word_start = true;
                rest = after_line;
                continue;
            }
            // Refuse path template variables inside any here-doc body because a
            // newline + delimiter inside the path value can terminate the body
            // early and execute the remainder as shell commands.
            if line.contains(EXT_VAR) || line.contains(WS_VAR) {
                return "false".to_string();
            }
            out.push_str(&line.replace(SEP_VAR, "/"));
            if has_newline {
                out.push('\n');
            }
            rest = after_line;
            continue;
        }

        let top = *stack.last().unwrap_or(&ShellContext::Unquoted);
        let in_unsafe_context = stack.iter().any(|ctx| {
            matches!(
                ctx,
                ShellContext::ArithmeticSub { .. }
                    | ShellContext::BracketArithSub { .. }
                    | ShellContext::Backtick
                    | ShellContext::AnsiCQuoted
            )
        });

        if let Some(after) = rest.strip_prefix(EXT_VAR) {
            if in_unsafe_context {
                return "false".to_string();
            }
            let mode = match top {
                ShellContext::SingleQuoted => ShellEscapeMode::SingleQuoted,
                ShellContext::DoubleQuoted => ShellEscapeMode::DoubleQuoted,
                _ => ShellEscapeMode::Unquoted,
            };
            push_shell_escaped(&mut out, ext_path, mode);
            at_word_start = false;
            rest = after;
            continue;
        }
        if let Some(after) = rest.strip_prefix(WS_VAR) {
            if in_unsafe_context {
                return "false".to_string();
            }
            let mode = match top {
                ShellContext::SingleQuoted => ShellEscapeMode::SingleQuoted,
                ShellContext::DoubleQuoted => ShellEscapeMode::DoubleQuoted,
                _ => ShellEscapeMode::Unquoted,
            };
            push_shell_escaped(&mut out, ws_path, mode);
            at_word_start = false;
            rest = after;
            continue;
        }
        if let Some(after) = rest.strip_prefix(SEP_VAR) {
            out.push('/');
            at_word_start = false;
            rest = after;
            continue;
        }

        // Skip `#` comments in unquoted / command-sub contexts so `<<EOF` inside
        // a comment never registers a pending here-document.
        if at_word_start
            && matches!(
                top,
                ShellContext::Unquoted | ShellContext::CommandSub { .. }
            )
            && rest.starts_with('#')
        {
            match rest.find('\n') {
                Some(pos) => {
                    out.push_str(&rest[..=pos]);
                    rest = &rest[pos + 1..];
                    at_word_start = true;
                    if active_heredoc.is_none() {
                        active_heredoc = pending_heredocs.pop_front();
                    }
                }
                None => {
                    out.push_str(rest);
                    rest = "";
                }
            }
            continue;
        }

        // Check multi-character shell constructs before consuming a single char.
        if !matches!(top, ShellContext::SingleQuoted | ShellContext::AnsiCQuoted) {
            if let Some(after) = rest.strip_prefix("$((") {
                out.push_str("$((");
                stack.push(ShellContext::ArithmeticSub { paren_depth: 0 });
                at_word_start = false;
                rest = after;
                continue;
            }
            if let Some(after) = rest.strip_prefix("$[") {
                out.push_str("$[");
                stack.push(ShellContext::BracketArithSub { bracket_depth: 0 });
                at_word_start = false;
                rest = after;
                continue;
            }
            if let Some(after) = rest.strip_prefix("$(") {
                out.push_str("$(");
                stack.push(ShellContext::CommandSub { paren_depth: 0 });
                at_word_start = true;
                rest = after;
                continue;
            }
        }
        if matches!(
            top,
            ShellContext::Unquoted | ShellContext::CommandSub { .. }
        ) {
            if let Some(after) = rest.strip_prefix("$'") {
                out.push_str("$'");
                stack.push(ShellContext::AnsiCQuoted);
                at_word_start = false;
                rest = after;
                continue;
            }
            if let Some(after) = rest.strip_prefix("((") {
                out.push_str("((");
                stack.push(ShellContext::ArithmeticSub { paren_depth: 0 });
                at_word_start = false;
                rest = after;
                continue;
            }
        }
        if matches!(top, ShellContext::ArithmeticSub { paren_depth: 0 }) {
            if let Some(after) = rest.strip_prefix("))") {
                out.push_str("))");
                stack.pop();
                at_word_start = false;
                rest = after;
                continue;
            }
        }
        if matches!(
            top,
            ShellContext::Unquoted | ShellContext::CommandSub { .. }
        ) && rest.starts_with("<<")
            && !rest.starts_with("<<<")
        {
            let (strip_tabs, op_len) = if rest.starts_with("<<-") {
                (true, 3)
            } else {
                (false, 2)
            };
            out.push_str(&rest[..op_len]);
            rest = &rest[op_len..];
            if let Some((hd, consumed)) = parse_heredoc_delimiter(rest, strip_tabs) {
                out.push_str(&rest[..consumed]);
                rest = &rest[consumed..];
                pending_heredocs.push_back(hd);
            }
            at_word_start = false;
            continue;
        }

        let mut chars = rest.chars();
        let ch = chars.next().expect("non-empty slice has first char");
        rest = chars.as_str();

        match top {
            ShellContext::Unquoted => match ch {
                '\'' => {
                    stack.push(ShellContext::SingleQuoted);
                    at_word_start = false;
                    out.push(ch);
                }
                '"' => {
                    stack.push(ShellContext::DoubleQuoted);
                    at_word_start = false;
                    out.push(ch);
                }
                '`' => {
                    stack.push(ShellContext::Backtick);
                    at_word_start = false;
                    out.push(ch);
                }
                '\\' => {
                    at_word_start = false;
                    out.push(ch);
                    if let Some(escaped) = rest.chars().next() {
                        out.push(escaped);
                        rest = &rest[escaped.len_utf8()..];
                    }
                }
                '\n' => {
                    out.push(ch);
                    at_word_start = true;
                    if active_heredoc.is_none() {
                        active_heredoc = pending_heredocs.pop_front();
                    }
                }
                _ => {
                    at_word_start = matches!(ch, ' ' | '\t' | ';' | '&' | '|' | '(');
                    out.push(ch);
                }
            },
            ShellContext::SingleQuoted => {
                if ch == '\'' {
                    stack.pop();
                }
                at_word_start = false;
                out.push(ch);
            }
            ShellContext::AnsiCQuoted => match ch {
                '\'' => {
                    stack.pop();
                    at_word_start = false;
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
            ShellContext::DoubleQuoted => match ch {
                '"' => {
                    stack.pop();
                    at_word_start = false;
                    out.push(ch);
                }
                '`' => {
                    stack.push(ShellContext::Backtick);
                    at_word_start = false;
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
            ShellContext::Backtick => match ch {
                '`' => {
                    stack.pop();
                    at_word_start = false;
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
            ShellContext::CommandSub { paren_depth } => match ch {
                '\'' => {
                    stack.push(ShellContext::SingleQuoted);
                    at_word_start = false;
                    out.push(ch);
                }
                '"' => {
                    stack.push(ShellContext::DoubleQuoted);
                    at_word_start = false;
                    out.push(ch);
                }
                '`' => {
                    stack.push(ShellContext::Backtick);
                    at_word_start = false;
                    out.push(ch);
                }
                '\\' => {
                    at_word_start = false;
                    out.push(ch);
                    if let Some(escaped) = rest.chars().next() {
                        out.push(escaped);
                        rest = &rest[escaped.len_utf8()..];
                    }
                }
                '(' => {
                    if let Some(ShellContext::CommandSub { paren_depth: d }) = stack.last_mut() {
                        *d = paren_depth + 1;
                    }
                    at_word_start = true;
                    out.push(ch);
                }
                ')' => {
                    if paren_depth == 0 {
                        stack.pop();
                    } else if let Some(ShellContext::CommandSub { paren_depth: d }) =
                        stack.last_mut()
                    {
                        *d = paren_depth - 1;
                    }
                    at_word_start = false;
                    out.push(ch);
                }
                '\n' => {
                    out.push(ch);
                    at_word_start = true;
                    if active_heredoc.is_none() {
                        active_heredoc = pending_heredocs.pop_front();
                    }
                }
                _ => {
                    at_word_start = matches!(ch, ' ' | '\t' | ';' | '&' | '|');
                    out.push(ch);
                }
            },
            ShellContext::ArithmeticSub { paren_depth } => match ch {
                '(' => {
                    if let Some(ShellContext::ArithmeticSub { paren_depth: d }) = stack.last_mut() {
                        *d = paren_depth + 1;
                    }
                    out.push(ch);
                }
                ')' => {
                    if paren_depth > 0 {
                        if let Some(ShellContext::ArithmeticSub { paren_depth: d }) =
                            stack.last_mut()
                        {
                            *d = paren_depth - 1;
                        }
                    }
                    out.push(ch);
                }
                _ => out.push(ch),
            },
            ShellContext::BracketArithSub { bracket_depth } => match ch {
                '[' => {
                    if let Some(ShellContext::BracketArithSub { bracket_depth: d }) =
                        stack.last_mut()
                    {
                        *d = bracket_depth + 1;
                    }
                    out.push(ch);
                }
                ']' => {
                    if bracket_depth == 0 {
                        stack.pop();
                    } else if let Some(ShellContext::BracketArithSub { bracket_depth: d }) =
                        stack.last_mut()
                    {
                        *d = bracket_depth - 1;
                    }
                    out.push(ch);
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

    #[cfg(unix)]
    #[test]
    fn test_hydrate_shell_command_rejects_heredoc_and_ignores_comment_heredoc() {
        use std::process::Command;

        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("heredoc-pwned");
        let newline_payload = format!("x\nEOF\ntouch {}", marker.display());

        // Both unquoted and quoted here-docs must fail closed when a path variable
        // appears in the body, preventing newline + delimiter breakout.
        for template in [
            "cat <<EOF\n${workspacePath}\nEOF",
            "cat <<'EOF'\n${workspacePath}\nEOF",
        ] {
            let hydrated = hydrate_shell_command(template, "/opt/ext", &newline_payload);
            assert_eq!(hydrated, "false");
            let output = Command::new("sh")
                .arg("-c")
                .arg(&hydrated)
                .output()
                .expect("run sh -c");
            assert!(!output.status.success());
            assert!(
                !marker.exists(),
                "here-doc breakout executed for `{template}`"
            );
        }

        // A `<<EOF` inside a `#` comment must NOT activate here-doc mode on the next line.
        let quote_payload = format!("/tmp/a\"; touch {}; echo \"", marker.display());
        let comment_template = "# note <<EOF\nprintf '%s' \"${workspacePath}\"";
        let hydrated = hydrate_shell_command(comment_template, "/opt/ext", &quote_payload);
        let output = Command::new("sh")
            .arg("-c")
            .arg(&hydrated)
            .output()
            .expect("run sh -c");
        assert!(output.status.success(), "sh failed: {hydrated}");
        assert_eq!(String::from_utf8_lossy(&output.stdout), quote_payload);
        assert!(
            !marker.exists(),
            "comment <<EOF corrupted quoting on next line: {hydrated}"
        );
    }

    #[cfg(unix)]
    #[test]
    fn test_hydrate_shell_command_rejects_backtick_and_all_arithmetic_forms() {
        use std::process::Command;

        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("unsafe-ctx-pwned");
        let payload = format!("/tmp/$(touch {})", marker.display());

        let templates = [
            "echo `printf '[%s]' \"${workspacePath}\"`",
            "echo $(( ${workspacePath} + 0 ))",
            "(( ${workspacePath} + 0 ))",
            "echo $[ ${workspacePath} + 0 ]",
        ];

        for template in templates {
            let hydrated = hydrate_shell_command(template, "/opt/ext", &payload);
            assert_eq!(hydrated, "false", "template `{template}` must fail closed");
            for shell in ["sh", "bash"] {
                if let Ok(output) = Command::new(shell).arg("-c").arg(&hydrated).output() {
                    assert!(!output.status.success());
                }
            }
            assert!(
                !marker.exists(),
                "command injection executed for template `{template}`"
            );
        }
    }

    #[cfg(unix)]
    #[test]
    fn test_hydrate_shell_command_preserves_nested_double_quotes_in_command_sub() {
        use std::process::Command;

        let hydrated_plain =
            hydrate_shell_command(r#"cd "$(dirname "${workspacePath}")""#, "/opt/ext", "/repo");
        assert_eq!(hydrated_plain, r#"cd "$(dirname "/repo")""#);

        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("nested-pwned");
        let malicious = format!("/tmp/$(touch {})", marker.display());

        for payload in ["/repo", &malicious] {
            let hydrated = hydrate_shell_command(
                r#"echo "$(printf '[%s]' "${workspacePath}")""#,
                "/opt/ext",
                payload,
            );
            let output = Command::new("sh")
                .arg("-c")
                .arg(&hydrated)
                .output()
                .expect("run sh -c");
            assert!(output.status.success(), "sh failed: {hydrated}");
            assert_eq!(
                String::from_utf8_lossy(&output.stdout).trim_end(),
                format!("[{payload}]")
            );
            assert!(!marker.exists(), "nested command sub injection executed");
        }
    }

    #[cfg(unix)]
    #[test]
    fn test_hydrate_shell_command_handles_ansi_c_quoting() {
        use std::process::Command;

        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("ansic-pwned");
        let cmd_sub_payload = format!("/tmp/$(touch {})", marker.display());
        let semi_payload = format!("x; touch {}; :", marker.display());

        // Path variable inside $'...' fails closed.
        assert_eq!(
            hydrate_shell_command("echo $'${workspacePath}'", "/opt/ext", &cmd_sub_payload),
            "false"
        );

        // Escaped single quote (\') inside $'...' must NOT close the quote prematurely,
        // and escaped backslash (\\') MUST close it.
        let cases = [
            (
                r#"printf '%s|%s' $'it\'s' "${workspacePath}""#,
                cmd_sub_payload.as_str(),
                format!("it's|{cmd_sub_payload}"),
            ),
            (
                r#"printf '%s|%s' $'it\'s' ${workspacePath}"#,
                semi_payload.as_str(),
                format!("it's|{semi_payload}"),
            ),
            (
                r#"printf '%s' "$(printf '%s|%s' $'a\'b' ${workspacePath})""#,
                semi_payload.as_str(),
                format!("a'b|{semi_payload}"),
            ),
            (
                r#"printf '%s|%s' $'end\\' "${workspacePath}""#,
                cmd_sub_payload.as_str(),
                format!("end\\|{cmd_sub_payload}"),
            ),
        ];

        for (template, payload, expected) in cases {
            let hydrated = hydrate_shell_command(template, "/opt/ext", payload);
            if let Ok(output) = Command::new("bash").arg("-c").arg(&hydrated).output() {
                assert!(output.status.success(), "bash failed: {hydrated}");
                assert_eq!(String::from_utf8_lossy(&output.stdout), expected);
            }
            assert!(
                !marker.exists(),
                "ANSI-C quote desync executed injection for `{template}` -> `{hydrated}`"
            );
        }
    }
}
