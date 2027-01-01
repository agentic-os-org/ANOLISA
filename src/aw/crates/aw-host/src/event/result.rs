//! Keep validated result effects private until the final callback.

use super::Event;
use crate::{Error, Failure, FailureAction, Invocation, StepOutput};
use aw_core::admission::AdmittedStep;
use serde_json::{json, Value};
use std::{
    sync::{
        atomic::{AtomicBool, Ordering},
        Mutex, MutexGuard,
    },
    time::Instant,
};

#[derive(Default)]
pub(super) struct Chain {
    pointers: Option<&'static [&'static str]>,
    withhold_on_fault: bool,
    withhold_unprojected: bool,
    state: Mutex<ResultState>,
    checked_predecessor: AtomicBool,
}

/// Outcome of the result writers that have run for this event.
#[derive(Clone, Default)]
pub enum ResultState {
    /// No writer has checked the result.
    #[default]
    Unchecked,
    /// The latest validated replacement, if any.
    Checked(Option<Value>),
    /// The failing step handles its own failure action.
    Withheld,
    /// The final callback must deliver the Adapter's withholding reason.
    Deferred(&'static str),
}

impl Event<'_> {
    /// Supply the Adapter's authorized result slots for structured tool output.
    pub fn with_result_pointers(mut self, pointers: &'static [&'static str]) -> Self {
        self.results.pointers = Some(pointers);
        self
    }

    /// Configure whether failed non-best-effort writers or unprojected strict writers
    /// latch fail-closed withholding across subsequent writers.
    pub fn with_result_withholding(mut self, on_fault: bool, unprojected: bool) -> Self {
        self.results.withhold_on_fault = on_fault;
        self.results.withhold_unprojected = unprojected;
        self
    }

    /// Return a consistent snapshot for native delivery.
    ///
    /// # Errors
    /// Rejects a poisoned event state.
    pub fn result_state(&self) -> Result<ResultState, Error> {
        Ok(self.results.state()?.clone())
    }

    /// Whether the current writer started with a previously checked result.
    pub fn has_checked_predecessor(&self) -> bool {
        self.results.checked_predecessor.load(Ordering::Acquire)
    }

    /// Native callbacks needed to enforce this event or open a shadow-only event.
    pub fn callback_steps(&self) -> Vec<&AdmittedStep> {
        aw_core::routes::callback_steps(
            self.host.configuration().as_value(),
            self.host.steps(),
            self.gate.event(),
        )
    }

    /// Deferred steps over this event's final retained input or result.
    pub fn shadow_steps(&self) -> impl Iterator<Item = &AdmittedStep> {
        self.steps().filter(|step| self.is_shadow(step))
    }

    /// Whether the step uses deferred shadow evaluation.
    pub fn is_shadow(&self, step: &AdmittedStep) -> bool {
        aw_core::routes::is_shadow(self.host.configuration().as_value(), step)
    }

    /// Evaluate a shadow after the caller has completed the enforcing callbacks.
    ///
    /// The local deadline reserves child cleanup within the original event budget.
    /// The native normalizer can add a bounded candidate result projection to
    /// the private Provider request after the enforcing path settles.
    /// # Errors
    /// Rejects a non-shadow step, an unknown step or a duplicate invocation.
    pub fn invoke_shadow(
        &self,
        step_id: &str,
        deadline: Instant,
        project_result: fn(&mut Value) -> Result<(), aw_provider::Error>,
    ) -> Result<Invocation, Error> {
        if !self.shadow_steps().any(|step| step.step_id == step_id) {
            return Err(Error::Invalid("step is not admitted for shadow evaluation"));
        }
        self.invoke_with_environment(
            step_id,
            None,
            deadline.min(self.deadline()),
            Some(project_result),
        )
    }
}

fn recoverable_fault(result: &Result<StepOutput, Failure>) -> bool {
    matches!(
        result,
        Err(Failure::Exit
            | Failure::IncompleteInput
            | Failure::Provider { .. }
            | Failure::Protocol(_)
            | Failure::Transport(aw_exec::Error::DeadlineExceeded))
    )
}

impl Chain {
    fn state(&self) -> Result<MutexGuard<'_, ResultState>, Error> {
        self.state
            .lock()
            .map_err(|_| Error::Invalid("result view poisoned"))
    }

    pub(super) fn begin_writer(&self) -> Result<bool, Error> {
        let state = self.state()?;
        // Settlement can change Checked to Withheld before Service sees expiry.
        self.checked_predecessor
            .store(matches!(*state, ResultState::Checked(_)), Ordering::Release);
        Ok(matches!(
            *state,
            ResultState::Withheld | ResultState::Deferred(_)
        ))
    }

    pub(super) fn settle(
        &self,
        best_effort: bool,
        has_projection: bool,
        on_error: &str,
        result: &Result<StepOutput, Failure>,
        action: Option<FailureAction>,
    ) -> Result<(), Error> {
        let mut state = self.state()?;
        if matches!(*state, ResultState::Withheld | ResultState::Deferred(_)) {
            return Ok(());
        }
        match result {
            Err(_) if action == Some(FailureAction::WithholdResult) => {
                *state = ResultState::Withheld;
            }
            Err(_) if self.withhold_on_fault && !best_effort => {
                *state = if recoverable_fault(result) {
                    ResultState::Deferred("fault")
                } else {
                    ResultState::Withheld
                };
            }
            Ok(StepOutput::Provider(_))
                if self.withhold_unprojected
                    && on_error == "withhold_result"
                    && !has_projection =>
            {
                *state = ResultState::Deferred("unprojected");
            }
            Ok(StepOutput::Provider(outcome)) => {
                let next = outcome.as_value()["effects"]
                    .as_array()
                    .and_then(|effects| effects.iter().find(|e| e["type"] == "replace_result"));
                if next.is_some() || matches!(*state, ResultState::Unchecked) {
                    *state = ResultState::Checked(next.cloned());
                }
            }
            Err(_)
                if best_effort
                    && action == Some(FailureAction::Report)
                    && recoverable_fault(result)
                    && matches!(*state, ResultState::Unchecked) =>
            {
                *state = ResultState::Checked(None);
            }
            _ => {}
        }
        Ok(())
    }

    pub(super) fn project(&self, event: &mut Value) -> Result<(), Error> {
        let state = self.state()?;
        let ResultState::Checked(Some(effect)) = &*state else {
            return Ok(());
        };
        // The original native envelope can contain additional copies of the
        // unfiltered result. Only the Adapter retains it for final adoption.
        event["native"] = json!({});
        let tool = &mut event["tool"];
        let text = &effect["text"];
        for pointer in self.pointers.unwrap_or(&[""]) {
            let slot = tool["result"]
                .pointer_mut(pointer)
                .ok_or(Error::Invalid("result slot disappeared"))?;
            *slot = text.clone();
        }
        tool["result_projection"]["text"] = text.clone();
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paired_result_views_preserve_metadata_and_exclude_native_copies() {
        let chain = Chain {
            pointers: Some(&["/content/0/text", "/details/aggregated"]),
            state: Mutex::new(ResultState::Checked(Some(
                json!({"type":"replace_result","text":"checked"}),
            ))),
            ..Default::default()
        };
        let mut event = json!({
            "native":{"tool_response":"original"},
            "tool":{
                "result":{"content":[{"type":"text","text":"original"}],
                    "details":{"aggregated":"original","status":0}},
                "result_projection":{"text":"original","status":"success"}
            }
        });
        chain.project(&mut event).unwrap();
        assert_eq!(event["native"], json!({}));
        assert_eq!(event["tool"]["result"]["content"][0]["text"], "checked");
        assert_eq!(
            event["tool"]["result"]["details"],
            json!({"aggregated":"checked","status":0})
        );
        assert_eq!(
            event["tool"]["result_projection"],
            json!({"text":"checked","status":"success"})
        );

        chain
            .settle(
                false,
                true,
                "withhold_result",
                &Err(Failure::IncompleteInput),
                Some(FailureAction::WithholdResult),
            )
            .unwrap();
        assert!(matches!(*chain.state().unwrap(), ResultState::Withheld));
    }

    #[test]
    fn fault_and_unprojected_withholding_latch_across_later_optional_writers() {
        let fault = Chain {
            withhold_on_fault: true,
            state: Mutex::new(ResultState::Checked(Some(
                json!({"type":"replace_result","text":"earlier"}),
            ))),
            ..Default::default()
        };
        fault
            .settle(
                false,
                true,
                "report",
                &Err(Failure::Exit),
                Some(FailureAction::Report),
            )
            .unwrap();
        assert!(fault.begin_writer().unwrap());
        assert!(matches!(
            *fault.state().unwrap(),
            ResultState::Deferred("fault")
        ));
        fault
            .settle(true, true, "report", &Ok(StepOutput::Skipped), None)
            .unwrap();
        assert!(matches!(
            *fault.state().unwrap(),
            ResultState::Deferred("fault")
        ));

        let media = Chain {
            withhold_unprojected: true,
            ..Default::default()
        };
        let protocol = aw_provider::Protocol::new().unwrap();
        let request = protocol
            .bind_hook_invocation(json!({
                "api_version": aw_provider::VERSION,
                "method": "invoke",
                "request_id": "req-1",
                "operation": "invoke",
                "config": {},
                "config_revision": "0".repeat(64),
                "budget_ms": 1000,
                "allowed_effects": ["observe"],
                "event": {
                    "name": "tool.after",
                    "agent": {"adapter": "codex", "binding_id": "codex", "instance_id": "inst-1"},
                    "session_id": "sess-1",
                    "tool": {"name": "echo", "native_name": "echo", "call_id": "c-1", "input": {}, "result": "media"},
                    "native": {}
                }
            }))
            .unwrap();
        let digest = request.as_value()["input_digest"].clone();
        let response = serde_json::to_vec(&json!({
            "api_version": aw_provider::VERSION,
            "request_id": "req-1",
            "status": "ok",
            "input_digest": digest,
            "effects": [{"type": "observe"}]
        }))
        .unwrap();
        let aw_provider::Reply::Invocation(outcome) =
            protocol.check_response(&request, &response).unwrap()
        else {
            panic!("expected invocation reply");
        };
        media
            .settle(
                false,
                false,
                "withhold_result",
                &Ok(StepOutput::Provider(outcome)),
                None,
            )
            .unwrap();
        assert!(media.begin_writer().unwrap());
        assert!(matches!(
            *media.state().unwrap(),
            ResultState::Deferred("unprojected")
        ));
    }
}
