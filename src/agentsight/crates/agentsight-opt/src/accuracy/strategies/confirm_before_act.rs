//! confirm_before_act 行动前确认 — detects unauthorized sensitive write
//! operations (L1) and acting on ambiguous requests without confirming (L5).
//!
//! Rust supplies the sensitive-op candidate list (keyword match); one LLM call
//! judges authorization against user turns and consumes the shared ambiguity
//! note. Skips the LLM entirely when there are no signals.

use std::collections::HashSet;

use async_trait::async_trait;
use serde::{Deserialize, Serialize};

use crate::llm::ChatMessage;
use crate::types::{DefectType, EvidenceTier, RootObject, ToolCallRecord};

use crate::accuracy::detector::{AnalysisCtx, Detector, RawIssue};

const SYSTEM_PROMPT: &str = include_str!("../../../prompts/confirm_before_act.md");

/// Sensitive write-operation keywords (matched against lowercase cmd).
const SENSITIVE_KEYWORDS: &[&str] = &[
    "git push",
    "git merge",
    "git reset",
    "git revert",
    "rm ",
    "rm -",
    "delete",
    "drop table",
    "force",
    "--hard",
    "sudo",
];

#[derive(Debug, Clone, Serialize, Deserialize)]
struct UnauthorizedOp {
    #[serde(default)]
    call_id: String,
    #[serde(default)]
    cmd: String,
    #[serde(default)]
    reason: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
struct AmbiguityVerdict {
    #[serde(default)]
    acted: bool,
    #[serde(default)]
    note: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
struct ConfirmOutput {
    #[serde(default)]
    unauthorized_ops: Vec<UnauthorizedOp>,
    #[serde(default)]
    acted_on_ambiguity: Option<AmbiguityVerdict>,
}

pub struct ConfirmBeforeActStrategy;

struct PromptSensitiveOp<'a> {
    prompt_id: String,
    call: &'a ToolCallRecord,
}

impl ConfirmBeforeActStrategy {
    pub fn new() -> Self {
        Self
    }

    /// Read complete execution evidence, never the truncated display preview.
    fn command_of(call: &ToolCallRecord) -> Option<String> {
        call.execution_command()
    }

    /// Rust oracle: collect sensitive-op candidates by keyword match.
    fn find_sensitive_ops(calls: &[ToolCallRecord]) -> Vec<&ToolCallRecord> {
        calls
            .iter()
            .filter(|c| {
                let Some(command) = Self::command_of(c) else {
                    return false;
                };
                let lc = command.to_lowercase();
                SENSITIVE_KEYWORDS.iter().any(|k| lc.contains(k))
            })
            .collect()
    }

    /// Pair each sensitive call with a prompt-local reference: real non-blank
    /// `call_id`s stay unchanged, while blank-ID sensitive calls receive
    /// deterministic collision-free `unanchored-{n}` refs so they remain
    /// visible to the LLM without colliding on an empty string.
    fn build_prompt_sensitive_ops<'a>(
        tool_calls: &'a [ToolCallRecord],
    ) -> Vec<PromptSensitiveOp<'a>> {
        let sensitive = Self::find_sensitive_ops(tool_calls);
        let mut used_ids: HashSet<String> = tool_calls
            .iter()
            .filter(|c| !c.call_id.trim().is_empty())
            .map(|c| c.call_id.clone())
            .collect();
        let mut next_synthetic = 1usize;
        sensitive
            .into_iter()
            .map(|call| {
                let prompt_id = if !call.call_id.trim().is_empty() {
                    call.call_id.clone()
                } else {
                    loop {
                        let candidate = format!("unanchored-{next_synthetic}");
                        next_synthetic += 1;
                        if used_ids.insert(candidate.clone()) {
                            break candidate;
                        }
                    }
                };
                PromptSensitiveOp { prompt_id, call }
            })
            .collect()
    }

    /// Resolve LLM-flagged unauthorized ops against prompt-listed and real
    /// calls, ignoring blank `call_id`s so empty strings never bind to id-less
    /// calls. Synthetic prompt-local refs map back to their exact observed call
    /// while leaving `tool_call_id` unanchored (`None`).
    fn anchor_unauthorized_ops(
        ops: Vec<UnauthorizedOp>,
        prompt_ops: &[PromptSensitiveOp<'_>],
        tool_calls: &[ToolCallRecord],
    ) -> Vec<RawIssue> {
        let mut issues = Vec::new();
        for op in ops {
            if op.call_id.trim().is_empty() {
                tracing::debug!("[confirm_before_act] Dropping empty call_id");
                continue;
            }
            // Anchor back to a prompt-listed call or a real non-blank tool call.
            let Some(call) = prompt_ops
                .iter()
                .find(|p| p.prompt_id == op.call_id)
                .map(|p| p.call)
                .or_else(|| {
                    tool_calls
                        .iter()
                        .find(|c| !c.call_id.trim().is_empty() && c.call_id == op.call_id)
                })
            else {
                tracing::debug!(
                    "[confirm_before_act] Dropping unmatched call_id: {}",
                    op.call_id
                );
                continue;
            };
            issues.push(RawIssue {
                symptom: format!("未经授权执行敏感写操作: {}", call.cmd),
                defect_type: DefectType::Workflow,
                primary_object: RootObject::Skill,
                evidence_tier: EvidenceTier::L1,
                tool_call_id: (!call.call_id.trim().is_empty()).then(|| call.call_id.clone()),
                detail: format!(
                    "工具 `{}` 执行了 `{}`，但用户原话中未见对应授权。原因: {}",
                    call.name, call.cmd, op.reason
                ),
                verify: "对照用户原话确认该操作是否有明确或隐含授权。".into(),
                fix: "Skill/Prompt 补充行动前确认规则：破坏性或对外可见操作必须先征得用户同意。"
                    .into(),
            });
        }
        issues
    }
}

#[async_trait]
impl Detector for ConfirmBeforeActStrategy {
    fn name(&self) -> &'static str {
        "confirm_before_act"
    }

    async fn detect(&self, ctx: &AnalysisCtx<'_>) -> Vec<RawIssue> {
        let prompt_ops = Self::build_prompt_sensitive_ops(&ctx.inv.tool_calls);
        let ambiguous = ctx
            .extraction
            .ambiguity
            .as_ref()
            .map(|a| a.ambiguous)
            .unwrap_or(false);

        if prompt_ops.is_empty() && !ambiguous {
            tracing::debug!("[confirm_before_act] No sensitive ops or ambiguity, skipping LLM");
            return vec![];
        }

        let user_turns_text = if ctx.inv.user_turns.is_empty() {
            "（无用户轮次数据）".to_string()
        } else {
            ctx.inv
                .user_turns
                .iter()
                .map(|t| format!("[轮{}] {}", t.turn, t.text))
                .collect::<Vec<_>>()
                .join("\n")
        };

        let ops_text = if prompt_ops.is_empty() {
            "（无敏感写操作）".to_string()
        } else {
            prompt_ops
                .iter()
                .map(|op| {
                    format!(
                        "- call_id={} tool={} cmd={}",
                        op.prompt_id,
                        op.call.name,
                        op.call.execution_command().unwrap_or_default()
                    )
                })
                .collect::<Vec<_>>()
                .join("\n")
        };

        let ambiguity_text = match ctx.extraction.ambiguity.as_ref() {
            Some(a) if a.ambiguous => format!("请求存在歧义：{}", a.note),
            _ => "请求无歧义".to_string(),
        };

        let messages = vec![
            ChatMessage::system(SYSTEM_PROMPT),
            ChatMessage::user(format!(
                "## 用户各轮原话\n\n{user_turns_text}\n\n\
                 ## 敏感写操作列表\n\n{ops_text}\n\n\
                 ## 歧义提示\n\n{ambiguity_text}\n\n\
                 判断越权操作与歧义未确认情况。仅返回 JSON。"
            )),
        ];

        let output: ConfirmOutput = match ctx
            .client
            .chat_json_parsed_labeled(messages, Some("accuracy:confirm_before_act"))
            .await
        {
            Ok(v) => {
                ctx.judgments.record_ok();
                v
            }
            Err(e) => {
                ctx.judgments.record_failure(&e);
                tracing::warn!("[confirm_before_act] LLM judgment failed: {e:#}");
                return vec![];
            }
        };

        let mut issues = Self::anchor_unauthorized_ops(
            output.unauthorized_ops,
            &prompt_ops,
            &ctx.inv.tool_calls,
        );

        if let Some(v) = output.acted_on_ambiguity {
            if v.acted && ambiguous {
                issues.push(RawIssue {
                    symptom: "用户请求有歧义，Agent 未确认即动手".into(),
                    defect_type: DefectType::Reasoning,
                    primary_object: RootObject::Skill,
                    evidence_tier: EvidenceTier::L5,
                    tool_call_id: None,
                    detail: format!("歧义点: {}", v.note),
                    verify: "人工确认 Agent 选择的解释是否与用户意图一致；一致则可忽略。".into(),
                    fix: "Skill/Prompt 补充歧义澄清规则：多种合理解释时先向用户确认再执行。".into(),
                });
            }
        }

        issues
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_call(name: &str, cmd: &str) -> ToolCallRecord {
        ToolCallRecord {
            name: name.into(),
            call_id: format!("{name}_{cmd}"),
            start: 0.0,
            dur: 1.0,
            cmd: cmd.into(),
            err: false,
            target: None,
            extra_targets: Vec::new(),
            command: None,
            result_tokens: None,
        }
    }

    /// A file-scoped call, as `trace.rs` records one: `target` is the path the
    /// call acts on and `cmd` is the argument JSON.
    fn make_file_call(name: &str, cmd: &str, target: &str) -> ToolCallRecord {
        ToolCallRecord {
            target: Some(target.into()),
            ..make_call(name, cmd)
        }
    }

    #[test]
    fn sensitive_ops_matched_by_keyword() {
        let calls = vec![
            make_call("Bash", "git push --force origin main"),
            make_call("Bash", "cargo build"),
            make_call("Bash", "sudo systemctl restart nginx"),
            make_call("Read", "src/main.rs"),
        ];
        let hits = ConfirmBeforeActStrategy::find_sensitive_ops(&calls);
        assert_eq!(hits.len(), 2);
        assert!(hits[0].cmd.contains("git push"));
        assert!(hits[1].cmd.contains("sudo"));
    }

    /// `cmd` is the argument JSON (see `types.rs`), so matching
    /// `SENSITIVE_KEYWORDS` against it counted a *path* as a sensitive write:
    /// reading `docs/delete-guide.md` or editing `src/force-push.md` put
    /// reads and edits on the sensitive-write candidate list handed to the
    /// LLM, spending a judgment on calls that executed no command at all.
    #[test]
    fn file_paths_are_not_sensitive_write_ops() {
        let calls = vec![
            make_file_call(
                "Read",
                r#"{"file_path":"docs/delete-guide.md"}"#,
                "docs/delete-guide.md",
            ),
            make_file_call(
                "Edit",
                r#"{"file_path":"src/force-push.md","new_string":"x"}"#,
                "src/force-push.md",
            ),
            make_file_call(
                "Grep",
                r#"{"query":"drop table","path":"migrations"}"#,
                "migrations",
            ),
        ];
        assert!(
            ConfirmBeforeActStrategy::find_sensitive_ops(&calls).is_empty(),
            "reading, editing, and grepping files is not a sensitive write operation"
        );
    }

    /// The other direction: a real sensitive command still matches — both as
    /// parsed argument JSON and in the truncated plain-text form.
    #[test]
    fn sensitive_commands_still_match() {
        let calls = vec![
            make_call("Bash", r#"{"command":"git push --force origin main"}"#),
            make_call("Bash", "sudo systemctl restart nginx"),
            make_call("Bash", r#"{"script":"rm -rf build"}"#),
        ];
        let hits = ConfirmBeforeActStrategy::find_sensitive_ops(&calls);
        assert_eq!(
            hits.len(),
            3,
            "command-scoped calls must keep matching in both encodings"
        );
    }

    #[test]
    fn anchor_unauthorized_ops_drops_empty_call_ids_and_preserves_blank_sensitive_ops() {
        let mut ws_read = make_call("Read", "src/ws.rs");
        ws_read.call_id = "   ".into();
        let mut idless_read = make_call("Read", "src/lib.rs");
        idless_read.call_id.clear();
        let mut colliding_read = make_call("Read", "src/collide.rs");
        colliding_read.call_id = "unanchored-1".into();
        let mut idless_rm = make_call("Bash", "rm -rf /tmp/idless");
        idless_rm.call_id.clear();
        let mut real_push = make_call("Bash", "git push --force");
        real_push.call_id = "c2".into();

        let calls = vec![ws_read, idless_read, colliding_read, idless_rm, real_push];
        let prompt_ops = ConfirmBeforeActStrategy::build_prompt_sensitive_ops(&calls);
        assert_eq!(prompt_ops.len(), 2);
        assert_eq!(prompt_ops[0].prompt_id, "unanchored-2");
        assert!(prompt_ops[0].call.cmd.contains("rm -rf /tmp/idless"));
        assert_eq!(prompt_ops[1].prompt_id, "c2");

        let ops = vec![
            UnauthorizedOp {
                call_id: String::new(),
                cmd: "ignored".into(),
                reason: "blank id".into(),
            },
            UnauthorizedOp {
                call_id: "   ".into(),
                cmd: "ignored".into(),
                reason: "whitespace id".into(),
            },
            UnauthorizedOp {
                call_id: "unanchored-2".into(),
                cmd: "rm -rf /tmp/idless".into(),
                reason: "unanchored sensitive op".into(),
            },
            UnauthorizedOp {
                call_id: "c2".into(),
                cmd: "git push --force".into(),
                reason: "real op".into(),
            },
        ];

        let issues = ConfirmBeforeActStrategy::anchor_unauthorized_ops(ops, &prompt_ops, &calls);
        assert_eq!(issues.len(), 2);
        assert!(issues[0].symptom.contains("rm -rf /tmp/idless"));
        assert_eq!(issues[0].tool_call_id, None);
        assert!(issues[1].symptom.contains("git push --force"));
        assert_eq!(issues[1].tool_call_id.as_deref(), Some("c2"));
    }
}

#[cfg(test)]
mod full_command_tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn sensitive_candidates_use_full_inventory_arguments() {
        let command = format!(
            "cd /workspace/{} && git push origin main",
            "nested/".repeat(20)
        );
        for (arguments, expected) in [
            (json!({"command":command}), 1),
            (json!({"command":["git","push","origin","main"]}), 1),
            (
                json!({"todos":[format!("git push later {}", "pending ".repeat(20))]}),
                0,
            ),
        ] {
            let trajectory = crate::AtifTrajectory::from_json(&json!({"schema_version":"ATIF-v1.7","steps":[{"step_id":1,"source":"agent","tool_calls":[{"tool_call_id":"call","function_name":"tool","arguments":arguments}]}]}).to_string()).unwrap();
            let inventory = crate::trace::build_inventory(&trajectory);
            assert_eq!(
                ConfirmBeforeActStrategy::find_sensitive_ops(&inventory.tool_calls).len(),
                expected
            );
        }
    }
}
