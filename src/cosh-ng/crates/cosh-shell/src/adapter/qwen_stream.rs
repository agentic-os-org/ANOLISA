use std::sync::{Arc, Mutex};

use serde_json::Value;

use crate::types::{AgentEvent, QuestionSelectionMode};

use super::claude_stream::ClaudeStreamParser;
use super::AdapterError;

pub(super) struct QwenStreamParser {
    run_id: String,
    inner: ClaudeStreamParser,
    pending_text_prefix: String,
    pending_synthetic_question: Option<String>,
}

impl QwenStreamParser {
    pub(super) fn new(run_id: String, session_state: Option<Arc<Mutex<Option<String>>>>) -> Self {
        Self {
            run_id: run_id.clone(),
            inner: ClaudeStreamParser::new(run_id, session_state),
            pending_text_prefix: String::new(),
            pending_synthetic_question: None,
        }
    }

    pub(super) fn parse_line(&mut self, line: &str) -> Vec<AgentEvent> {
        let events = self.inner.parse_line(line);
        let mut localized = Vec::new();
        for event in events {
            localized.extend(self.localize_event(event));
        }
        localized
    }

    pub(super) fn finish(
        &mut self,
        sink: &mut dyn FnMut(AgentEvent) -> Result<(), AdapterError>,
    ) -> Result<(), AdapterError> {
        let mut collected = Vec::new();
        self.inner.finish(&mut |event| {
            collected.push(event);
            Ok(())
        })?;
        for event in collected {
            for event in self.localize_event(event) {
                sink(event)?;
            }
        }
        if let Some(event) = self.flush_pending_text_prefix() {
            sink(event)?;
        }
        if let Some(text) = self.pending_synthetic_question.take() {
            sink(AgentEvent::TextDelta {
                run_id: self.run_id.clone(),
                text: format!("{text}\n\n[debug: failed to parse COSH_QUESTION JSON]"),
            })?;
        }
        Ok(())
    }

    fn flush_pending_text_prefix(&mut self) -> Option<AgentEvent> {
        if self.pending_text_prefix.is_empty() {
            return None;
        }
        Some(AgentEvent::TextDelta {
            run_id: self.run_id.clone(),
            text: std::mem::take(&mut self.pending_text_prefix),
        })
    }

    fn localize_event(&mut self, event: AgentEvent) -> Vec<AgentEvent> {
        match event {
            AgentEvent::StatusChanged {
                run_id,
                phase,
                message,
            } => vec![AgentEvent::StatusChanged {
                run_id,
                phase,
                message: self.localize_status_message(&message),
            }],
            event @ AgentEvent::EcsTrialState { .. } => vec![event],
            AgentEvent::TextDelta { run_id, text } => self.localize_text_delta(run_id, text),
            AgentEvent::AgentCompleted { run_id, .. } => {
                let mut events = Vec::with_capacity(2);
                if let Some(flushed) = self.flush_pending_text_prefix() {
                    events.push(flushed);
                }
                events.push(AgentEvent::AgentCompleted {
                    run_id,
                    summary: "analysis completed".to_string(),
                });
                events
            }
            AgentEvent::AgentFailed {
                run_id,
                error,
                error_code,
                max_turns,
            } => {
                let mut events = Vec::with_capacity(2);
                if let Some(flushed) = self.flush_pending_text_prefix() {
                    events.push(flushed);
                }
                events.push(AgentEvent::AgentFailed {
                    run_id,
                    error: error
                        .replace("Claude Code", "model")
                        .replace("Claude", "model")
                        .replace("claude-code", "model")
                        .replace("claude code", "model"),
                    error_code,
                    max_turns,
                });
                events
            }
            other => {
                let mut events = Vec::with_capacity(2);
                if let Some(flushed) = self.flush_pending_text_prefix() {
                    events.push(flushed);
                }
                events.push(other);
                events
            }
        }
    }

    fn localize_text_delta(&mut self, run_id: String, text: String) -> Vec<AgentEvent> {
        let marker = "COSH_QUESTION:";
        let Some(pending) = self.pending_synthetic_question.as_mut() else {
            let text = if self.pending_text_prefix.is_empty() {
                text
            } else {
                let mut combined = std::mem::take(&mut self.pending_text_prefix);
                combined.push_str(&text);
                combined
            };
            let Some((prefix, suffix)) = text.split_once(marker) else {
                let (emit, held) = split_possible_marker_prefix(&text, marker);
                self.pending_text_prefix = held.to_string();
                return if emit.is_empty() {
                    Vec::new()
                } else {
                    vec![AgentEvent::TextDelta {
                        run_id,
                        text: emit.to_string(),
                    }]
                };
            };
            let mut events = Vec::new();
            if !prefix.is_empty() {
                events.push(AgentEvent::TextDelta {
                    run_id: run_id.clone(),
                    text: prefix.to_string(),
                });
            }
            self.pending_synthetic_question = Some(format!("{marker}{suffix}"));
            return self.parse_pending_synthetic_question(run_id, events);
        };

        pending.push_str(&text);
        self.parse_pending_synthetic_question(run_id, Vec::new())
    }

    fn parse_pending_synthetic_question(
        &mut self,
        run_id: String,
        mut events: Vec<AgentEvent>,
    ) -> Vec<AgentEvent> {
        let Some(buffer) = self.pending_synthetic_question.as_ref() else {
            return events;
        };
        match complete_json_after_marker(buffer) {
            SyntheticQuestionJson::Incomplete => events,
            SyntheticQuestionJson::Complete(_) => {
                if let Some(event) = synthetic_question_from_text(&run_id, buffer) {
                    events.push(event);
                    self.pending_synthetic_question = None;
                }
                events
            }
        }
    }

    fn localize_status_message(&self, message: &str) -> String {
        message
            .replace("Claude Code", "model")
            .replace("Claude", "model")
            .replace("claude-code", "model")
            .replace("claude code", "model")
    }
}

fn split_possible_marker_prefix<'a>(text: &'a str, marker: &str) -> (&'a str, &'a str) {
    let held_len = (1..marker.len())
        .rev()
        .find(|len| text.ends_with(&marker[..*len]))
        .unwrap_or(0);
    if held_len == 0 {
        return (text, "");
    }
    text.split_at(text.len() - held_len)
}

fn synthetic_question_from_text(run_id: &str, text: &str) -> Option<AgentEvent> {
    let json_text = match complete_json_after_marker(text) {
        SyntheticQuestionJson::Complete(json_text) => json_text,
        SyntheticQuestionJson::Incomplete => return None,
    };
    let value: Value = serde_json::from_str(json_text).ok()?;
    synthetic_question_from_value(run_id, &value)
}

fn synthetic_question_from_value(run_id: &str, value: &Value) -> Option<AgentEvent> {
    let question = value.get("question")?.as_str()?.to_string();
    let options = value
        .get("options")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(|item| {
                    item.as_str()
                        .map(ToString::to_string)
                        .or_else(|| option_label(item))
                })
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    let allow_free_text = bool_field(value, "allow_free_text")
        .or_else(|| bool_field(value, "allowFreeText"))
        .unwrap_or(options.is_empty());
    let selection_mode = if bool_field(value, "multi_select")
        .or_else(|| bool_field(value, "multiSelect"))
        .unwrap_or(false)
    {
        QuestionSelectionMode::Multiple
    } else {
        QuestionSelectionMode::Single
    };

    Some(AgentEvent::UserQuestion {
        run_id: run_id.to_string(),
        provider_request_id: None,
        question,
        options,
        allow_free_text,
        selection_mode,
    })
}

enum SyntheticQuestionJson<'a> {
    Complete(&'a str),
    Incomplete,
}

fn complete_json_after_marker(text: &str) -> SyntheticQuestionJson<'_> {
    let Some((_, after_marker)) = text.split_once("COSH_QUESTION:") else {
        return SyntheticQuestionJson::Incomplete;
    };
    let Some(start_rel) = after_marker.find('{') else {
        return SyntheticQuestionJson::Incomplete;
    };
    let json_start = text.len() - after_marker.len() + start_rel;
    let mut depth = 0_i32;
    let mut in_string = false;
    let mut escaped = false;

    for (offset, ch) in text[json_start..].char_indices() {
        if in_string {
            if escaped {
                escaped = false;
            } else if ch == '\\' {
                escaped = true;
            } else if ch == '"' {
                in_string = false;
            }
            continue;
        }

        match ch {
            '"' => in_string = true,
            '{' => depth += 1,
            '}' => {
                depth -= 1;
                if depth == 0 {
                    let end = json_start + offset + ch.len_utf8();
                    return SyntheticQuestionJson::Complete(text[json_start..end].trim());
                }
            }
            _ => {}
        }
    }

    SyntheticQuestionJson::Incomplete
}

fn option_label(value: &Value) -> Option<String> {
    value
        .get("label")
        .or_else(|| value.get("title"))
        .or_else(|| value.get("value"))
        .and_then(Value::as_str)
        .map(ToString::to_string)
}

fn bool_field(value: &Value, key: &str) -> Option<bool> {
    value.get(key).and_then(Value::as_bool)
}

#[cfg(test)]
mod tests;
