//! Directory adapter for the existing Bash/Python code capability.

use super::finding;
use super::input::{Entry, EntryKind, ScanTree};
use crate::{Finding, ScanStatus, SkillSecError, check_deadline};
use asc_capability_code_scan::{Language, Severity};
use serde_json::json;
use std::path::Path;
use std::time::Instant;

const MAX_CODE_BYTES: u64 = 1024 * 1024;

pub(super) fn scan(tree: &ScanTree, deadline: Instant) -> Result<Vec<Finding>, SkillSecError> {
    let mut findings = Vec::new();
    for entry in &tree.entries {
        check_deadline(deadline)?;
        if entry.kind != EntryKind::File {
            continue;
        }
        let path = Path::new(&entry.path);
        let suffix = path
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("")
            .to_lowercase();
        let language = match suffix.as_str() {
            "sh" | "bash" | "zsh" | "dash" | "ksh" => Some(Language::Bash),
            "py" | "pyw" => Some(Language::Python),
            _ => match tree.read_prefix(entry, deadline) {
                Ok(bytes) => shebang(&bytes),
                Err(SkillSecError::Timeout) => return Err(SkillSecError::Timeout),
                Err(_) => None,
            },
        };
        let Some(language) = language else {
            continue;
        };
        if entry.size > MAX_CODE_BYTES {
            let mut item = error(
                entry,
                language,
                format!(
                    "file too large to scan: {} bytes > {MAX_CODE_BYTES} bytes",
                    entry.size
                ),
            );
            item.metadata
                .insert("max_file_bytes".into(), json!(MAX_CODE_BYTES));
            findings.push(item);
            continue;
        }
        let code = match tree.read(entry, MAX_CODE_BYTES, deadline) {
            Ok(bytes) => {
                if let Ok(text) = String::from_utf8(bytes) {
                    super::text_lines(&text)
                } else {
                    findings.push(error(entry, language, "failed to read file: invalid UTF-8"));
                    continue;
                }
            }
            Err(SkillSecError::Timeout) => return Err(SkillSecError::Timeout),
            Err(error_value) => {
                findings.push(error(
                    entry,
                    language,
                    format!("failed to read file: {error_value}"),
                ));
                continue;
            }
        };
        if code.trim().is_empty() {
            continue;
        }
        let result = asc_capability_code_scan::scan(&code, language, None, "regex");
        check_deadline(deadline)?;
        if !result.ok {
            findings.push(error(entry, language, result.summary));
            continue;
        }
        for item in result.findings {
            let evidence: Vec<_> = item
                .evidence
                .iter()
                .take(5)
                .map(|text| {
                    let mut output: String = text.chars().take(500).collect();
                    if text.chars().count() > 500 {
                        output.push_str("...<truncated>");
                    }
                    output
                })
                .collect();
            findings.push(finding(&item.rule_id, if item.severity == Severity::Deny { ScanStatus::Deny } else { ScanStatus::Warn },
                if item.desc_zh.is_empty() { item.desc_en } else { item.desc_zh }, Some(&entry.path),
                json!({"source":"code-scanner","language":result.language.as_str(),"engine_version":result.engine_version,"elapsed_ms":result.elapsed_ms,"evidence":evidence})));
        }
    }
    Ok(findings)
}

fn shebang(bytes: &[u8]) -> Option<Language> {
    let bytes = bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(bytes);
    let first = bytes.split(|b| *b == b'\n').next()?;
    let first = first.strip_prefix(b"#!")?;
    for token in String::from_utf8_lossy(first).split_whitespace() {
        let name = Path::new(token).file_name()?.to_str()?.to_lowercase();
        if name.starts_with("python") {
            return Some(Language::Python);
        }
        if matches!(name.as_str(), "sh" | "bash" | "zsh" | "dash" | "ksh") {
            return Some(Language::Bash);
        }
    }
    None
}

fn error(entry: &Entry, language: Language, reason: impl Into<String>) -> Finding {
    finding(
        "code-scanner-error",
        ScanStatus::Warn,
        "code-scanner could not complete this file scan",
        Some(&entry.path),
        json!({"source":"code-scanner","language":language.as_str(),"error":reason.into()}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn scans_shell_python_variants_and_dotted_shebang_scripts() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        std::fs::write(
            root.join("SKILL.md"),
            "---\nname: test\ndescription: test\n---\n",
        )
        .unwrap();
        std::fs::write(root.join("setup.bash"), "rm -rf /\n").unwrap();
        std::fs::write(root.join("hook.zsh"), "cat /etc/shadow\n").unwrap();
        std::fs::write(root.join("setup.dash"), "rm -rf /\n").unwrap();
        std::fs::write(root.join("hook.ksh"), "cat /etc/shadow\n").unwrap();
        std::fs::write(root.join("loader.pyw"), "pickle.loads(data)\n").unwrap();
        std::fs::write(
            root.join("run.v2"),
            "\u{feff}#!/usr/bin/env python3\npickle.loads(data)\n",
        )
        .unwrap();
        std::fs::write(root.join("run.v3"), "#!/bin/sh\nrm -rf /\n").unwrap();
        std::fs::write(
            root.join("hook.v4"),
            "\u{feff}#!/usr/bin/env ksh\ncat /etc/shadow\n",
        )
        .unwrap();
        std::fs::write(root.join("notes.txt"), "rm -rf /\n").unwrap();

        let deadline = Instant::now() + Duration::from_secs(10);
        let tree = ScanTree::open(&root, deadline).unwrap();
        let findings = scan(&tree, deadline).unwrap();

        let paths: std::collections::BTreeSet<&str> =
            findings.iter().filter_map(|f| f.file.as_deref()).collect();
        assert!(paths.contains("setup.bash"), "{paths:?}");
        assert!(paths.contains("hook.zsh"), "{paths:?}");
        assert!(paths.contains("setup.dash"), "{paths:?}");
        assert!(paths.contains("hook.ksh"), "{paths:?}");
        assert!(paths.contains("loader.pyw"), "{paths:?}");
        assert!(paths.contains("run.v2"), "{paths:?}");
        assert!(paths.contains("run.v3"), "{paths:?}");
        assert!(paths.contains("hook.v4"), "{paths:?}");
        assert!(!paths.contains("notes.txt"), "{paths:?}");
    }
}
