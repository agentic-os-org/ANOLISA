//! In auto mode only a matching positive review can skip native confirmation.

use super::DaemonAuthorizationClient;
use asc_daemon_protocol::{
    DaemonRequest, DaemonResponse,
    guardian::{Mode, Outcome, Review, ReviewResult},
    method,
};

fn call(
    client: &DaemonAuthorizationClient,
    method: &str,
    params: impl serde::Serialize,
) -> Option<serde_json::Value> {
    let request = DaemonRequest {
        method: method.into(),
        params: serde_json::to_value(params).ok()?,
        compatibility: None,
        trace_context: None,
    };
    match asc_daemon_client::call(&client.socket, &request, client.timeout).ok()? {
        DaemonResponse::Success(response) => Some(response.result),
        DaemonResponse::Error(_) => None,
    }
}

#[derive(Debug, PartialEq, Eq)]
pub(super) enum Action {
    Allow,
    Ask,
    Block,
}

pub(super) fn accept_phase(ask: bool, mode: Option<Mode>) -> super::ClaimPhase {
    if ask && mode == Some(Mode::Auto) {
        super::ClaimPhase::AcceptAuto
    } else {
        super::ClaimPhase::Accept
    }
}

pub(super) fn review(
    client: &DaemonAuthorizationClient,
    local: &DaemonAuthorizationClient,
    mode: Mode,
    session_id: String,
    id: &str,
) -> (Action, &'static str) {
    let request = Review {
        session_id,
        decision_id: id.into(),
        mode,
    };
    let result = call(client, method::GUARDIAN_REVIEW, request)
        .and_then(|value| serde_json::from_value::<ReviewResult>(value).ok());
    // A missing response is ambiguous: the daemon may still be reviewing, or
    // may already have committed a denial. Only ask after it confirms fallback.
    if mode == Mode::Auto
        && result.as_ref().is_none_or(|r| r.decision_id != id)
        && super::claim(local, id, super::ClaimPhase::ManualFallback, None, None).is_err()
    {
        return (Action::Block, "Guardian could not confirm manual fallback.");
    }
    disposition(mode, id, result)
}

fn disposition(mode: Mode, id: &str, result: Option<ReviewResult>) -> (Action, &'static str) {
    let outcome = result.filter(|r| r.decision_id == id).map(|r| r.outcome);
    if mode == Mode::Shadow {
        return (
            Action::Ask,
            match outcome {
                Some(Outcome::ApproveOnce) => {
                    "\nGuardian shadow review recommends approval. Policy decision unchanged."
                }
                Some(Outcome::Deny) => {
                    "\nGuardian shadow review recommends denial. Policy decision unchanged."
                }
                Some(Outcome::Ask) => {
                    "\nGuardian shadow review recommends confirmation. Policy decision unchanged."
                }
                _ => "\nGuardian shadow review unavailable. Policy decision unchanged.",
            },
        );
    }
    match outcome {
        Some(Outcome::ApproveOnce) => (Action::Allow, "\nGuardian approved this invocation once."),
        Some(Outcome::Deny) => (
            Action::Block,
            "Guardian denied this command. Choose a safer plan.",
        ),
        Some(Outcome::Ask) => (Action::Ask, "\nGuardian requires manual confirmation."),
        Some(Outcome::NoTask) => (
            Action::Ask,
            "\nGuardian has no matching task. Confirm manually.",
        ),
        _ => (Action::Ask, "\nGuardian unavailable. Confirm manually."),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_an_exact_auto_approval_suppresses_the_ask() {
        for mode in [Mode::Shadow, Mode::Auto] {
            assert_eq!(disposition(mode, "id", None).0, Action::Ask);
            for outcome in [
                Outcome::ApproveOnce,
                Outcome::Deny,
                Outcome::Ask,
                Outcome::NoTask,
                Outcome::Unavailable,
            ] {
                for id in ["id", "other"] {
                    let result = ReviewResult {
                        decision_id: id.into(),
                        outcome,
                    };
                    assert_eq!(
                        disposition(mode, "id", Some(result)).0,
                        match (mode, outcome, id) {
                            (Mode::Auto, Outcome::ApproveOnce, "id") => Action::Allow,
                            (Mode::Auto, Outcome::Deny, "id") => Action::Block,
                            _ => Action::Ask,
                        }
                    );
                }
            }
        }
    }
}
