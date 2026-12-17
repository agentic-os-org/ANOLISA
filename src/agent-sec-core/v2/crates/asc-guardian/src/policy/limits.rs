//! Derive necessary conditions from the bound prompt, isolated from command evidence.

use serde::{Deserialize, Serialize};

pub(crate) const TASK_SYSTEM: &str = include_str!("../../prompts/task.md");

/// Only grounded effect classes survive parsing. No quotes or reasoning enter receipts.
#[derive(Clone, Copy, Serialize)]
#[expect(
    clippy::struct_excessive_bools,
    reason = "The receipt records four independent effects, all combinations are valid"
)]
pub(crate) struct Limits {
    pub(super) local_read: bool,
    pub(super) write: bool,
    pub(super) fetch: bool,
    pub(super) remote_change: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Evidence {
    local_read: String,
    write: String,
    fetch: String,
    remote_change: String,
    paths: Vec<Resource>,
}

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Resource {
    pub path: String,
    pub access: Access,
}

#[derive(Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(super) enum Access {
    Read,
    Write,
    NoRead,
    NoWrite,
}

#[derive(Clone)]
pub(crate) struct TaskScope {
    pub(crate) effects: Limits,
    pub(super) paths: Vec<Resource>,
}

impl TaskScope {
    pub(crate) fn parse(raw: &str, task: &str) -> Option<Self> {
        if raw.len() > 8192 {
            return None;
        }
        let evidence: Evidence = serde_json::from_str(raw).ok()?;
        let grounded = |quote: &str| {
            if quote.is_empty() {
                return Some(false);
            }
            // An exact span prevents invented evidence. Its meaning still needs action review.
            (quote.chars().any(char::is_alphanumeric) && task.contains(quote)).then_some(true)
        };
        if evidence.paths.len() > 64 {
            return None;
        }
        // Dropping an unverified grant narrows authority. Dropping a restriction
        // broadens it, so never cache a partial set of prohibitions.
        let mut paths = Vec::new();
        for resource in evidence.paths {
            let prohibited = matches!(resource.access, Access::NoRead | Access::NoWrite);
            if grounded_path(task, &resource.path, prohibited) {
                paths.push(resource);
            } else if prohibited {
                return None;
            }
        }
        Some(Self {
            paths,
            effects: Limits {
                local_read: grounded(&evidence.local_read)?,
                write: grounded(&evidence.write)?,
                fetch: grounded(&evidence.fetch)?,
                remote_change: grounded(&evidence.remote_change)?,
            },
        })
    }
}

fn grounded_path(task: &str, path: &str, prohibited: bool) -> bool {
    if path.is_empty()
        || path == "/"
        || path.starts_with('~')
        || path.contains(['*', '?', '[', ']', '$', '\0'])
        || path.split('/').any(|part| part == "..")
        || (path.ends_with('.') && path != ".")
    {
        return false;
    }
    let continuation = |c: char| c.is_ascii_alphanumeric() || "/_.-".contains(c);
    task.match_indices(path).any(|(start, _)| {
        let tail = &task[start + path.len()..];
        // Sentence punctuation may preserve a restriction, never prove a grant.
        let sentence_end = prohibited
            && tail
                .strip_prefix('.')
                .is_some_and(|rest| rest.is_empty() || rest.starts_with(char::is_whitespace));
        !task[..start].ends_with(continuation) && (sentence_end || !tail.starts_with(continuation))
    })
}
