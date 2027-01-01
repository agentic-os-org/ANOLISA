//! A held event owns one private approval snapshot until its execution owner resumes.
use super::{event_loop::CallGuard, policy::Execution, Runtime};
use crate::{public_projection::registry, rejected, Result};
use aw_contracts::approval::{ApprovalDecision, VERSION};
use aw_host::{ApprovalRelease, Host};
use aw_provider::ReleaseOutcome;
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

#[derive(Default)]
pub(super) struct Broker {
    entries: Mutex<BTreeMap<String, PendingApproval>>,
    // Slow cleanup must leave foreground call slots available to other sessions.
    releases: AtomicU64,
    pub(super) release_audit_gaps: AtomicU64,
    #[cfg(test)]
    pub(super) expire_caller_on_resume: AtomicBool,
    #[cfg(test)]
    resolving: AtomicBool,
    #[cfg(test)]
    drop_release_writer: AtomicBool,
}

struct PendingApproval {
    release: Option<Release>,
    request: Value,
    root: String,
    owner_revision: String,
    caller_input: String,
    digest: String,
    opened: Instant,
    opened_at_ms: u64,
    expiry: Instant,
    caller_until: Instant,
    cancelled: Arc<AtomicBool>,
    execution: Option<Execution>,
    delivered: bool,
    decision: Option<ApprovalDecision>,
}

struct Release {
    // Keep the instance alive through Provider cleanup and the final audit write.
    cleanup_unconfirmed: Arc<AtomicBool>,
    owner_cancelled: Arc<AtomicBool>,
    host: Arc<Host>,
    message: ApprovalRelease,
}

impl Release {
    fn failure(&self, error: &aw_host::Failure) -> &'static str {
        match error {
            aw_host::Failure::Transport(aw_exec::Error::DeadlineExceeded) => "deadline_exceeded",
            aw_host::Failure::Transport(aw_exec::Error::Cleanup { .. }) => {
                // The executor has relinquished the PID. No later exchange can prove cleanup.
                self.cleanup_unconfirmed.store(true, Ordering::Release);
                self.owner_cancelled.store(true, Ordering::Release);
                "cleanup"
            }
            other => super::audit::failure_kind(other),
        }
    }
}

// Each stop has a precise audit reason and a Provider-facing outcome.
#[derive(Clone, Copy)]
struct Stop {
    code: &'static str,
    outcome: ReleaseOutcome,
}

const fn stop(code: &'static str, outcome: ReleaseOutcome) -> Stop {
    Stop { code, outcome }
}

const REJECTED: Stop = stop("approval_rejected", ReleaseOutcome::Denied);
const EXPIRED: Stop = stop("approval_expired", ReleaseOutcome::Expired);
const CANCELLED: Stop = stop("approval_cancelled", ReleaseOutcome::Cancelled);
const SNAPSHOT_CHANGED: Stop = stop("approval_snapshot_changed", ReleaseOutcome::Cancelled);

/// Only the worker that removes a pending approval can take its release.
#[derive(Default)]
pub(super) struct Retirement {
    stop: Option<Stop>,
    release: Option<Release>,
}

impl Retirement {
    fn take(&mut self, pending: &mut PendingApproval, stop: Stop) {
        self.stop = Some(stop);
        self.release = pending.release.take();
    }

    pub(super) fn cancel(&mut self) {
        self.stop = Some(CANCELLED);
    }

    pub(super) fn skip_reason(&self) -> Option<&'static str> {
        self.stop.map(|stop| stop.code)
    }

    pub(super) fn notify(self, runtime: &Runtime) {
        let (Some(release), Some(Stop { outcome, .. })) = (self.release, self.stop) else {
            return;
        };
        let approvals = &runtime.approvals;
        let message = &release.message;
        let deadline = Instant::now() + aw_host::RELEASE_TIMEOUT;
        let failure = if let Some(_slot) =
            CallGuard::reserve(&approvals.releases, runtime.limits.calls.min(8))
        {
            release
                .host
                .notify_approval_release(message, outcome, deadline)
                .err()
                .map(|error| release.failure(&error))
        } else {
            Some("release_limit")
        };
        // The event chain is already closed. Use the single-use approval ID for
        // a separate, bounded observation that cannot poison the decision journal.
        let key = &message.approval_id;
        let plan = json!({"kind":"runtime_fact", "phase":"approval_release",
            "event_id":message.event_id, "approval_id":key, "outcome":outcome,
            "provider":message.provider, "step_id":message.step_id,
            "invoke_request_id":message.invoke_request_id});
        let recorded = runtime.audit.claim_observation(key, plan).and_then(|_| {
            #[cfg(test)]
            if approvals.drop_release_writer.load(Ordering::Relaxed) {
                runtime.audit.release(key);
            }
            let status = if failure.is_some() { "error" } else { "ok" };
            let result = runtime.audit.append_observation(
                key,
                json!({"phase":"closed","status":status,"failure":failure}),
            );
            runtime.audit.release(key);
            result
        });
        if recorded.is_err() {
            approvals.release_audit_gaps.fetch_add(1, Ordering::Relaxed);
        }
    }
}

impl PendingApproval {
    fn live(&self, instances: &BTreeMap<String, Option<super::Instance>>) -> bool {
        let matches = |id: &str, revision: &str| {
            instances
                .get(id)
                .and_then(Option::as_ref)
                .is_some_and(|instance| !instance.closing && instance.host.revision() == revision)
        };
        self.request["instanceId"]
            .as_str()
            .zip(self.request["configRevision"].as_str())
            .is_some_and(|(id, revision)| matches(id, revision))
            && matches(&self.root, &self.owner_revision)
    }
}

const CALLER_LEASE: Duration = Duration::from_secs(3);

fn wall_ms() -> Result<u64> {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()
        .and_then(|duration| duration.as_millis().try_into().ok())
        .ok_or_else(|| rejected("approval_clock"))
}

// The contract takes Unix milliseconds. Anchor those to the opening wall clock
// so a clock adjustment during presentation cannot move the response deadline.
fn response_outcome(
    request: &Value,
    response: &Value,
    opened_at_ms: u64,
    elapsed: Duration,
) -> Result<ApprovalDecision> {
    let elapsed_ms = elapsed.as_millis().try_into().unwrap_or(u64::MAX);
    registry()?
        .approval_outcome(request, response, opened_at_ms.saturating_add(elapsed_ms))
        .map_err(|_| rejected("approval_response_invalid"))
}

impl Broker {
    fn entries(&self) -> Result<std::sync::MutexGuard<'_, BTreeMap<String, PendingApproval>>> {
        self.entries.lock().map_err(|_| rejected("state_poisoned"))
    }

    #[cfg(test)]
    pub(super) fn expire_caller_if_requested(&self, event: &str) {
        if self.expire_caller_on_resume.swap(false, Ordering::Relaxed) {
            self.entries().unwrap().get_mut(event).unwrap().caller_until = Instant::now();
        }
    }

    pub(super) fn holding(&self, event: &str) -> bool {
        self.entries().is_ok_and(|entries| {
            entries.get(event).is_some_and(|p| {
                if Instant::now() >= p.caller_until {
                    p.cancelled.store(true, Ordering::Release);
                }
                !p.cancelled.load(Ordering::Acquire)
            })
        })
    }
}

impl Runtime {
    pub(super) fn settle_approval_step(
        &self,
        (key, original, execution): (&str, &Value, Option<&Execution>),
        timeout: Duration,
        mut result: Value,
        permission_metadata: &Mutex<Value>,
        denied: &AtomicBool,
        replacement: Option<&super::input::Replacement>,
    ) -> Result<Value> {
        let blocked_on_error = result["failure_action"] == "block";
        let Some(effects) = result["effects"].as_array_mut() else {
            return Ok(result);
        };
        let blocked = blocked_on_error || effects.iter().any(|e| e["type"] == "block");
        if blocked {
            denied.store(true, Ordering::Release);
        }
        let Some(index) = effects.iter().position(|e| e["type"] == "ask") else {
            return Ok(result);
        };
        let effect = effects.remove(index);
        if blocked {
            return Ok(result);
        }
        if original["name"] == "permission.request" {
            // Native prompts run once, after every applicable policy check.
            let mut metadata = permission_metadata
                .lock()
                .map_err(|_| rejected("state_poisoned"))?;
            if !metadata.is_null() && *metadata != effect {
                return Err(rejected("approval_metadata_conflict"));
            }
            *metadata = effect;
            return Ok(result);
        }
        self.begin_approval(
            key,
            original,
            (&effect, Some(&result["call"])),
            replacement,
            timeout,
            execution,
        )
    }

    pub(super) fn begin_approval(
        &self,
        event: &str,
        original: &Value,
        (metadata, origin): (&Value, Option<&Value>),
        replacement: Option<&super::input::Replacement>,
        timeout: Duration,
        execution: Option<&Execution>,
    ) -> Result<Value> {
        let id = original["agent"]["instance_id"]
            .as_str()
            .ok_or_else(|| rejected("event_invalid"))?;
        let (root, owner_cancelled) = {
            let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
            let owner = owners
                .get(id)
                .ok_or_else(|| rejected("approval_owner_required"))?;
            (
                owner.parent.as_deref().unwrap_or(id).to_owned(),
                Arc::clone(&owner.cancelled),
            )
        };
        let instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let instance = instances
            .get(id)
            .and_then(Option::as_ref)
            .filter(|i| !i.closing)
            .ok_or_else(|| rejected("scope_unavailable"))?;
        let owner_revision = instances
            .get(&root)
            .and_then(Option::as_ref)
            .filter(|owner| !owner.closing)
            .ok_or_else(|| rejected("approval_owner_required"))?
            .host
            .revision()
            .to_owned();
        let (_, cancelled) = self.event_sender(event, id)?;
        let tool = &original["tool"];
        let raw = tool["raw_input_json"]
            .as_str()
            .ok_or_else(|| rejected("approval_input_missing"))?;
        let cwd = tool
            .get("cwd")
            .ok_or_else(|| rejected("approval_cwd_missing"))?;
        let call_id = aw_adapter::input::approval_call_id(original);
        let mut call = json!({"toolCallId": call_id,"name":tool["name"],"rawInputJson":replacement.map_or(raw, |r| r.raw.as_str()),"cwd":cwd});
        if let Some(name) = tool.get("native_name") {
            call["nativeName"] = name.clone();
        }
        let opened = Instant::now();
        let opened_at_ms = wall_ms()?;
        let request_id = self.identifier()?;
        let mut request = json!({"version":VERSION,"event":original["name"],"requestId":request_id,
            "instanceId":id,"sessionId":original["session_id"],"configRevision":instance.host.revision(),
            "expiresAtMs":opened_at_ms + timeout.as_millis() as u64});
        for (native, provider, wire) in [
            ("reason", "text", "reason"),
            ("reason_code", "reason_code", "reasonCode"),
            (
                "requested_permissions",
                "requested_permissions",
                "requestedPermissions",
            ),
        ] {
            if let (Some(a), Some(b)) = (tool.get(native), metadata.get(provider)) {
                if a != b {
                    return Err(rejected("approval_metadata_conflict"));
                }
            }
            if let Some(value) = metadata.get(provider).or_else(|| tool.get(native)) {
                if wire == "requestedPermissions" {
                    call[wire] = value.clone();
                } else {
                    request[wire] = value.clone();
                }
            }
        }
        request["toolCall"] = call;
        registry()?
            .validate_approval_request(&request)
            .map_err(|_| rejected("approval_request_invalid"))?;
        if !aw_adapter::input::approval_input_matches(raw, &tool["input"])
            || replacement
                .is_some_and(|r| !aw_adapter::input::approval_input_matches(&r.raw, &r.input))
        {
            return Err(rejected("approval_input_mismatch"));
        }
        let digest = registry()?
            .approval_request_digest(&request)
            .map_err(|_| rejected("approval_request_invalid"))?;
        let release = origin
            .filter(|_| original["name"] == "tool.before")
            .and_then(|call| {
                let provider = call["provider"].as_str()?;
                if !instance.host.accepts_approval_release(provider) {
                    return None;
                }
                Some(Release {
                    cleanup_unconfirmed: Arc::clone(&instance.approval_cleanup_unconfirmed),
                    owner_cancelled,
                    host: Arc::clone(&instance.host),
                    message: ApprovalRelease {
                        provider: provider.to_owned(),
                        invoke_request_id: call["request_id"].as_str()?.to_owned(),
                        step_id: call["step_id"].as_str()?.to_owned(),
                        event_id: event.to_owned(),
                        approval_id: request_id.clone(),
                    },
                })
            });
        let mut entries = self.approvals.entries()?;
        if cancelled.load(Ordering::Acquire) || entries.contains_key(event) {
            return Err(rejected("approval_unavailable"));
        }
        self.audit.append(
            event,
            json!({"phase":"approval_requested","request_id":request_id,"digest":digest}),
        )?;
        entries.insert(
            event.into(),
            PendingApproval {
                release,
                request,
                root,
                owner_revision,
                caller_input: raw.into(),
                digest,
                opened,
                opened_at_ms,
                expiry: opened + timeout,
                caller_until: opened + CALLER_LEASE,
                cancelled,
                execution: execution.cloned(),
                delivered: false,
                decision: None,
            },
        );
        Ok(json!({"approval_pending":request_id,"event_id":event}))
    }

    pub(super) fn approval_next(&self, root: &str, active: &[String]) -> Result<Value> {
        if !crate::wire::valid_active_approvals(active) {
            return Err(rejected("approval_active_invalid"));
        }
        let mut cancelled: std::collections::BTreeSet<_> =
            active.iter().map(String::as_str).collect();
        let instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let mut entries = self.approvals.entries()?;
        let now = Instant::now();
        let mut request = Value::Null;
        for p in entries.values_mut().filter(|p| {
            p.root == root
                && p.live(&instances)
                && now < p.expiry
                && now < p.caller_until
                && !p.cancelled.load(Ordering::Acquire)
                && p.decision.is_none()
        }) {
            let id = p.request["requestId"]
                .as_str()
                .ok_or_else(|| rejected("approval_unknown"))?;
            if !cancelled.remove(id) && request.is_null() {
                request = p.request.clone();
                p.delivered = true;
            }
        }
        drop(entries);
        drop(instances);
        Ok(json!({"request":request,"cancelled":cancelled}))
    }

    pub(super) fn approval_reply(&self, root: &str, response: &Value) -> Result<Value> {
        let instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let mut entries = self.approvals.entries()?;
        let p = entries
            .values_mut()
            .find(|p| p.root == root && p.request["requestId"] == response["requestId"])
            .ok_or_else(|| rejected("approval_unknown"))?;
        let now = Instant::now();
        let deadline = p.expiry.min(p.caller_until);
        if !p.live(&instances)
            || !p.delivered
            || p.decision.is_some()
            || p.cancelled.load(Ordering::Acquire)
            || now >= deadline
        {
            return Err(rejected("approval_closed"));
        }
        let decision = response_outcome(&p.request, response, p.opened_at_ms, now - p.opened)?;
        if Instant::now() >= deadline || p.cancelled.load(Ordering::Acquire) {
            return Err(rejected("approval_closed"));
        }
        p.decision = Some(decision);
        Ok(json!({"accepted":true}))
    }

    pub(super) fn resume_approval(
        &self,
        event: &str,
        request_id: &str,
        raw: &str,
        cwd: &Value,
        host_event: &aw_host::Event<'_>,
        retirement: &mut Retirement,
    ) -> Result<Value> {
        let instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let mut entries = self.approvals.entries()?;
        let p = entries
            .get_mut(event)
            .filter(|p| p.request["requestId"] == request_id)
            .ok_or_else(|| rejected("approval_unknown"))?;
        let now = Instant::now();
        let stop = if !p.live(&instances)
            || p.cancelled.load(Ordering::Acquire)
            || now >= p.caller_until
        {
            Some(CANCELLED)
        } else if now >= p.expiry {
            Some(EXPIRED)
        } else if p.caller_input != raw || p.request["toolCall"]["cwd"] != *cwd {
            Some(SNAPSHOT_CHANGED)
        } else {
            p.caller_until = now + CALLER_LEASE;
            match p.decision {
                None => return Ok(json!({"approval_pending":request_id,"event_id":event})),
                Some(ApprovalDecision::AllowOnce) => None,
                Some(ApprovalDecision::RejectOnce) => Some(REJECTED),
                Some(ApprovalDecision::Cancelled) => Some(CANCELLED),
            }
        };
        let mut p = entries
            .remove(event)
            .ok_or_else(|| rejected("approval_unknown"))?;
        // Once removed, the approval cannot be discarded at retirement.
        // Any failure before a decision reaches the caller cancels the check.
        retirement.take(&mut p, CANCELLED);
        drop(entries);
        drop(instances);
        let id = p.request["instanceId"]
            .as_str()
            .ok_or_else(|| rejected("approval_unknown"))?;
        if let Err(error) = self.check_execution_admission(id, p.execution.as_ref()) {
            p.cancelled.store(true, Ordering::Release);
            self.resolve_approval(event, &p, Some(CANCELLED))?;
            return Err(error);
        }
        let instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let live = p.live(&instances) && !p.cancelled.load(Ordering::Acquire);
        let stop = if live { stop } else { Some(CANCELLED) };
        self.resolve_approval(event, &p, stop)?;
        let stop = if let Some(stop) = stop {
            stop
        } else {
            // Shutdown can cancel the call while the decision is being synced.
            let interrupted = if p.cancelled.load(Ordering::Acquire) {
                CANCELLED
            } else if Instant::now() >= p.expiry {
                EXPIRED
            } else {
                *retirement = Retirement::default();
                host_event.resume_after_approval(p.opened.elapsed());
                return Ok(json!({"decision":"allow_once"}));
            };
            self.audit.append(
                event,
                json!({
                    "phase":"approval_resume_aborted", "request_id":request_id,
                    "digest":p.digest, "decision":interrupted.code
                }),
            )?;
            interrupted
        };
        p.cancelled.store(true, Ordering::Release);
        retirement.stop = Some(stop);
        Ok(json!({"decision":"block","reason_code":stop.code}))
    }

    pub(crate) fn cancel_undelivered_approval(&self, event: &str) {
        if let Ok(entries) = self.approvals.entries() {
            if let Some(pending) = entries.get(event) {
                pending.cancelled.store(true, Ordering::Release);
            }
        }
    }

    fn resolve_approval(&self, event: &str, p: &PendingApproval, stop: Option<Stop>) -> Result<()> {
        #[cfg(test)]
        self.approvals.resolving.store(true, Ordering::Release);
        self.audit.append(
            event,
            json!({
                "phase":"approval_resolved", "request_id":p.request["requestId"],
                "digest":p.digest, "decision":stop.map_or("allow_once", |s| s.code)
            }),
        )?;
        Ok(())
    }

    pub(super) fn discard_approval(&self, event: &str, retirement: &mut Retirement) -> Result<()> {
        let Some(mut p) = self.approvals.entries()?.remove(event) else {
            return Ok(());
        };
        let stop = if Instant::now() >= p.expiry {
            EXPIRED
        } else {
            CANCELLED
        };
        retirement.take(&mut p, stop);
        self.resolve_approval(event, &p, Some(stop))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reply_deadline_follows_elapsed_time_after_a_forward_wall_clock_jump() {
        let opened_at_ms = 1_000;
        let request = json!({"version":VERSION,"requestId":"req","sessionId":"s",
            "instanceId":"i","configRevision":"a".repeat(64),"event":"permission.request",
            "toolCall":{"toolCallId":"call","name":"read","rawInputJson":"{}","cwd":null},
            "expiresAtMs":opened_at_ms + 100});
        let response = json!({"version":VERSION,"requestId":"req","decision":"allow_once"});
        // Wall time has advanced beyond the advertised expiry before the reply arrives.
        assert!(registry()
            .unwrap()
            .approval_outcome(&request, &response, opened_at_ms + 500)
            .is_err());
        assert_eq!(
            response_outcome(
                &request,
                &response,
                opened_at_ms,
                Duration::from_micros(99_999)
            )
            .unwrap(),
            ApprovalDecision::AllowOnce
        );
        assert!(response_outcome(
            &request,
            &response,
            opened_at_ms,
            Duration::from_millis(100)
        )
        .is_err());
    }
}

#[cfg(test)]
#[path = "../../tests/fixtures/approval_retirement.rs"]
mod retirement_tests;
