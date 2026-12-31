//! Versioned local control messages; native identities are data, not authentication.

use aw_core::admission::AdapterCapabilities;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{collections::BTreeMap, ffi::OsString};

mod environment;
mod registration;
pub(crate) use registration::valid_callback_windows;
mod sdk_control;
pub use registration::{
    Availability, CallbackWindow, RegistrationCommand, RegistrationHandle, RegistrationKey,
    RegistrationOwner, RegistrationRequest, REGISTRATION_VERSION, SDK_VERSION,
};
pub use sdk_control::{SdkControl, SdkIntent, SDK_CONTROL_VERSION};

/// Experimental local protocol, separate from the Provider stdio protocol.
pub const VERSION: &str = "aw-service/v1alpha7";

/// Session observation reservations bound to the authenticated callback process.
pub const SESSION_HOOK_VERSION: &str = "aw-session-hook/v1";

/// Bootstrap configuration and daemon lifetime to which mutable requests bind.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Identity {
    /// Fresh Linux UUID for each service start, preventing stale handle reuse.
    pub generation: String,
    /// SHA-256 of the exact bootstrap document; instance policy revisions are separate.
    pub config_revision: String,
}

/// Trusted Adapter evidence supplied by the same-user launcher, never a Provider.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Capabilities {
    /// Whether this entrypoint adopts tool input after native permission checks.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub post_permission: bool,
    /// Configured Adapter name.
    pub adapter: String,
    /// Validated native version; supplying it does not prove hook installation.
    pub version: String,
    /// Validated native interaction entrypoint.
    pub entrypoint: String,
    /// Supported effects by event.
    pub events: BTreeMap<String, Vec<String>>,
    /// Additional failure actions supported at the exact launch entrypoint.
    #[serde(default)]
    pub failure_actions: BTreeMap<String, Vec<String>>,
}

impl From<AdapterCapabilities> for Capabilities {
    fn from(value: AdapterCapabilities) -> Self {
        Self {
            post_permission: value.post_permission,
            adapter: value.adapter,
            version: value.version,
            entrypoint: value.entrypoint,
            events: value.events,
            failure_actions: value.failure_actions,
        }
    }
}

impl From<Capabilities> for AdapterCapabilities {
    fn from(value: Capabilities) -> Self {
        Self {
            post_permission: value.post_permission
                && aw_adapter::select(&value.adapter)
                    .is_ok_and(|adapter| adapter.post_permission(&value.entrypoint)),
            adapter: value.adapter,
            version: value.version,
            entrypoint: value.entrypoint,
            events: value.events,
            failure_actions: value.failure_actions,
        }
    }
}

/// An admitted process context; lifetime is explicit and bounded by service capacity.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Binding {
    /// Service identity at preparation.
    pub identity: Identity,
    /// Service-issued instance identifier, also required in normalized event data.
    pub instance_id: String,
    /// Named target in the retained AW configuration.
    pub target: String,
    /// Durable preparation record key.
    pub audit_key: String,
}

/// One native event's immutable input, shared budget and once-only step claims.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct EventHandle {
    /// Unique service event identifier and durable audit key.
    pub event_id: String,
    /// Owning binding instance.
    pub instance_id: String,
    /// Admitted step identifiers; their order does not imply scheduling.
    pub steps: Vec<String>,
    /// Digest of the original event candidate; completion views never replace it.
    pub candidate_revision: String,
}

/// Caller-reported terminal tool outcome for a manually opened event.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum ResultStatus {
    /// The tool completed successfully.
    Success,
    /// The tool failed.
    Error,
    /// The tool was interrupted before completion.
    Interrupted,
    /// Execution was denied.
    Denied,
}

impl ResultStatus {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::Success => "success",
            Self::Error => "error",
            Self::Interrupted => "interrupted",
            Self::Denied => "denied",
        }
    }
}

/// Same-user launcher report; a PID is descriptive data, never process authentication.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(tag = "state", rename_all = "snake_case", deny_unknown_fields)]
pub enum RunOutcome {
    /// The foreground child was successfully spawned.
    Started {
        /// Child PID reported by its owning launcher.
        pid: u32,
    },
    /// The owning launcher reaped the child with exactly one exit representation.
    Exited {
        /// Ordinary exit status, or null for a signal.
        code: Option<i32>,
        /// Terminating signal, or null for ordinary exit.
        signal: Option<i32>,
    },
    /// Launch or native readiness failed; no successful completion is implied.
    #[serde(deserialize_with = "empty_fields")]
    Failed,
}

/// Native bridge lifecycle; only Adapters interpret framework event names.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum LifecyclePhase {
    /// Stable bridge has registered and can accept requests.
    Ready,
    /// A whole Agent request is entering the shared admission gate.
    RequestStart,
    /// The native runtime confirms the whole request has finished.
    RequestEnd,
    /// Tool execution is entering, before its policy callbacks.
    ToolStart,
    /// Tool execution and its policy callbacks have terminated.
    ToolEnd,
}

/// One bounded local RPC. The client never retries it automatically.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    /// Must equal [`VERSION`].
    pub api_version: String,
    /// Required except for the initial status discovery.
    pub identity: Option<Identity>,
    /// Absolute Linux CLOCK_MONOTONIC nanoseconds, capped at 60 seconds from receipt.
    pub deadline_ns: u64,
    /// Requested operation.
    pub operation: Operation,
}

impl Request {
    pub(crate) fn admit(&self, identity: &Identity) -> crate::Result<std::time::Instant> {
        if self.api_version != VERSION {
            return Err(crate::rejected("protocol_version"));
        }
        if self.identity.as_ref() != Some(identity)
            && !(self.identity.is_none() && matches!(self.operation, Operation::Status))
        {
            return Err(crate::rejected("stale_service"));
        }
        crate::deadline::decode(self.deadline_ns)
    }
}

// Allow one full generation of withdrawn IDs alongside all 4096 live events.
pub(crate) fn valid_active_approvals(active: &[String]) -> bool {
    active.len() <= 8192 && active.iter().all(|id| (1..=256).contains(&id.len()))
}

fn active_approvals<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Vec<String>, D::Error> {
    let active = Vec::deserialize(d)?;
    if !valid_active_approvals(&active) {
        return Err(serde::de::Error::custom("invalid active approval IDs"));
    }
    Ok(active)
}

/// No operation grants native permission or certifies effect adoption.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(tag = "method", rename_all = "snake_case", deny_unknown_fields)]
pub enum Operation {
    /// Exchange application-owned control intents over an authenticated peer.
    SdkControl {
        /// Negotiated cooperative control command.
        command: SdkControl,
    },
    /// Coordinate an application-owned instance through an authenticated peer.
    Registration {
        /// Versioned independent lifecycle action.
        command: RegistrationCommand,
    },
    /// Fetch the next request and cancellations for the authenticated root presenter.
    ApprovalNext {
        /// Presenter root.
        instance_id: String,
        /// Requests currently displayed by this presenter.
        #[serde(deserialize_with = "active_approvals")]
        active: Vec<String>,
    },
    /// Resolve one request delivered to the authenticated presenter.
    ApprovalReply {
        /// Presenter root.
        instance_id: String,
        /// Single-use wire response.
        response: Value,
    },
    /// Check the held call and consume its answer on the original event worker.
    ApprovalPoll {
        /// Execution owner.
        instance_id: String,
        /// Held event and its fresh approval identifier.
        event_id: String,
        /// Approval request being awaited.
        request_id: String,
        /// Current logical input snapshot.
        raw_input_json: String,
        /// Current effective directory, explicitly null for independent tools.
        cwd: Value,
    },
    /// Execute one installed SDK callback through the canonical Adapter mapping.
    SdkCallback {
        /// Acknowledged task Scope of an SDK registration.
        instance_id: String,
        /// Admitted event name.
        event: String,
        /// Step from the immutable Scope routes, including the observation sentinel.
        step_id: String,
        /// Native callback object; normalized by the selected Adapter.
        native_input: Value,
        /// Close the correlation after native completion or cancellation.
        close: bool,
    },
    /// Discover identity and current bounded resource counts.
    #[serde(deserialize_with = "empty_fields")]
    Status,
    /// Read at most 20 completed step metadata entries from this service start.
    #[serde(deserialize_with = "empty_fields")]
    RecentExecutions,
    /// Pin context and perform real Provider discovery/private configuration checks.
    Bind {
        /// Named target.
        target: String,
        /// Caller-verified native capabilities.
        capabilities: Capabilities,
        /// Absolute working directory for Provider processes.
        cwd: String,
        /// Complete explicit environment; no implicit daemon inheritance.
        #[serde(with = "environment")]
        environment: BTreeMap<OsString, OsString>,
    },
    /// Tie a prepared root binding to its same-user launcher lifetime.
    OwnInstance {
        /// Prepared root instance; ownership is immutable after registration.
        instance_id: String,
        /// Launcher PID, corroborated with start time, UID and PID namespace.
        pid: u32,
    },
    /// Prepare an isolated task binding under an owned root's immutable policy.
    OpenScope {
        /// Owned root; nested task scopes and restricted reload roots are rejected.
        parent_id: String,
        /// Task worker PID: the root launcher itself or one of its descendants.
        pid: u32,
        /// Absolute task working directory.
        cwd: String,
        /// Complete explicit task environment, with no daemon inheritance.
        #[serde(with = "environment")]
        environment: BTreeMap<OsString, OsString>,
    },
    /// Read the immutable task policy before preparing and acknowledging native routes.
    ScopePolicy {
        /// Prepared task scope under an owned resident reload root.
        instance_id: String,
    },
    /// Confirm that the native owner received its task handle within five seconds.
    AcknowledgeScope {
        /// Prepared task binding; callbacks remain closed until acknowledgement.
        instance_id: String,
    },

    /// Start continuous validity checking on an acknowledged task scope.
    WatchScope {
        /// Task identity, already bound to the outer service generation.
        instance_id: String,
        /// Native worker PID; must match the original scope owner.
        pid: u32,
    },
    /// Validate the installed bridge against its immutable task policy.
    CheckScope {
        /// Previously watched task scope.
        instance_id: String,
        /// Original native worker PID.
        pid: u32,
        /// Revision returned by WatchScope; a mismatch permanently fences the scope.
        policy_revision: String,
        /// Whether the native owner still observes every required installed seam.
        valid: bool,
    },

    /// Enable producer-sequenced reclamation on a fresh owned binding.
    EnableInvocations {
        /// Owned binding whose adapter supplies stable producer identities.
        instance_id: String,
    },
    /// Enable sequenced input turns before the binding's first submission.
    EnableSubmissions {
        /// Owned binding whose input producer supplies monotonic turn IDs.
        instance_id: String,
    },
    /// Reserve one invocation before forwarding it to native dispatch.
    RegisterInvocation {
        /// Binding generation is carried by the outer request identity.
        instance_id: String,
        /// Strictly increasing producer sequence, starting at one.
        sequence: u64,
        /// Stable native identity reused by every callback phase.
        call_id: String,
        /// Native tool name before dialect normalization.
        tool_name: String,
        /// Immutable tool input observed at the producer.
        input: Value,
    },
    /// Cancel and drain both phases before reclaiming their details.
    FinishInvocation {
        /// Binding which owns the invocation.
        instance_id: String,
        /// Sequence returned by the owning producer.
        sequence: u64,
        /// Stable identity paired with the sequence.
        call_id: String,
    },
    /// Opt an AW-launched instance into stable bridge policy updates before spawning.
    EnableReload {
        /// Prepared instance whose Adapter supports the stable bridge.
        instance_id: String,
    },
    /// Corroborate the foreground process independently of optional observation.
    AssociateProcess {
        /// Instance owned by the launcher.
        instance_id: String,
        /// Foreground child PID; start time, UID and namespace are read locally.
        pid: u32,
    },
    /// Record an Adapter-confirmed native lifecycle boundary.
    BridgeLifecycle {
        /// Owning reloadable instance.
        instance_id: String,
        /// Native process invoking the bridge, corroborated against the root process.
        pid: u32,
        /// Adapter-normalized lifecycle phase.
        phase: LifecyclePhase,
        /// Request or tool identity; ready uses an empty identity.
        key: String,
    },
    /// Reserve or finish a session observation for the authenticated callback process.
    SessionHook {
        /// Owning native instance.
        instance_id: String,
        /// Adapter-normalized event and session identity.
        key: String,
        /// Finish the reservation held by this peer.
        finish: bool,
    },
    /// Read the active Adapter callback plan; never activates a pending update.
    HookPlan {
        /// Owning instance with a ready stable bridge.
        instance_id: String,
        /// Native event name.
        event: String,
    },
    /// Prepare a candidate and activate only at an idle native request boundary.
    UpdatePolicy {
        /// Existing instance, located independently of the candidate digest.
        instance_id: String,
        /// Compare-and-swap guard for the current instance policy.
        expected_revision: String,
        /// Complete candidate document, bounded by aw-config before preparation.
        config: String,
    },
    /// Start optional instance observation once, probing the configured source within bounds.
    StartObservation {
        /// Prepared instance owned by this launcher.
        instance_id: String,
    },
    /// Associate a gated child with its managed launch before releasing it.
    StartManaged {
        /// Instance prepared before spawn.
        instance_id: String,
        /// Live child of the authenticated management peer.
        pid: u32,
    },
    /// Record launcher-reported process state without claiming source process association.
    ReportRun {
        /// Instance with an active observation owner.
        instance_id: String,
        /// Actual foreground process outcome or a launch failure.
        outcome: RunOutcome,
    },
    /// Accept a pure observation callback without admitting or invoking any action.
    ObserveHookEvent {
        /// Instance with optional observation enabled.
        instance_id: String,
        /// Adapter-normalized tool event.
        event: Value,
        /// Original native callback bytes used to corroborate the identity.
        native_input: Vec<u8>,
    },
    /// Release an idle binding; reloadable instances reject active native requests/tools.
    Unbind {
        /// Service-issued identifier.
        instance_id: String,
    },
    /// Cancel this instance's events, wait for cleanup, then release its binding.
    ///
    /// A timed-out release keeps the instance draining and forbids new events;
    /// another release may finish cleanup without reopening the instance.
    ReleaseInstance {
        /// Service-issued identifier.
        instance_id: String,
    },
    /// Establish one shared event lifetime, without executing any step.
    ///
    /// Rust callers migrating existing constructors set `result_status: None`
    /// to keep omitting this field from the serialized request.
    OpenEvent {
        /// Prepared service instance.
        instance_id: String,
        /// Normalized Provider event, including the matching instance ID.
        event: Value,
        /// Terminal tool outcome when no result projection supplies it.
        /// Valid only for `tool.after`. Must agree with projection and native status.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        result_status: Option<ResultStatus>,
    },
    /// Lease one native submission or tool callback shared by all its step processes.
    ///
    /// Nonempty session plus turn/tool-call IDs identify the event within this instance.
    /// Repeated opens require identical input and reuse the first deadline. Hermes
    /// completion observers and final replacement normalize only their seam name
    /// and observer-only middleware trace; the first native bytes are retained.
    /// OpenClaw binds compression and native completion to one original snapshot;
    /// its pinned completion view supplies native metadata without renewing claims.
    /// Sequenced bindings require a producer registration and reclaim both phases
    /// after FinishInvocation drains them. Unknown or retired identities fail closed.
    /// Sequenced inputs reclaim details after CloseInputEvent, retaining a high-water mark.
    /// Legacy bindings retain at most 1024 claims until unbind; exhaustion is explicit.
    OpenHookEvent {
        /// Prepared service instance.
        instance_id: String,
        /// Normalized event, with matching instance and native correlation IDs.
        event: Value,
        /// Exact callback stdin, limited independently to one MiB.
        native_input: Vec<u8>,
    },
    /// Cancel one native correlation, wait for cleanup and forbid later opens.
    ///
    /// Closing before an in-flight open wins must also prevent that open from
    /// creating an abandoned event. Repeated closes are idempotent while the
    /// invocation is retained; sequenced bindings reject closes after retirement.
    CloseHookEvent {
        /// Owning binding instance.
        instance_id: String,
        /// Native event name.
        event: String,
        /// Session used by the normalized callback.
        session_id: String,
        /// Invocation-scoped normalized tool call identifier.
        call_id: String,
    },
    /// Cancel a submitted turn without creating a tool invocation identity.
    CloseInputEvent {
        /// Owning binding instance.
        instance_id: String,
        /// Session used by the normalized submission.
        session_id: String,
        /// Adapter-issued turn identity.
        turn_id: String,
    },
    /// Execute one step; concurrent RPCs preserve caller scheduling.
    InvokeStep {
        /// Open event identifier.
        event_id: String,
        /// Expected instance; prevents accidental cross-binding calls.
        instance_id: String,
        /// Admitted step; may be attempted once in this event.
        step_id: String,
        /// Complete native callback environment; only native-hook steps use it.
        /// Missing values preserve the bound context. Not event data or audit payload.
        #[serde(default, with = "environment::optional")]
        native_environment: Option<BTreeMap<OsString, OsString>>,
    },
    /// Cancel unfinished work, join children and release event resources.
    CloseEvent {
        /// Event to close. Expiry also closes abandoned events.
        event_id: String,
        /// Expected instance.
        instance_id: String,
    },
    /// Freeze one bounded analysis context for an active event, without invoking steps.
    /// Only configured sources and verified native sessions can be queried. Repeated
    /// requests reuse the snapshot; failures, closure and expiry cannot renew its budget.
    FreezeContext {
        /// Active service event.
        event_id: String,
        /// Expected owning instance.
        instance_id: String,
        /// Exact revision returned by the original event handle.
        candidate_revision: String,
    },
    /// Read one bounded, verified durable record chain, including previous starts.
    Audit {
        /// Preparation or event audit key.
        key: String,
    },
    /// Request cancellation and graceful shutdown; process exit completes cleanup.
    #[serde(deserialize_with = "empty_fields")]
    Stop,
}

// Serde's internally tagged unit visitor ignores unknown fields. Decode the
// remaining map as an empty struct to enforce the same contract as other variants.
fn empty_fields<'de, D: serde::Deserializer<'de>>(decoder: D) -> Result<(), D::Error> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Empty {}

    Empty::deserialize(decoder).map(|_| ())
}

impl Operation {
    /// Parse untrusted operation JSON before normalization can discard invalid data.
    ///
    /// # Errors
    /// Rejects messages over 8 MiB, overflowing integer tokens, duplicate fields,
    /// excessive nesting, trailing data and invalid operation fields. Native
    /// floating-point values and Unicode remain supported.
    pub fn from_json(bytes: &[u8]) -> crate::Result<Self> {
        Ok(crate::ipc::decode(bytes)?)
    }
}

/// Exactly one result or error code; native results explicitly carry callback bytes.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Response {
    /// Protocol version.
    pub api_version: String,
    /// Service identity that handled the request.
    pub identity: Identity,
    /// Successful operation result; effects are candidates only.
    pub result: Option<Value>,
    /// Stable rejection code on failure.
    pub error: Option<String>,
    /// Evidence for a failed preparation when no successful binding was returned.
    pub audit_key: Option<String>,
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn fieldless_operations_reject_unknown_fields_at_every_entrypoint() {
        for (method, operation) in [
            ("status", Operation::Status),
            ("recent_executions", Operation::RecentExecutions),
            ("stop", Operation::Stop),
        ] {
            let expected = json!({"method": method});
            assert_eq!(serde_json::to_value(operation).unwrap(), expected);
            for extra in [None, Some(Value::Null), Some(json!({"nested": true}))] {
                let mut value = expected.clone();
                if let Some(extra) = &extra {
                    value["unknown"] = extra.clone();
                }
                let bytes = serde_json::to_vec(&value).unwrap();
                assert_eq!(Operation::from_json(&bytes).is_ok(), extra.is_none());
                assert_eq!(
                    serde_json::from_slice::<Operation>(&bytes).is_ok(),
                    extra.is_none()
                );
                let request = json!({
                    "api_version": VERSION,
                    "identity": null,
                    "deadline_ns": 1,
                    "operation": value,
                });
                assert_eq!(
                    crate::ipc::decode::<Request>(&serde_json::to_vec(&request).unwrap()).is_ok(),
                    extra.is_none()
                );
            }
        }
        assert!(Operation::from_json(
            br#"{"method":"own_instance","instance_id":"i","pid":1,"unknown":null}"#
        )
        .is_err());
    }

    #[test]
    fn failed_run_outcome_rejects_unknown_fields() {
        let expected = json!({"state": "failed"});
        assert_eq!(serde_json::to_value(RunOutcome::Failed).unwrap(), expected);
        for extra in [None, Some(Value::Null), Some(json!({"nested": true}))] {
            let mut outcome = expected.clone();
            if let Some(extra) = &extra {
                outcome["unknown"] = extra.clone();
            }
            let value = json!({"method": "report_run", "instance_id": "i", "outcome": outcome});
            assert_eq!(
                Operation::from_json(&serde_json::to_vec(&value).unwrap()).is_ok(),
                extra.is_none()
            );
        }
    }
}
