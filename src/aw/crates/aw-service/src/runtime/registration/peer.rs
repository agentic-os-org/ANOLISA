//! Independent roots and tasks authenticate every operation, including legacy RPC routes.

use super::super::{process::Process, Runtime};
use crate::{rejected, Operation, RegistrationCommand, Result};

impl Runtime {
    pub(crate) fn authorize_semantic_registration(
        &self,
        command: &RegistrationCommand,
        peer: &Process,
    ) -> Result<()> {
        match command {
            RegistrationCommand::Register { .. } | RegistrationCommand::RegisterNative { .. } => {
                Err(rejected("management_endpoint_required"))
            }
            RegistrationCommand::RegisterSdk { config, key, .. } => {
                peer.registration_owner(&key.owner)?;
                if config
                    .as_ref()
                    .is_some_and(|config| config.as_bytes() != self.bytes)
                {
                    return Err(rejected("management_endpoint_required"));
                }
                Ok(())
            }
            // Query, readiness and release also support the native factory's CLI child.
            // The registration itself performs the retained owner/caller checks.
            RegistrationCommand::Query { .. }
            | RegistrationCommand::Ready { .. }
            | RegistrationCommand::Release { .. } => Ok(()),
        }
    }

    pub(crate) fn authorize_semantic_peer(
        &self,
        id: &str,
        operation: &Operation,
        peer: &Process,
    ) -> Result<()> {
        let instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let instance = instances
            .get(id)
            .and_then(Option::as_ref)
            .ok_or_else(|| rejected("unknown_instance"))?;
        let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
        let owner = owners.get(id);
        if matches!(operation, Operation::ReleaseInstance { .. })
            && owner.is_none_or(|owner| owner.parent.is_none())
        {
            return Err(rejected("management_endpoint_required"));
        }
        if let Operation::OpenScope { pid, .. } = operation {
            // Legacy roots use the shared fence for ancestry, but it does not replace
            // this socket-level worker/direct-CLI check.
            Process::read(*pid)?.caller(peer)?;
            return Ok(());
        }
        if let Operation::BridgeLifecycle { pid, .. } = operation {
            Process::read(*pid)?.caller(peer)?;
        }
        let process = instance
            .managed_process
            .as_ref()
            .or_else(|| instance.reload.as_ref()?.process.as_ref());
        if let Some(process) = process {
            return process.corroborate_peer(peer);
        }
        let owner = owner.ok_or_else(|| rejected("registration_peer_mismatch"))?;
        if owner.native {
            owner.process.corroborate_peer(peer)
        } else {
            owner.process.caller(peer)
        }
    }

    pub(crate) fn authorize_registration_peer(
        &self,
        operation: &Operation,
        peer: Option<&Process>,
    ) -> Result<()> {
        if let Operation::ApprovalNext { instance_id, .. }
        | Operation::ApprovalReply { instance_id, .. } = operation
        {
            let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
            let owner = owners
                .get(instance_id)
                .filter(|o| {
                    o.parent.is_none() && !o.cancelled.load(std::sync::atomic::Ordering::Acquire)
                })
                .ok_or_else(|| rejected("approval_owner_required"))?;
            return owner
                .process
                .presenter(peer.ok_or_else(|| rejected("registration_peer_mismatch"))?);
        }
        let id = match operation {
            Operation::OpenScope { parent_id, .. } => parent_id,
            Operation::OwnInstance { instance_id, .. }
            | Operation::ScopePolicy { instance_id }
            | Operation::AcknowledgeScope { instance_id }
            | Operation::WatchScope { instance_id, .. }
            | Operation::CheckScope { instance_id, .. }
            | Operation::EnableInvocations { instance_id }
            | Operation::EnableSubmissions { instance_id }
            | Operation::RegisterInvocation { instance_id, .. }
            | Operation::FinishInvocation { instance_id, .. }
            | Operation::EnableReload { instance_id }
            | Operation::AssociateProcess { instance_id, .. }
            | Operation::BridgeLifecycle { instance_id, .. }
            | Operation::HookPlan { instance_id, .. }
            | Operation::StartObservation { instance_id }
            | Operation::StartManaged { instance_id, .. }
            | Operation::ReportRun { instance_id, .. }
            | Operation::ObserveHookEvent { instance_id, .. }
            | Operation::Unbind { instance_id }
            | Operation::ReleaseInstance { instance_id }
            | Operation::ApprovalPoll { instance_id, .. }
            | Operation::SdkCallback { instance_id, .. }
            | Operation::OpenEvent { instance_id, .. }
            | Operation::OpenHookEvent { instance_id, .. }
            | Operation::CloseHookEvent { instance_id, .. }
            | Operation::CloseInputEvent { instance_id, .. }
            | Operation::InvokeStep { instance_id, .. }
            | Operation::CloseEvent { instance_id, .. }
            | Operation::FreezeContext { instance_id, .. } => instance_id,
            Operation::ApprovalNext { .. }
            | Operation::ApprovalReply { .. }
            | Operation::SessionHook { .. }
            | Operation::SdkControl { .. }
            | Operation::Registration { .. }
            | Operation::Status
            | Operation::RecentExecutions
            | Operation::Bind { .. }
            | Operation::UpdatePolicy { .. }
            | Operation::Audit { .. }
            | Operation::Stop => return Ok(()),
        };
        let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
        if matches!(operation, Operation::ApprovalPoll { .. }) {
            let owner = owners
                .get(id)
                .ok_or_else(|| rejected("approval_owner_required"))?;
            if !owner.independent {
                return owner
                    .process
                    .caller(peer.ok_or_else(|| rejected("registration_peer_mismatch"))?);
            }
        }
        let Some(owner) = owners.get(id).filter(|owner| owner.independent) else {
            return Ok(());
        };
        let peer = peer.ok_or_else(|| rejected("registration_peer_mismatch"))?;
        if let Operation::OpenScope { pid, .. } = operation {
            owner.process.corroborate(*pid)?;
            Process::read(*pid)?.caller(peer)?;
        } else {
            if owner.native
                && !matches!(
                    operation,
                    Operation::EnableReload { .. }
                        | Operation::AssociateProcess { .. }
                        | Operation::BridgeLifecycle { .. }
                )
            {
                owner.process.corroborate_peer(peer)?;
            } else {
                owner.process.caller(peer)?;
            }
            if !owner.native
                && owner.parent.is_none()
                && !matches!(
                    operation,
                    Operation::EnableReload { .. }
                        | Operation::AssociateProcess { .. }
                        | Operation::BridgeLifecycle { .. }
                )
            {
                return Err(rejected("registration_requires_scope"));
            }
        }
        Ok(())
    }
}
