//! Authorize operations by the listener that received the request.

use crate::{
    rejected,
    runtime::{process::Process, Runtime},
    Operation, Result, SdkControl,
};
use serde_json::{json, Value};

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Surface {
    Management,
    Semantic,
}

impl Surface {
    pub(super) fn admit(
        self,
        runtime: &Runtime,
        operation: &Operation,
        peer: Option<&Process>,
    ) -> Result<()> {
        if self == Self::Management {
            return Ok(());
        }
        let id = match operation {
            Operation::Status => return Ok(()),
            Operation::SdkControl {
                command:
                    SdkControl::Poll { .. }
                    | SdkControl::Withdraw { .. }
                    | SdkControl::Acknowledge { .. },
            } => return Ok(()),
            Operation::Registration { command } => {
                return runtime.authorize_semantic_registration(
                    command,
                    peer.ok_or_else(|| rejected("registration_peer_mismatch"))?,
                );
            }
            Operation::OpenScope { parent_id, .. } => parent_id,
            Operation::ScopePolicy { instance_id }
            | Operation::AcknowledgeScope { instance_id }
            | Operation::WatchScope { instance_id, .. }
            | Operation::CheckScope { instance_id, .. }
            | Operation::EnableInvocations { instance_id }
            | Operation::EnableSubmissions { instance_id }
            | Operation::RegisterInvocation { instance_id, .. }
            | Operation::FinishInvocation { instance_id, .. }
            | Operation::BridgeLifecycle { instance_id, .. }
            | Operation::AssociateProcess { instance_id, .. }
            | Operation::StartObservation { instance_id }
            | Operation::ReportRun { instance_id, .. }
            | Operation::SessionHook { instance_id, .. }
            | Operation::HookPlan { instance_id, .. }
            | Operation::SdkCallback { instance_id, .. }
            | Operation::OpenHookEvent { instance_id, .. }
            | Operation::CloseHookEvent { instance_id, .. }
            | Operation::CloseInputEvent { instance_id, .. }
            | Operation::InvokeStep { instance_id, .. }
            | Operation::CloseEvent { instance_id, .. }
            | Operation::ObserveHookEvent { instance_id, .. }
            | Operation::ApprovalNext { instance_id, .. }
            | Operation::ApprovalReply { instance_id, .. }
            | Operation::ApprovalPoll { instance_id, .. }
            | Operation::ReleaseInstance { instance_id } => instance_id,
            Operation::SdkControl { .. }
            | Operation::Bind { .. }
            | Operation::OwnInstance { .. }
            | Operation::EnableReload { .. }
            | Operation::UpdatePolicy { .. }
            | Operation::StartManaged { .. }
            | Operation::Unbind { .. }
            | Operation::OpenEvent { .. }
            | Operation::FreezeContext { .. }
            | Operation::RecentExecutions
            | Operation::Audit { .. }
            | Operation::Stop => return Err(rejected("management_endpoint_required")),
        };
        runtime.authorize_semantic_peer(
            id,
            operation,
            peer.ok_or_else(|| rejected("registration_peer_mismatch"))?,
        )
    }
}

pub(super) fn discovery() -> Value {
    json!({
        "session_hook_protocol": crate::SESSION_HOOK_VERSION,
        "sdk_control_protocol": crate::SDK_CONTROL_VERSION,
        "sdk_protocol": crate::SDK_VERSION,
        "registration_protocol": crate::REGISTRATION_VERSION,
    })
}
