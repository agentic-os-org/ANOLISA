// Copyright 2026 Alibaba Cloud
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Loading the committed scenario assets, and deciding what each side can act
//! on.
//!
//! Applicability is derived from the payload itself — can this tool message be
//! parsed as JSON, is a tools array present — never from the message role. A
//! `role: "tool"` message carrying raw Python is rejected by tokenless with a
//! JSON parse error, so counting it as "tokenless applies here" would report a
//! capability gap as a 0% compression result.

use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use serde_json::Value;

use super::{L3Error, Suite};

/// One message of an OpenAI-format conversation.
///
/// Kept as a loose map rather than a typed enum: the assets come from
/// the reference's generators, and any field this harness does not understand must
/// still survive round-tripping so both sides receive byte-identical input.
pub type Message = serde_json::Map<String, Value>;

/// Where a scenario asset came from, carried into the report so a number can be
/// traced back to the generator that produced its payload.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AssetSource {
    /// Human-readable pointer to the upstream definition.
    pub reference: String,
    /// False only for assets this repo adds on top of the reference's fixtures.
    pub headroom_native: bool,
    /// reference revision the generator ran against, when it could be read.
    pub headroom_revision: Option<String>,
    /// Whether that reference checkout had uncommitted tracked changes.
    pub headroom_dirty: Option<bool>,
}

/// A committed scenario: a conversation, plus what the reference expects of it.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Scenario {
    /// Which of the reference's suites this came from.
    pub suite: Suite,
    /// Stable identifier, unique within a suite and content type.
    pub scenario: String,
    /// the reference's own name for the scenario, when it has one.
    #[serde(default)]
    pub display_name: Option<String>,
    /// the reference's `content_type` grouping.
    pub content_type: String,
    /// the reference's own size label, e.g. "1K items".
    #[serde(default)]
    pub size_label: Option<String>,
    /// Provenance of the payload.
    pub source: AssetSource,
    /// Latency target the reference sets for this scenario, when it sets one.
    #[serde(default)]
    pub headroom_target_ms: Option<f64>,
    /// Context limit the reference pipeline is invoked with.
    pub model_limit: u64,
    /// The conversation both sides receive.
    pub messages: Vec<Message>,
    /// Tool schemas sent before the model call, when the scenario has any.
    #[serde(default)]
    pub tools: Option<Vec<Value>>,
    /// Original critical facts for capability overlays; never added to model-visible messages.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub critical_facts: Vec<String>,
}

/// Why a side cannot act on a scenario, or that it can.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Applicability {
    /// The side has at least one entry point into this payload.
    Applicable {
        /// Which entry points matched, for the report.
        entry_points: Vec<String>,
    },
    /// The side ships no compressor that accepts this payload shape.
    NoEntryPoint {
        /// Why nothing matched, in reviewer-facing terms.
        reason: String,
    },
}

impl Applicability {
    /// Whether the side can act at all.
    pub fn is_applicable(&self) -> bool {
        matches!(self, Applicability::Applicable { .. })
    }
}

impl Scenario {
    /// Indices of `role: "tool"` messages whose content parses as JSON.
    ///
    /// These are the only messages tokenless' `ResponseCompressor` can accept:
    /// the CLI rejects non-JSON stdin outright, and the production hook calls
    /// `skip()` when the payload does not parse.
    pub fn json_tool_messages(&self) -> Vec<usize> {
        self.messages
            .iter()
            .enumerate()
            .filter(|(_, m)| m.get("role").and_then(Value::as_str) == Some("tool"))
            .filter(|(_, m)| {
                m.get("content")
                    .and_then(Value::as_str)
                    .is_some_and(|c| serde_json::from_str::<Value>(c).is_ok())
            })
            .map(|(i, _)| i)
            .collect()
    }

    /// Count of `role: "tool"` messages regardless of payload shape.
    pub fn tool_message_count(&self) -> usize {
        self.messages
            .iter()
            .filter(|m| m.get("role").and_then(Value::as_str) == Some("tool"))
            .count()
    }

    /// Test-only applicability probe in no-recovery mode; the driver uses recorded entry points.
    ///
    /// # Errors
    /// Tokenizer or Runtime failures are errors, never reported as missing capability.
    #[cfg(test)]
    pub(crate) fn tokenless_applicability(&self) -> Result<Applicability, L3Error> {
        let tk = super::tokenizer::Tokenizers::load()?;
        let result = super::tokenless_side::run(self, &tk)?;
        if result.entry_points.is_empty() && !result.gap_reasons.is_empty() {
            return Ok(Applicability::NoEntryPoint {
                reason: result.gap_reasons.join("; "),
            });
        }
        Ok(self.applicability_from_entry_points(result.entry_points))
    }

    /// Explains applicability from entry points already recorded by this run.
    pub fn applicability_from_entry_points(&self, entry_points: Vec<String>) -> Applicability {
        if !entry_points.is_empty() {
            return Applicability::Applicable { entry_points };
        }
        let reason = if self.tool_message_count() > 0 {
            "no eligible production PostTool domain under the fixture tool/origin contract; \
             no recovery path was assumed from role alone"
                .to_owned()
        } else if self.tools.as_ref().is_some_and(|tools| !tools.is_empty()) {
            "BeforeModel did not select an eligible schema candidate under the current recovery contract".to_owned()
        } else {
            "no tools array and no tool messages: the payload sits in system or \
             user prose, and tokenless ships no prose compressor"
                .to_owned()
        };
        Applicability::NoEntryPoint { reason }
    }
}

/// Every scenario under `root`, across both suites, in a stable order.
///
/// # Errors
///
/// Returns [`L3Error::NoAssets`] when nothing was found, and propagates read
/// and parse failures with the offending path attached.
pub fn load_all(root: &Path) -> Result<Vec<Scenario>, L3Error> {
    let mut paths = Vec::new();
    for suite in [Suite::Pipeline, Suite::Scenario] {
        // A suite may legitimately be absent when a caller is generating a
        // partial fixture tree.  Once the suite path exists, however, every
        // enumeration failure must be surfaced.  Silently treating a
        // permission error (or an iterator error) as an empty suite can make a
        // partial report replace a previously valid one.
        collect_json(&root.join(suite.dir()), &mut paths, true)?;
    }
    if paths.is_empty() {
        return Err(L3Error::NoAssets(root.display().to_string()));
    }
    paths.sort();

    let mut out = Vec::with_capacity(paths.len());
    for path in paths {
        let text = std::fs::read_to_string(&path).map_err(|source| L3Error::AssetRead {
            path: path.display().to_string(),
            source,
        })?;
        let scenario: Scenario =
            serde_json::from_str(&text).map_err(|source| L3Error::AssetParse {
                path: path.display().to_string(),
                source,
            })?;
        out.push(scenario);
    }
    Ok(out)
}

/// Recursively gather `*.json` under `dir`.
///
/// Only a missing top-level suite is optional. Once a directory entry exists,
/// metadata and iterator errors are returned so a partially enumerated suite
/// cannot be mistaken for a complete one.
fn collect_json(dir: &Path, out: &mut Vec<PathBuf>, allow_missing: bool) -> Result<(), L3Error> {
    let entries = match std::fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(source) if allow_missing && source.kind() == std::io::ErrorKind::NotFound => {
            return Ok(())
        }
        Err(source) => {
            return Err(L3Error::AssetRead {
                path: dir.display().to_string(),
                source,
            })
        }
    };
    for entry in entries {
        let entry = entry.map_err(|source| L3Error::AssetRead {
            path: dir.display().to_string(),
            source,
        })?;
        let path = entry.path();
        let metadata = entry.metadata().map_err(|source| L3Error::AssetRead {
            path: path.display().to_string(),
            source,
        })?;
        if metadata.is_dir() {
            collect_json(&path, out, false)?;
        } else if path.extension().is_some_and(|e| e == "json") {
            out.push(path);
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn scenario_with(messages: Vec<Message>, tools: Option<Vec<Value>>) -> Scenario {
        Scenario {
            suite: Suite::Scenario,
            scenario: "t".into(),
            display_name: None,
            content_type: "text".into(),
            size_label: None,
            source: AssetSource {
                reference: "test".into(),
                headroom_native: true,
                headroom_revision: None,
                headroom_dirty: None,
            },
            headroom_target_ms: None,
            model_limit: 200_000,
            messages,
            tools,
            critical_facts: Vec::new(),
        }
    }

    fn temporary_root(name: &str) -> PathBuf {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("clock before epoch")
            .as_nanos();
        std::env::temp_dir().join(format!("tokenless-l3-{name}-{}-{nonce}", std::process::id()))
    }

    #[test]
    fn missing_optional_suite_is_ignored() {
        let root = temporary_root("missing-suite");
        let scenario_dir = root.join(Suite::Scenario.dir());
        std::fs::create_dir_all(&scenario_dir).unwrap();
        let scenario = scenario_with(vec![user_msg("fixture")], None);
        std::fs::write(
            scenario_dir.join("one.json"),
            serde_json::to_vec(&scenario).unwrap(),
        )
        .unwrap();

        let loaded = load_all(&root).unwrap();
        assert_eq!(loaded.len(), 1);
        assert_eq!(loaded[0].scenario, "t");
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn existing_suite_that_is_not_a_directory_is_an_error() {
        let root = temporary_root("not-a-directory");
        std::fs::create_dir_all(&root).unwrap();
        std::fs::write(root.join(Suite::Pipeline.dir()), b"not a directory").unwrap();

        let error = load_all(&root).unwrap_err();
        match error {
            L3Error::AssetRead { path, source } => {
                assert!(path.ends_with(Suite::Pipeline.dir()));
                assert_eq!(source.kind(), std::io::ErrorKind::NotADirectory);
            }
            other => panic!("unexpected error: {other:?}"),
        }
        std::fs::remove_dir_all(root).unwrap();
    }

    fn tool_msg(content: &str) -> Message {
        let mut m = Message::new();
        m.insert("role".into(), Value::String("tool".into()));
        m.insert("content".into(), Value::String(content.into()));
        m
    }

    fn user_msg(content: &str) -> Message {
        let mut m = Message::new();
        m.insert("role".into(), Value::String("user".into()));
        m.insert("content".into(), Value::String(content.into()));
        m
    }

    #[test]
    fn json_tool_message_is_applicable() {
        let small = scenario_with(vec![tool_msg(r#"[{"id":1}]"#)], None);
        assert!(
            !small.tokenless_applicability().unwrap().is_applicable(),
            "below the production minimum-size gate"
        );
        let payload = serde_json::to_string(
            &(0..40)
                .map(|id| serde_json::json!({"id":id, "message":"fixture evidence"}))
                .collect::<Vec<_>>(),
        )
        .unwrap();
        let s = scenario_with(vec![tool_msg(&payload)], None);
        assert!(s.tokenless_applicability().unwrap().is_applicable());
        assert_eq!(s.json_tool_messages(), vec![0]);
    }

    #[test]
    fn raw_prose_tool_message_has_no_entry_point() {
        // The role says "tool", but the payload is prose — tokenless rejects it.
        // Deciding on the role alone would report a capability gap as 0%.
        let s = scenario_with(vec![tool_msg("The API supports rate limiting.")], None);
        let applicability = s.tokenless_applicability().unwrap();
        assert!(!applicability.is_applicable());
        assert_eq!(s.tool_message_count(), 1);
        assert!(s.json_tool_messages().is_empty());
    }

    #[test]
    fn raw_python_tool_message_has_no_entry_point() {
        let s = scenario_with(vec![tool_msg("def foo(x):\n    return x + 1\n")], None);
        assert!(!s.tokenless_applicability().unwrap().is_applicable());
    }

    #[test]
    fn tools_array_alone_is_applicable() {
        // The schema scenario carries no tool messages at all; its entry point
        // is the pre-model tools array.
        let s = scenario_with(
            vec![user_msg("find the retry policy")],
            Some(vec![serde_json::json!({"type": "function"})]),
        );
        let applicability = s.tokenless_applicability().unwrap();
        assert!(applicability.is_applicable());
        match applicability {
            Applicability::Applicable { entry_points } => {
                assert!(entry_points.iter().any(|e| e.contains("compress-schema")));
            }
            Applicability::NoEntryPoint { .. } => unreachable!("asserted applicable above"),
        }
    }

    #[test]
    fn prose_only_conversation_reports_missing_prose_compressor() {
        let s = scenario_with(vec![user_msg("a long document ...")], None);
        match s.tokenless_applicability().unwrap() {
            Applicability::NoEntryPoint { reason } => {
                assert!(reason.contains("prose compressor"), "got: {reason}");
            }
            Applicability::Applicable { .. } => unreachable!("prose has no entry point"),
        }
    }

    #[test]
    fn empty_tools_array_is_not_an_entry_point() {
        let s = scenario_with(vec![user_msg("hi")], Some(vec![]));
        assert!(!s.tokenless_applicability().unwrap().is_applicable());
    }
}
