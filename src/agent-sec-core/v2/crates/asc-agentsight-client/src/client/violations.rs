//! Match normalized process violations to the live enforcer, never to a desired policy alone.

use super::{
    AgentSightClient, AgentSightHttpMethod, AgentSightHttpRequest, AgentSightTransport,
    EnforcementBinding, EnforcementState, FileProtectionTargetKind,
    enforcer::{PROTOCOL, exchange},
    target_binding_id,
};
use crate::{ProcessIdentityResolver, process::process_lineage};
use asc_policy_types::{
    binding::PreparedBinding, identifiers::Revision, process_discovery::ProcessIdentity,
    target::TargetRef,
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::ops::RangeInclusive;
use std::path::Path;
use std::time::{Duration, Instant};
use uuid::Uuid;

pub(crate) const VIOLATIONS_PATH: &str = "/enforcement/violations";

/// One operation observed for a committed Sight Binding. The original Sight
/// reason can contain paths and other sensitive text even without a resource.
#[derive(serde::Serialize)]
pub struct FileDenial {
    binding_id: Uuid,
    policy_id: Option<Uuid>,
    policy_revision: Revision,
    operation: &'static str,
    reason: Option<String>,
    resource: Option<Resource>,
}

#[derive(serde::Serialize)]
struct Resource {
    name: String,
    path_sha256: String,
}

fn public_resource(path: &str) -> Option<Resource> {
    let name = path.rsplit('/').next()?;
    if path.len() > 4096
        || path
            .strip_prefix('/')?
            .split('/')
            .any(|s| matches!(s, "" | "." | ".."))
        || path.chars().any(char::is_control)
        || name.len() > 64
        || !name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
    {
        return None;
    }
    Some(Resource {
        name: name.into(),
        path_sha256: super::reconciliation::digest(path.as_bytes())
            .strip_prefix("sha256:")?
            .into(),
    })
}

/// One same-view lookup rooted at the requested process. Ancestors can
/// supply a Binding, but an event must belong to the requested subtree.
pub struct ProcessFileQuery<'a> {
    /// Verified process identities in the daemon's PID view.
    pub lineage: &'a [ProcessIdentity],
    /// Sight records occurrence time in Unix epoch nanoseconds.
    pub window: RangeInclusive<u64>,
    /// Response bound. Keep one extra match to detect a partial list.
    pub limit: usize,
    /// Private, peer-checked v5 socket for active Binding reads.
    pub enforcer: &'a Path,
    /// One budget for all observations.
    pub deadline: Instant,
    /// Optional public exact read target selected by the daemon owner.
    pub public_file: Option<&'a str>,
}

#[derive(Deserialize)]
struct Page {
    violations: Vec<ViolationEvent>,
}

#[derive(Deserialize)]
struct ViolationEvent {
    event_id: Uuid,
    binding_id: Uuid,
    policy_id: String,
    policy_revision: String,
    pid: u32,
    process_start_time: u64,
    occurred_at_ns: u64,
    operation: String,
    effect: String,
    blocked: bool,
    killed: bool,
    target: String,
    rule_id: Option<String>,
    reason: Option<String>,
}

impl ViolationEvent {
    fn event_process(
        &self,
        binding: &EnforcementBinding,
        query: &ProcessFileQuery<'_>,
        resolver: &dyn ProcessIdentityResolver,
    ) -> Option<ProcessIdentity> {
        let agent = query.lineage.first()?;
        let pid = i32::try_from(self.pid).ok()?;
        let (_, start_time) = resolver.parent_and_start(pid)?;
        // Sight always reports the deployed leader for the Binding root.
        // For descendants it pairs the TGID with the triggering task's ticks.
        // A later start alone cannot establish thread-group membership.
        if self.process_start_time != start_time
            && (pid == binding.request.root_pid
                || self.process_start_time < start_time
                || !resolver.has_live_thread(self.pid, self.process_start_time, query.deadline))
        {
            return None;
        }
        let worker = ProcessIdentity {
            pid: self.pid,
            start_time,
            ..agent.clone()
        };
        process_lineage(resolver, &worker)?
            .contains(agent)
            .then_some(worker)
    }

    fn summary(
        &self,
        binding: &EnforcementBinding,
        query: &ProcessFileQuery<'_>,
        resolver: &dyn ProcessIdentityResolver,
    ) -> Option<(ProcessIdentity, FileDenial)> {
        let request = &binding.request;
        if !self.blocked
            || self.killed
            || self.effect != "block"
            || self.policy_id != request.policy_id
            || self.policy_revision != request.policy_revision
            || !query.window.contains(&self.occurred_at_ns)
        {
            return None;
        }
        let policy = request.file_protection_policy.as_ref()?;
        // Sight numbers normalized targets from one. Never interpret a rule
        // index against an unsorted or unmerged request.
        let rule = self
            .rule_id
            .as_deref()?
            .strip_prefix("file-protection-target-")?;
        let index = rule.parse::<usize>().ok()?;
        let target = policy.targets.get(index.checked_sub(1)?)?;
        if rule != index.to_string()
            || !policy.targets.is_sorted_by(|a, b| a.path < b.path)
            || target.kind != FileProtectionTargetKind::ExactFile
            || !target.exclusions.is_empty()
            || matches!(self.target.as_str(), "" | "." | "..")
        {
            return None;
        }
        let operation = match self.operation.as_str() {
            "read" if target.protections.read => "read",
            "ordinary_write" if target.protections.ordinary_write => "write",
            "unlink" if target.protections.delete => "delete",
            _ => return None,
        };
        // Exact read/write guards follow the inode. An alternate basename can
        // explain the rule hit, but cannot prove which pathname was opened.
        // Unlink is a directory-entry decision and requires a matching name.
        let same_name = self.target == target.path
            || target.path.rsplit('/').next() == Some(self.target.as_str());
        if !same_name && (operation == "delete" || self.target.contains('/')) {
            return None;
        }
        let worker = self.event_process(binding, query, resolver)?;
        // A verified action permits a Binding-level summary. Public resource
        // disclosure still requires the entire opted-in singleton read policy.
        let resource = query
            .public_file
            .filter(|path| {
                same_name
                    && operation == "read"
                    && *path == target.path
                    && policy.targets.len() == 1
                    && !target.protections.delete
                    && !target.protections.ordinary_write
            })
            .and_then(public_resource);
        Some((
            worker,
            FileDenial {
                binding_id: self.binding_id,
                policy_id: Uuid::parse_str(&request.policy_id).ok(),
                policy_revision: Revision::new(request.policy_revision.parse().ok()?).ok()?,
                operation,
                reason: self.reason.clone(),
                resource,
            },
        ))
    }
}

// The dashboard's Binding list is persisted desired state. Read the actual
// enforcer instead and never return its request bodies.
fn live(query: &ProcessFileQuery<'_>) -> Option<Vec<Value>> {
    let id = Uuid::new_v4();
    let mut frame = serde_json::to_vec(&json!({
        "protocol_version":PROTOCOL,"request_id":id,"command":{"command":"list_bindings"}
    }))
    .ok()?;
    frame.push(b'\n');
    let response = exchange(query.enforcer, &frame, query.deadline).ok()?;
    let mut reply: Value = serde_json::from_slice(&response).ok()?;
    if reply["protocol_version"] != PROTOCOL
        || reply["request_id"] != id.to_string()
        || reply["result"]["Ok"]["response"] != "bindings"
    {
        return None;
    }
    let Value::Array(bindings) = reply["result"]["Ok"]["data"].take() else {
        return None;
    };
    Some(bindings)
}

fn active(bindings: &[Value], id: &str) -> Option<EnforcementBinding> {
    let mut matching = bindings.iter().filter(|b| b["request"]["binding_id"] == id);
    let binding: EnforcementBinding = serde_json::from_value(matching.next()?.clone()).ok()?;
    (matching.next().is_none()
        && binding.state == EnforcementState::Enforced
        && binding.domain_id.is_some_and(|id| id > 0)
        && binding.request.policy_mode == "enforce"
        && binding.request.valid_policy())
    .then_some(binding)
}

impl<T: AgentSightTransport, R: ProcessIdentityResolver> AgentSightClient<T, R> {
    /// Pin a PID from the daemon's local process view before looking up deployments.
    pub fn current_process(&self, pid: u32) -> Option<ProcessIdentity> {
        let id = i32::try_from(pid).ok()?;
        Some(ProcessIdentity {
            pid,
            start_time: self.process_identity.parent_and_start(id)?.1,
            pid_namespace: self.process_identity.pid_namespace(id).ok()?,
            boot_id: self.process_identity.boot_id().ok()?,
        })
    }

    /// Verify a process instance and read its live, same-view ancestors.
    pub fn process_lineage(&self, agent: &ProcessIdentity) -> Option<Vec<ProcessIdentity>> {
        process_lineage(&self.process_identity, agent)
    }

    /// Read the newest 100 events without consuming them, using one page across
    /// all eligible ancestor deployments. The caller must truncate the extra
    /// entry and mark the result incomplete before disclosing summaries.
    /// A verified miss is an empty page. An unavailable or inconsistent
    /// backend returns no page so callers can report a failed lookup.
    pub fn process_file_denials<'a>(
        &self,
        query: &ProcessFileQuery<'_>,
        deployments: impl Iterator<Item = (&'a PreparedBinding, &'a TargetRef, Revision)>,
    ) -> Option<Vec<FileDenial>> {
        let bindings = live(query)?;
        let mut candidates = std::collections::HashMap::new();
        for (spec, target, revision) in deployments {
            let root = spec.scope.instance.process()?;
            let id = self.decode_target(target).ok()?;
            if revision > spec.binding_revision
                || !query.lineage.contains(root)
                || target_binding_id(&spec.binding_id, revision) != id
            {
                return None;
            }
            let Some(binding) = active(&bindings, &target.id) else {
                continue;
            };
            let request = &binding.request;
            if u32::try_from(request.root_pid).ok() != Some(root.pid)
                || request.process_start_time != root.start_time
                || request.policy_id != spec.policy.policy_id.as_str()
                || request.policy_revision.parse::<u32>().ok()? > spec.policy.revision.get()
                || (revision == spec.binding_revision
                    && request.policy_revision != spec.policy.revision.get().to_string())
            {
                continue;
            }
            if request.file_protection_policy.is_some() && candidates.insert(id, binding).is_some()
            {
                return None;
            }
        }
        if candidates.is_empty() {
            return Some(Vec::new());
        }
        for attempt in 0..=4 {
            if Instant::now() >= query.deadline {
                return None;
            }
            let response = self
                .send(&AgentSightHttpRequest {
                    method: AgentSightHttpMethod::Get,
                    path: VIOLATIONS_PATH.into(),
                    body: None,
                })
                .ok()?;
            if response.status != 200 {
                return None;
            }
            let mut page: Page = serde_json::from_slice(&response.body).ok()?;
            if page.violations.len() > 100 {
                return None;
            }
            page.violations
                .sort_by_key(|e| std::cmp::Reverse(e.occurred_at_ns));
            let mut matches = page
                .violations
                .iter()
                .take_while(|_| Instant::now() < query.deadline)
                .filter_map(|event| {
                    let binding = candidates.get(&event.binding_id)?;
                    let (worker, summary) =
                        event.summary(binding, query, &self.process_identity)?;
                    Some((event, binding, worker, summary))
                });
            // Keep the original page and window. If an individual worker exits
            // during the enforcer check, refill from older matches on that page.
            let hits: Vec<_> = matches
                .by_ref()
                .take(query.limit.saturating_add(1))
                .collect();
            if !hits.is_empty() {
                let current = live(query)?;
                let mut summaries = Vec::with_capacity(hits.len());
                let mut seen = std::collections::HashSet::new();
                for (event, binding, worker, summary) in hits.into_iter().chain(matches) {
                    if !seen.insert(event.event_id)
                        || active(&current, &binding.request.binding_id)?.ne(binding)
                        || Instant::now() >= query.deadline
                    {
                        return None;
                    }
                    if event
                        .event_process(binding, query, &self.process_identity)
                        .as_ref()
                        != Some(&worker)
                    {
                        continue;
                    }
                    summaries.push(summary);
                    if summaries.len() > query.limit {
                        break;
                    }
                }
                return (Instant::now() < query.deadline).then_some(summaries);
            }
            if attempt < 4 && Instant::now() + Duration::from_millis(10) < query.deadline {
                std::thread::sleep(Duration::from_millis(10));
            } else {
                break;
            }
        }
        (Instant::now() < query.deadline).then(Vec::new)
    }
}
