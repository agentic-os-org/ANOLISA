//! Check explicit tool paths against the session directory before execution.

mod shell;

use crate::{config::Session, session};
use serde_json::Value;
use std::borrow::Cow;
use std::fs;
use std::io::ErrorKind;
use std::path::{Component, Path, PathBuf};

const INVALID_CWD: &str = "invalid_session_cwd";
const INVALID_PATH: &str = "invalid_tool_path";
const WORKDIR: [&str; 3] = ["workdir", "cwd", "working_directory"];

pub(super) fn escapes(request: &Value, session: Option<&Session>) -> Result<bool, &'static str> {
    let event = &request["event"];
    let bound = session
        .map(|config| session::active_cwd(config, event, &request["identity"]))
        .transpose()?
        .flatten();
    let cwd = event
        .get("cwd")
        .map(|v| directory(v.as_str()))
        .transpose()?;
    let root = match bound {
        Some(path) => directory(Some(&path))?,
        None => cwd.clone().ok_or(INVALID_CWD)?,
    };
    let cwd = cwd.as_deref().unwrap_or(&root);
    if !cwd.starts_with(&root) {
        return Ok(true);
    }
    let tool = &event["tool"];
    let input = tool.get("input").ok_or("invalid_tool_input")?;
    let shell = matches!(tool["name"].as_str(), Some("bash" | "shell"));
    inspect(input, &root, cwd, false, shell)
}

fn directory(value: Option<&str>) -> Result<PathBuf, &'static str> {
    let path = Path::new(value.ok_or(INVALID_CWD)?);
    if !path.is_absolute() {
        return Err(INVALID_CWD);
    }
    let path = path.canonicalize().map_err(|_| INVALID_CWD)?;
    path.is_dir().then_some(path).ok_or(INVALID_CWD)
}

fn path_field(key: &str) -> bool {
    matches!(
        key,
        "path"
            | "paths"
            | "file_path"
            | "filepath"
            | "file"
            | "files"
            | "target_file"
            | "target_path"
            | "source"
            | "source_path"
            | "destination"
            | "dest"
            | "dest_path"
            | "from"
            | "to"
            | "directory"
            | "dir"
            | "root"
    )
}

fn inspect(
    value: &Value,
    root: &Path,
    base: &Path,
    path: bool,
    command: bool,
) -> Result<bool, &'static str> {
    match value {
        Value::Object(fields) => {
            // Resolve overrides before siblings, independent of map order.
            let mut cwd = None;
            for key in WORKDIR {
                if let Some(dir) = fields.get(key).filter(|v| !v.is_null()) {
                    let dir = dir.as_str().filter(|s| !s.is_empty()).ok_or(INVALID_PATH)?;
                    let Some(resolved) = resolve(root, base, dir)? else {
                        return Ok(true);
                    };
                    if cwd.as_ref().is_some_and(|other| other != &resolved) {
                        return Err(INVALID_PATH);
                    }
                    cwd = Some(resolved);
                }
            }
            let cwd = cwd.as_deref().unwrap_or(base);
            for (key, item) in fields {
                let is_path =
                    path_field(key) || (key == "url" && item.as_str().is_some_and(is_file_uri));
                let is_command = matches!(key.as_str(), "command" | "cmd")
                    || (command && matches!(key.as_str(), "args" | "argv" | "script"));
                if inspect(item, root, cwd, is_path, is_command)? {
                    return Ok(true);
                }
            }
        }
        Value::Array(items) => {
            if command && items.iter().all(Value::is_string) {
                return shell::argv_escapes(items.iter().filter_map(Value::as_str), root, base, 0);
            }
            for item in items {
                if inspect(item, root, base, path, command)? {
                    return Ok(true);
                }
            }
        }
        Value::String(text) if command => return shell::escapes(text, root, base, 0),
        Value::String(text) if path => return outside(root, base, text),
        _ => {}
    }
    Ok(false)
}

fn is_file_uri(text: &str) -> bool {
    text.get(..5)
        .is_some_and(|s| s.eq_ignore_ascii_case("file:"))
}

fn outside(root: &Path, cwd: &Path, text: &str) -> Result<bool, &'static str> {
    if !is_file_uri(text)
        && text.split_once("://").is_some_and(|(scheme, _)| {
            scheme.starts_with(|c: char| c.is_ascii_alphabetic())
                && scheme
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"+.-".contains(&b))
        })
    {
        return Ok(false);
    }
    Ok(resolve(root, cwd, text)?.is_none())
}

fn local_path(text: &str) -> Result<Cow<'_, str>, &'static str> {
    if !is_file_uri(text) {
        return Ok(Cow::Borrowed(text));
    }
    let mut path = &text[5..];
    if let Some(rest) = path.strip_prefix("//") {
        let (host, _) = rest.split_once('/').ok_or(INVALID_PATH)?;
        if !host.is_empty() && !host.eq_ignore_ascii_case("localhost") {
            return Err(INVALID_PATH);
        }
        path = &rest[host.len()..];
    }
    let mut bytes = path.bytes();
    let mut decoded = Vec::with_capacity(path.len());
    while let Some(byte) = bytes.next() {
        if byte == b'%' {
            let mut digit = || {
                bytes
                    .next()
                    .and_then(|b| char::from(b).to_digit(16))
                    .ok_or(INVALID_PATH)
            };
            decoded.push((digit()? * 16 + digit()?) as u8);
        } else {
            decoded.push(byte);
        }
    }
    String::from_utf8(decoded)
        .map(Cow::Owned)
        .map_err(|_| INVALID_PATH)
}

// Keep the lexical and physical walks separate. A link can change the meaning
// of the next "..", even if the final file has yet to be created.
fn resolve(root: &Path, cwd: &Path, text: &str) -> Result<Option<PathBuf>, &'static str> {
    let text = local_path(text)?;
    if text.starts_with("~/") || text == "~" {
        return Ok(None);
    }
    let path = Path::new(text.as_ref());
    let mut resolved = if path.is_absolute() {
        PathBuf::from("/")
    } else {
        cwd.to_owned()
    };
    let mut lexical = resolved.clone();
    for component in path.components() {
        match component {
            Component::ParentDir => {
                if lexical == root || resolved == root {
                    return Ok(None);
                }
                lexical.pop();
                resolved.pop();
            }
            Component::Normal(name) => {
                lexical.push(name);
                let was_inside = resolved.starts_with(root);
                resolved.push(name);
                match fs::symlink_metadata(&resolved) {
                    Ok(meta) if meta.is_symlink() => {
                        resolved = match resolved.canonicalize() {
                            Ok(target) => target,
                            // An unresolved link is not a safe new file.
                            Err(e) if e.kind() == ErrorKind::NotFound => return Ok(None),
                            Err(_) => return Err(INVALID_PATH),
                        };
                        if was_inside && !resolved.starts_with(root) {
                            return Ok(None);
                        }
                    }
                    Ok(_) => {}
                    Err(e) if e.kind() == ErrorKind::NotFound => {}
                    Err(_) => return Err(INVALID_PATH),
                }
            }
            _ => {}
        }
    }
    Ok(resolved.starts_with(root).then_some(resolved))
}
