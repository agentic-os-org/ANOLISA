//! Compare two saved diagnostics without consulting the current machine.

use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::fs::File;
use std::io::BufReader;
use std::path::Path;

#[derive(Deserialize)]
struct Check {
    recommendations: Vec<Finding>,
    // Require a check object even for an empty selection. The score and rule
    // count describe the entire scan and do not identify its visible rows.
    #[serde(flatten)]
    _summary: Summary,
}

#[derive(Deserialize)]
struct Summary {
    #[serde(rename = "score")]
    _score: u64,
    #[serde(rename = "total_checked")]
    _total_checked: u64,
}

#[derive(Deserialize)]
struct Finding {
    param: String,
    #[serde(flatten)]
    advice: Advice,
}

// Compare the decision, excluding human-readable explanations and host details.
#[derive(Deserialize, Serialize, PartialEq)]
struct Advice {
    current: String,
    recommended: String,
    category: String,
    subcategory: String,
    confidence: String,
    writable: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    skip_reason: Option<String>,
}

fn read_report(path: &Path) -> Result<BTreeMap<String, Advice>> {
    let file = File::open(path)?;
    let report: Check = serde_json::from_reader(BufReader::new(file))?;
    let mut entries = BTreeMap::new();
    for Finding { param, advice } in report.recommendations {
        ensure!(!param.trim().is_empty(), "empty recommendation parameter");
        // These names come from check, not CLI aliases. Case and punctuation
        // can distinguish two devices, even within the same report.
        match entries.entry(param) {
            std::collections::btree_map::Entry::Vacant(entry) => {
                entry.insert(advice);
            }
            std::collections::btree_map::Entry::Occupied(entry) => {
                anyhow::bail!("duplicate recommendation for {}", entry.key());
            }
        }
    }
    Ok(entries)
}

/// Report only recommendation changes, keyed by the exact parameter name.
///
/// # Errors
/// Reject unreadable files, malformed check reports and ambiguous identities
/// before the caller publishes any output.
pub(super) fn compare(before: &Path, after: &Path) -> Result<(Value, i32)> {
    let load = |path: &Path| {
        read_report(path).with_context(|| format!("cannot compare check report {}", path.display()))
    };
    let previous = load(before)?;
    let mut added = load(after)?;
    let mut removed = BTreeMap::new();
    let mut changed = BTreeMap::new();
    for (param, old) in previous {
        match added.remove(&param) {
            None => {
                removed.insert(param, old);
            }
            Some(new) if new != old => {
                changed.insert(param, json!({"before": old, "after": new}));
            }
            Some(_) => {}
        }
    }
    let different = !added.is_empty() || !removed.is_empty() || !changed.is_empty();
    let output = json!({"added": added, "removed": removed, "changed": changed});
    Ok((output, i32::from(different)))
}
