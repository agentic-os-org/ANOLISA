//! Official ActPlane adapter and Linux backend.

use std::collections::HashMap;
use std::fs;
use std::mem::MaybeUninit;
use std::net::{IpAddr, SocketAddr};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::Receiver;
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread::{self, JoinHandle};
use std::time::{SystemTime, UNIX_EPOCH};

use actplane_ifc_compiler::{Compiled, compile_str};
use agentsight_enforcement_protocol::{
    ApplyCredentialPolicy, ApplyPolicy, Binding, BindingState, CredentialExfiltrationPolicy,
    DestinationClass, Effect, EnforcementCapabilities, EventIdentity, FileAction, FileDecision,
    FileProtectionExclusionKind, FileProtectionTargetKind, HealthStatus, NetworkAction,
    NetworkDirection, PROTOCOL_VERSION, PolicyDecision, PolicyMode, ReplaceFailureCode,
    ReplaceOutcome, ReplacePolicy, ReplaceValidationError, ReplacementPolicy, SecurityEvent,
    SecurityEventKind, TaintTransition, TaintTransitionKind, ViolationEvent,
    classify_public_ipv4_destination,
};
use ebpf_ifc_engine::capability::{
    AUTH_ADD_LABEL, AUTH_BIND_RULE, AUTH_DECLASSIFY, AUTH_DELEGATE, AUTH_NARROW_SCOPE,
    AUTH_REQUIRE_GATE, CapState, TARGET_CHILD, TARGET_SELF,
};
use ebpf_ifc_engine::{
    GLOBAL_ACTIVE_DOMAIN_ID, INODE_GUARD_READ, INODE_GUARD_WRITE, PinnedEngine, ReloadHandle,
    Violation,
};
use thiserror::Error;
use uuid::Uuid;

use crate::backend::validate_apply_policy_payload;
use crate::event_hub::SecurityEventHub;
use crate::{BackendError, EnforcementBackend, EventHub, SubscriberClass};

mod file_protection_discovery;
mod file_protection_manifest;
mod file_protection_mountinfo;
mod file_protection_policy;
mod file_protection_resolver;
mod file_protection_runtime;
mod file_protection_topology;
mod file_protection_tree_scan;
mod inode_policy;
mod pid_tree_binding;
mod preexisting_maps;
mod process_adoption;
use file_protection_policy::{NormalizedFileProtectionPolicy, NormalizedFileProtectionTarget};
use file_protection_runtime::{ActiveFileProtection, PreparedFileProtection};
use inode_policy::InodePolicy;

fn normalize_actplane_policy_payload(
    request: &ApplyPolicy,
) -> Result<Option<NormalizedFileProtectionPolicy>, BackendError> {
    validate_apply_policy_payload(request)?;
    let Some(policy) = request.file_protection_policy.as_ref() else {
        return Ok(None);
    };
    if request.policy_mode != Some(PolicyMode::Enforce) {
        return Err(BackendError::CompileFailure(
            "structured file protection requires explicit policy_mode=enforce; audit and observe are unsupported".into(),
        ));
    }
    let normalized = file_protection_policy::normalize(policy)
        .map_err(|error| BackendError::CompileFailure(error.to_string()))?;
    Ok(Some(normalized))
}

/// Matches `/proc` entries lexically under a tree target minus its exclusions.
fn tree_scope(target: &NormalizedFileProtectionTarget) -> preexisting_maps::ProtectedScope {
    let mut subtree_prefixes = Vec::new();
    let mut exact_entries = Vec::new();
    for exclusion in &target.exclusions {
        match exclusion.kind {
            FileProtectionExclusionKind::DirectorySubtree => {
                subtree_prefixes.push(format!("{}/", exclusion.path))
            }
            FileProtectionExclusionKind::ExactEntry => exact_entries.push(exclusion.path.clone()),
        }
    }
    preexisting_maps::ProtectedScope::Tree {
        subtree_prefixes,
        exact_entries,
    }
}

fn source_label(compiled: Option<&Compiled>) -> Result<u64, BackendError> {
    match compiled {
        Some(compiled) => compiled
            .labels
            .get("COMMAND")
            .or_else(|| compiled.labels.get("AGENT"))
            .copied()
            .ok_or_else(|| {
                BackendError::CompileFailure(
                    "policy must declare a COMMAND or AGENT source label".into(),
                )
            }),
        None => Ok(1),
    }
}

// Compile-time guard: compiler and engine must agree on CConfig ABI size.
// If this fails, one crate's CRule definition was modified without updating the other.
const _: () = assert!(
    actplane_ifc_compiler::COMPILED_CONFIG_BLOB_SIZE == ebpf_ifc_engine::EXPECTED_CONFIG_BLOB_SIZE,
    "BPF ABI mismatch: actplane-ifc-compiler and ebpf-ifc-engine CConfig sizes diverged. \
     Update both crates' CRule/CConfig definitions to match."
);

/// Exact official upstream revision compiled into this adapter.
pub const ACTPLANE_REVISION: &str = "a62e5d9d96f91101cda019519053e950d532380a";

#[derive(Clone)]
struct ActiveBinding {
    binding: Binding,
    credential_policy: Option<CredentialExfiltrationPolicy>,
    /// Init-namespace TGID resolved independently of the procfs-local request PID.
    kernel_pid: i32,
    /// Namespace-init ticks subtracted from descendant kernel start times.
    procfs_start_time_bias: u64,
    reasons: Vec<String>,
    rule_names: Vec<String>,
    label_names: HashMap<u64, String>,
    // Retain file identities through detach, including failed cleanup retries.
    inode_policy: InodePolicy,
    file_protection: Option<Arc<Mutex<ActiveFileProtection>>>,
    pid_tree: Option<pid_tree_binding::PidTreeBinding>,
}

struct PreparedBinding {
    request: ApplyPolicy,
    kernel_pid: i32,
    procfs_start_time_bias: u64,
    credential_policy: Option<CredentialExfiltrationPolicy>,
    compiled: Option<Compiled>,
    inode_policy: InodePolicy,
    file_protection: Option<PreparedFileProtection>,
}

struct RuntimeState {
    bindings: Mutex<HashMap<u32, ActiveBinding>>,
    pid_trees: Mutex<pid_tree_binding::Trees>,
    events: EventHub,
    security_events: SecurityEventHub,
    runtime_error: Mutex<Option<String>>,
}

impl RuntimeState {
    fn new() -> Self {
        Self {
            bindings: Mutex::new(HashMap::new()),
            pid_trees: Mutex::new(pid_tree_binding::Trees::default()),
            events: EventHub::default(),
            security_events: SecurityEventHub::default(),
            runtime_error: Mutex::new(None),
        }
    }

    fn bindings(&self) -> MutexGuard<'_, HashMap<u32, ActiveBinding>> {
        self.bindings
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    fn runtime_error(&self) -> MutexGuard<'_, Option<String>> {
        self.runtime_error
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }
}

/// Official pinned ActPlane runtime behind the AgentSight backend contract.
pub struct ActPlaneBackend {
    engine: Arc<PinnedEngine>,
    reload: Arc<ReloadHandle>,
    _runtime_lock: fs::File,
    state: Arc<RuntimeState>,
    stop: Arc<AtomicBool>,
    poller: Mutex<Option<JoinHandle<()>>>,
    lifecycle: Mutex<()>,
    /// Init-namespace identity captured by BPF for control-plane map operations.
    control_pid: i32,
}

impl ActPlaneBackend {
    /// Opens or installs the singleton and starts its violation poller.
    ///
    /// # Errors
    ///
    /// Returns a kernel error when the pinned engine, exclusive runtime lock,
    /// reload handle, self-protection, initial cleanup, or event drain cannot be
    /// established.
    pub fn open() -> Result<Self, BackendError> {
        let runtime_lock = PinnedEngine::try_lock_runtime()
            .map_err(|error| kernel_error("lock singleton runtime", error))?;
        let engine = Arc::new(
            PinnedEngine::open_or_install_singleton()
                .map_err(|error| kernel_error("open pinned singleton", error))?,
        );
        let reload = Arc::new(
            engine
                .reload_handle()
                .map_err(|error| kernel_error("open reload handle", error))?,
        );
        let control_pid = reload
            .current_process_kernel_pid()
            .map_err(|error| kernel_error("resolve enforcer kernel pid", error))?;
        engine
            .protect_pid(control_pid)
            .map_err(|error| kernel_error("protect enforcer pid", error))?;
        let drained = prepare_runtime(
            || {
                let mut errors = inode_policy::clear(&engine);
                if let Err(error) = engine.clear_file_protection_generations() {
                    errors.push(format!(
                        "clear stale structured file-protection generations: {error}"
                    ));
                }
                if let Err(error) = reload.clear_runtime_state() {
                    errors.push(format!("clear stale runtime state: {error}"));
                }
                if errors.is_empty() {
                    Ok(())
                } else {
                    Err(BackendError::KernelFailure(errors.join("; ")))
                }
            },
            || {
                engine
                    .drain_pending_events()
                    .map_err(|error| kernel_error("drain stale pinned events", error))
            },
        )?;

        let state = Arc::new(RuntimeState::new());
        let stop = Arc::new(AtomicBool::new(false));
        let poller = spawn_poller(Arc::clone(&engine), Arc::clone(&state), Arc::clone(&stop));
        log::info!(
            "ActPlane engine ready: drained {drained} stale pinned events, violation poller started"
        );
        Ok(Self {
            engine,
            reload,
            _runtime_lock: runtime_lock,
            state,
            stop,
            poller: Mutex::new(Some(poller)),
            lifecycle: Mutex::new(()),
            control_pid,
        })
    }

    fn lifecycle(&self) -> MutexGuard<'_, ()> {
        self.lifecycle
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    fn structured_delete_ready(&self) -> bool {
        self.engine.supports_file_delete_guard() && ebpf_ifc_engine::bpf_lsm_active()
    }

    fn structured_ordinary_write_ready(&self) -> bool {
        self.structured_delete_ready() && self.engine.supports_file_permission_guard()
    }

    fn cleanup_binding(&self, id: u32, kernel_pid: i32) -> Vec<String> {
        let mut errors = Vec::new();
        if let Err(error) = self.engine.unbind_pid_from_domain(self.control_pid, id) {
            errors.push(format!("unbind control pid: {error}"));
        }
        if let Err(error) = self.engine.unbind_pid_from_domain(kernel_pid, id) {
            errors.push(format!("unbind target pid: {error}"));
        }
        if let Err(error) = self.reload.clear_runtime_state() {
            errors.push(format!("clear runtime state: {error}"));
        }
        errors.extend(inode_policy::clear(&self.engine));
        errors
    }

    fn prepare_binding(
        &self,
        request: ApplyPolicy,
        credential_policy: Option<CredentialExfiltrationPolicy>,
    ) -> Result<PreparedBinding, BackendError> {
        let normalized = normalize_actplane_policy_payload(&request)?;
        let requires_ordinary_write = normalized
            .as_ref()
            .is_some_and(|policy| policy.targets.iter().any(|target| target.ordinary_write));
        if normalized.is_some() && !self.structured_delete_ready() {
            return Err(BackendError::CompileFailure(
                "structured file protection requires the agent-file-guard profile and active BPF LSM"
                    .into(),
            ));
        }
        let requires_read = normalized
            .as_ref()
            .is_some_and(|policy| policy.targets.iter().any(|target| target.read));
        if requires_read && !self.engine.supports_file_read_guard() {
            return Err(BackendError::CompileFailure("file read protection requires attached file_open, file_permission, mmap_file and file_mprotect hooks".into()));
        }
        let requires_tree_read = normalized.as_ref().is_some_and(|policy| {
            policy
                .targets
                .iter()
                .any(|target| target.read && target.kind == FileProtectionTargetKind::DirectoryTree)
        });
        if requires_tree_read && !self.engine.supports_tree_read_guard() {
            return Err(BackendError::CompileFailure(
                "directory-tree read protection requires the attached path_link hook in addition to the file read hooks".into(),
            ));
        }
        if requires_ordinary_write && !self.structured_ordinary_write_ready() {
            return Err(BackendError::CompileFailure(
                "ordinary write protection requires the attached file_permission hook".into(),
            ));
        }
        let actual_start = read_process_start_time(request.root_pid)?;
        if actual_start != request.process_start_time {
            return Err(BackendError::StaleProcess {
                pid: request.root_pid,
            });
        }
        let identity =
            ebpf_ifc_engine::resolve_process_identity(request.root_pid, request.process_start_time)
                .map_err(|error| {
                    if error.kind() == std::io::ErrorKind::NotFound {
                        BackendError::StaleProcess {
                            pid: request.root_pid,
                        }
                    } else {
                        kernel_error("resolve target process kernel identity", error)
                    }
                })?;
        let kernel_pid = identity.kernel_pid;
        let procfs_start_time_bias = identity.procfs_start_time_bias;
        if let Some(policy) = normalized {
            let topology = file_protection_topology::prepare(
                &policy,
                request.root_pid,
                request.process_start_time,
            )?;
            // 预检与策略激活共用已固定的目标身份，不能查询 enforcer 的同名路径。
            let mut write_entries = Vec::new();
            for record in &topology.direct_targets {
                let target = &policy.targets[record.target_id as usize - 1];
                if target.ordinary_write {
                    write_entries.extend(preexisting_maps::structured_write_entries(
                        target,
                        &record.path,
                    )?);
                }
            }
            preexisting_maps::reject_preexisting_write_access(request.root_pid, &write_entries)?;
            let mut read_entries = Vec::new();
            for record in &topology.direct_targets {
                let target = &policy.targets[record.target_id as usize - 1];
                if !target.read {
                    continue;
                }
                let path = record.path.authored_path.clone();
                match target.kind {
                    FileProtectionTargetKind::ExactFile => {
                        read_entries.push(preexisting_maps::ProtectedEntry {
                            path,
                            scope: preexisting_maps::ProtectedScope::Exact {
                                dev: record.path.identity.dev,
                                ino: record.path.identity.ino,
                            },
                        });
                    }
                    FileProtectionTargetKind::DirectoryTree => {
                        // Identities catch mappings made through aliases; the
                        // prefix still catches mapped files unlinked before the walk.
                        let files =
                            file_protection_tree_scan::scan_read_tree(target, &record.path)?;
                        read_entries.push(preexisting_maps::ProtectedEntry {
                            path: path.clone(),
                            scope: preexisting_maps::ProtectedScope::Identities { files },
                        });
                        read_entries.push(preexisting_maps::ProtectedEntry {
                            path,
                            scope: tree_scope(target),
                        });
                    }
                }
            }
            preexisting_maps::reject_preexisting_read_mappings(request.root_pid, &read_entries)?;
            return Ok(PreparedBinding {
                request,
                kernel_pid,
                procfs_start_time_bias,
                credential_policy,
                compiled: None,
                inode_policy: InodePolicy::default(),
                file_protection: Some(PreparedFileProtection { policy, topology }),
            });
        }

        let compiled = compile_str(&request.policy_dsl).map_err(BackendError::CompileFailure)?;
        // Surface compile-time warnings (e.g. an endpoint pattern that lowered
        // to a match-nothing matcher) so the degradation is visible instead of
        // silently installing a rule that never fires.
        for warning in &compiled.warnings {
            log::warn!(
                "policy compile warning (binding_id={}): {warning}",
                request.binding_id
            );
        }
        source_label(Some(&compiled))?;
        let inode_policy = InodePolicy::prepare(
            &request.policy_dsl,
            &compiled,
            self.engine.inode_guard_mode(),
            request.root_pid,
        )?;
        preexisting_maps::reject_preexisting_write_access(
            request.root_pid,
            &inode_policy.protected_identities(),
        )?;
        Ok(PreparedBinding {
            request,
            kernel_pid,
            procfs_start_time_bias,
            credential_policy,
            compiled: Some(compiled),
            inode_policy,
            file_protection: None,
        })
    }

    fn install_prepared_locked(
        &self,
        bindings: &mut HashMap<u32, ActiveBinding>,
        prepared: PreparedBinding,
        runtime_domain: Option<u32>,
    ) -> Result<Binding, BackendError> {
        let PreparedBinding {
            request,
            kernel_pid,
            procfs_start_time_bias,
            credential_policy,
            compiled,
            inode_policy,
            file_protection,
        } = prepared;
        let label = source_label(compiled.as_ref())?;
        let id = runtime_domain.unwrap_or_else(|| domain_id(request.binding_id));
        // Exact-file ordinary-write and read protection ride the inode-guard
        // fast path: guarded opens, reads, writes, truncates and mappings of the
        // held inode are denied in every mediation hook without adding
        // classification stack depth to the hooks. Identities are collected
        // before staging, but the guards are installed only after staging
        // succeeds: main's contract is that a staging failure returns without
        // kernel state, and the guard stays inert until the domain is seeded
        // below. Detach clears it with the other inode guards.
        let guard_identities: HashMap<(u64, u32), (u32, u32)> = file_protection
            .as_ref()
            .map(|prepared| {
                prepared
                    .topology
                    .direct_targets
                    .iter()
                    .filter(|record| {
                        let target = &prepared.policy.targets[record.target_id as usize - 1];
                        (target.ordinary_write || target.read)
                            && target.kind == FileProtectionTargetKind::ExactFile
                    })
                    .fold(HashMap::new(), |mut guards, record| {
                        let target = &prepared.policy.targets[record.target_id as usize - 1];
                        let flags = (u32::from(target.ordinary_write) * INODE_GUARD_WRITE)
                            | (u32::from(target.read) * INODE_GUARD_READ);
                        let entry = guards
                            .entry((record.path.identity.ino, record.path.identity.dev))
                            .or_insert((record.target_id, 0));
                        entry.1 |= flags;
                        guards
                    })
            })
            .unwrap_or_default();
        let structured_targets: Vec<(FileProtectionTargetKind, String)> = file_protection
            .as_ref()
            .map(|prepared| {
                prepared
                    .policy
                    .targets
                    .iter()
                    .map(|target| (target.kind, target.path.clone()))
                    .collect()
            })
            .unwrap_or_default();
        let staged_file_protection = match file_protection {
            Some(prepared) => Some(prepared.stage(
                &self.engine,
                id,
                request.binding_id,
                &request.policy_revision,
            )?),
            None => None,
        };
        for ((ino, dev), (target_id, flags)) in guard_identities {
            self.engine
                .guard_inode(ino, dev, flags, id, target_id)
                .map_err(|error| {
                    let cleanup = self.cleanup_binding(id, kernel_pid);
                    let context = format!("guard exact-file inode (flags {flags:#x})");
                    kernel_error_with_cleanup(&context, error, cleanup)
                })?;
        }
        self.engine
            .seed_label_in_domain(kernel_pid, id, label)
            .map_err(|error| {
                let cleanup = self.cleanup_binding(id, kernel_pid);
                kernel_error_with_cleanup("seed target process domain", error, cleanup)
            })?;

        // Rebind coverage: detaching a binding clears cap_task but leaves the
        // tree's per-domain state behind, so processes that joined the session
        // under the previous binding silently fall out of every policy when
        // the binding is recreated. Move the surviving tree into the fresh
        // domain and keep the outcome visible through the binding message.
        let migration = self
            .engine
            .migrate_session_tree(kernel_pid, id)
            .map_err(|error| {
                let cleanup = self.cleanup_binding(id, kernel_pid);
                kernel_error_with_cleanup("migrate prior session tree", error, cleanup)
            })?;
        if !migration.failed_pids.is_empty() {
            log::warn!(
                "binding {} domain {}: {}",
                request.binding_id,
                id,
                migration.summary()
            );
        }

        if let Some(compiled) = compiled.as_ref() {
            let control_state = CapState {
                scope_id: 1,
                labels: label,
                authority_mask: AUTH_BIND_RULE
                    | AUTH_NARROW_SCOPE
                    | AUTH_ADD_LABEL
                    | AUTH_REQUIRE_GATE
                    | AUTH_DECLASSIFY
                    | AUTH_DELEGATE,
                target_mask: TARGET_SELF | TARGET_CHILD,
                gate_mask: u64::MAX,
                label_mask: u64::MAX,
                ..CapState::default()
            };
            if let Err(error) = self.engine.bind_state(self.control_pid, id, control_state) {
                let cleanup = self.cleanup_binding(id, kernel_pid);
                return Err(kernel_error_with_cleanup(
                    "bind control process",
                    error,
                    cleanup,
                ));
            }
            if let Err(error) =
                self.reload
                    .append_policy_delta(self.control_pid, id, &compiled.bytes)
            {
                let cleanup = self.cleanup_binding(id, kernel_pid);
                return Err(kernel_error_with_cleanup(
                    "append policy delta",
                    error,
                    cleanup,
                ));
            }
            if let Err(error) = self.engine.unbind_pid_from_domain(self.control_pid, id) {
                let cleanup = self.cleanup_binding(id, kernel_pid);
                return Err(kernel_error_with_cleanup(
                    "unbind control process",
                    error,
                    cleanup,
                ));
            }
        }

        let adoption = process_adoption::adopt(
            self.engine.as_ref(),
            request.root_pid,
            request.process_start_time,
            kernel_pid,
            self.control_pid,
            id,
        );
        let mut binding = Binding {
            request,
            state: if migration.failed_pids.is_empty() {
                BindingState::Enforced
            } else {
                BindingState::Degraded
            },
            message: if migration.is_empty() {
                None
            } else {
                Some(migration.summary())
            },
            domain_id: Some(id),
        };
        adoption.annotate(&mut binding);
        let (reasons, rule_names, label_names) = match compiled {
            Some(compiled) => (
                compiled.reasons,
                compiled.meta.into_iter().map(|meta| meta.name).collect(),
                compiled
                    .labels
                    .into_iter()
                    .map(|(name, mask)| (mask, name))
                    .collect(),
            ),
            None => {
                let mut reasons = vec![String::new()];
                let mut rule_names = vec![String::new()];
                // Tree denials report only the accessed basename, so the
                // reason names the protected root that matched.
                for (index, (kind, path)) in structured_targets.iter().enumerate() {
                    let target_id = index + 1;
                    let kind = match kind {
                        FileProtectionTargetKind::ExactFile => "exact_file",
                        FileProtectionTargetKind::DirectoryTree => "directory_tree",
                    };
                    reasons.push(format!(
                        "structured file protection target {target_id} ({kind} {path})"
                    ));
                    rule_names.push(format!("file-protection-target-{target_id}"));
                }
                (reasons, rule_names, HashMap::new())
            }
        };
        let mut active = ActiveBinding {
            binding: binding.clone(),
            credential_policy,
            kernel_pid,
            procfs_start_time_bias,
            reasons,
            rule_names,
            label_names,
            inode_policy,
            file_protection: None,
            pid_tree: None,
        };
        if let Err(error) = active.inode_policy.install(&self.engine, id) {
            let cleanup = self.cleanup_binding(id, kernel_pid);
            if !cleanup.is_empty() {
                // Keep descriptors and the binding available for a detach retry;
                // never allow inode reuse while a partial registration survives.
                active.binding.state = BindingState::Failed;
                active.binding.message = Some(cleanup.join("; "));
                bindings.insert(id, active);
            }
            return Err(kernel_error_with_cleanup(
                "install inode policy",
                error,
                cleanup,
            ));
        }
        if let Some(staged) = staged_file_protection {
            match staged.activate() {
                Ok(file_protection) => {
                    active.file_protection = Some(Arc::new(Mutex::new(file_protection)));
                }
                Err(error) => {
                    let cleanup = self.cleanup_binding(id, kernel_pid);
                    return Err(activation_error_with_cleanup(error, cleanup));
                }
            }
        }
        bindings.insert(id, active);
        Ok(binding)
    }

    fn apply_policy(
        &self,
        request: ApplyPolicy,
        credential_policy: Option<CredentialExfiltrationPolicy>,
    ) -> Result<Binding, BackendError> {
        let structured = normalize_actplane_policy_payload(&request)?.is_some();
        let pid_tree = self.engine.supports_pid_tree_policies();
        if pid_tree && (!structured || credential_policy.is_some()) {
            return Err(BackendError::UnsupportedEnvironment(
                "the PID tree validation profile only supports structured file policies".into(),
            ));
        }
        let _lifecycle = self.lifecycle();
        let mut bindings = self.state.bindings();
        if let Some(existing) = bindings
            .values()
            .find(|active| active.binding.request.binding_id == request.binding_id)
        {
            return if existing.binding.request == request
                && existing.credential_policy == credential_policy
            {
                Ok(existing.binding.clone())
            } else {
                Err(BackendError::BindingConflict(request.binding_id))
            };
        }
        if !bindings.is_empty()
            && (!pid_tree || bindings.values().any(|active| active.pid_tree.is_none()))
        {
            return Err(BackendError::BindingConflict(request.binding_id));
        }
        let binding_id = request.binding_id;
        let prepared = match self.prepare_binding(request, credential_policy) {
            Ok(prepared) => prepared,
            Err(error) => {
                log::warn!("policy apply rejected: binding_id={binding_id}: {error}");
                return Err(error);
            }
        };
        let result = if pid_tree {
            self.install_pid_tree_locked(&mut bindings, prepared)
        } else {
            self.install_prepared_locked(&mut bindings, prepared, None)
        };
        match &result {
            Ok(binding) => log::info!(
                "policy applied: binding_id={} root_pid={} domain_id={:?} state={:?}",
                binding.request.binding_id,
                binding.request.root_pid,
                binding.domain_id,
                binding.state
            ),
            Err(error) => log::error!("policy apply failed: binding_id={binding_id}: {error}"),
        }
        result
    }

    fn detach_binding_locked(
        &self,
        bindings: &mut HashMap<u32, ActiveBinding>,
        binding_id: Uuid,
    ) -> Result<(), BackendError> {
        let Some((id, active)) = bindings
            .iter()
            .find(|(_, active)| active.binding.request.binding_id == binding_id)
            .map(|(id, active)| (*id, active.clone()))
        else {
            return Err(BackendError::MissingBinding(binding_id));
        };
        if active.pid_tree.is_some() {
            if let Err(error) = self.cleanup_pid_tree_binding(id, &active) {
                if let Some(stored) = bindings.get_mut(&id) {
                    stored.binding.state = BindingState::Degraded;
                    stored.binding.message = Some(error.to_string());
                }
                return Err(error);
            }
            bindings.remove(&id);
            return Ok(());
        }
        if let Some(file_protection) = active.file_protection.as_ref() {
            let result = file_protection
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .deactivate_and_cleanup();
            if let Err(error) = result {
                if let Some(stored) = bindings.get_mut(&id) {
                    stored.binding.state = BindingState::Degraded;
                    stored.binding.message = Some(error.to_string());
                }
                return Err(error);
            }
        }
        let cleanup = self.cleanup_binding(id, active.kernel_pid);
        if !cleanup.is_empty() {
            if let Some(stored) = bindings.get_mut(&id) {
                stored.binding.state = BindingState::Degraded;
                stored.binding.message = Some(cleanup.join("; "));
            }
            return Err(BackendError::KernelFailure(cleanup.join("; ")));
        }
        bindings.remove(&id);
        Ok(())
    }
}

impl EnforcementBackend for ActPlaneBackend {
    fn health(&self) -> Result<HealthStatus, BackendError> {
        let runtime_error = self.state.runtime_error().clone();
        // Report file-guard coverage from the profile actually loaded into the
        // kernel, so callers can gate APPLY_READY on real enforcement capability
        // rather than a static assumption (closes the silent-false-positive gap).
        let mut capabilities = EnforcementCapabilities::actplane();
        // supports_file_delete_guard() reflects the feature set the loaded profile
        // reserves, but the enforce_path_unlink / enforce_path_rename LSM hooks are
        // only attached when BPF-LSM is active at load time. AND in the live LSM
        // state so a host without an active BPF-LSM reports file_delete_guard=false
        // (fail-closed) instead of advertising a capability that silently enforces
        // nothing.
        let file_guard_ready = self.structured_delete_ready();
        capabilities.file_delete_guard = file_guard_ready;
        capabilities.file_delete_guard_mode = file_guard_ready.then(|| {
            if self.engine.inode_guard_mode() {
                "inode".into()
            } else {
                "path".into()
            }
        });
        capabilities.file_entry_delete_protection = file_guard_ready;
        capabilities.directory_tree_delete_protection = file_guard_ready;
        capabilities.ordinary_write_protection = self.structured_ordinary_write_ready();
        capabilities.file_read_protection =
            file_guard_ready && self.engine.supports_file_read_guard();
        capabilities.directory_tree_read_protection =
            file_guard_ready && self.engine.supports_tree_read_guard();
        capabilities.static_mount_topology = file_guard_ready;
        let health = self.state.events.reflect_delivery_loss(HealthStatus {
            ready: runtime_error.is_none(),
            backend: "actplane".into(),
            capabilities,
            message: runtime_error,
        });
        Ok(self.state.security_events.reflect_delivery_loss(health))
    }

    fn apply(&self, request: ApplyPolicy) -> Result<Binding, BackendError> {
        self.apply_policy(request, None)
    }

    fn apply_credential_policy(
        &self,
        request: ApplyCredentialPolicy,
    ) -> Result<Binding, BackendError> {
        let (request, credential_policy) = credential_apply_request(request)?;
        self.apply_policy(request, Some(credential_policy))
    }

    fn replace(&self, request: ReplacePolicy) -> Result<ReplaceOutcome, BackendError> {
        let _lifecycle = self.lifecycle();
        let bindings = self.state.bindings();
        let target_id = match &request.replacement {
            ReplacementPolicy::Generic(target) => target.binding_id,
            ReplacementPolicy::Credential(target) => target.binding_id,
        };
        let actual = bindings
            .values()
            .find(|active| active.binding.request.binding_id == request.expected.request.binding_id)
            .or_else(|| {
                bindings
                    .values()
                    .find(|active| active.binding.request.binding_id == target_id)
            })
            .cloned();

        if let Err(error) = request.validate() {
            let exact_source = actual
                .as_ref()
                .is_some_and(|active| active.binding == request.expected);
            return Ok(if exact_source {
                ReplaceOutcome::SourceRetained {
                    binding: request.expected,
                    code: validation_failure_code(&error),
                }
            } else {
                ReplaceOutcome::Conflict {
                    code: ReplaceFailureCode::BindingConflict,
                }
            });
        }

        let (target_request, target_policy) = match request.replacement.clone() {
            ReplacementPolicy::Generic(target) => (target, None),
            ReplacementPolicy::Credential(target) => match credential_apply_request(target) {
                Ok((target, policy)) => (target, Some(policy)),
                Err(error) => {
                    return Ok(preparation_failure(
                        actual.as_ref(),
                        &request.expected,
                        &error,
                    ));
                }
            },
        };
        if let Some(active) = actual.as_ref()
            && active.binding.request == target_request
        {
            return if active.credential_policy == target_policy
                && request.validate_acknowledgement(&active.binding).is_ok()
            {
                Ok(ReplaceOutcome::Applied(active.binding.clone()))
            } else {
                Ok(ReplaceOutcome::Conflict {
                    code: ReplaceFailureCode::BindingConflict,
                })
            };
        }
        if let Some(active) = actual.as_ref()
            && active.binding != request.expected
        {
            return Ok(ReplaceOutcome::Conflict {
                code: ReplaceFailureCode::BindingConflict,
            });
        }
        let Some(active) = actual.as_ref() else {
            return Ok(ReplaceOutcome::Conflict {
                code: ReplaceFailureCode::BindingConflict,
            });
        };
        if active.credential_policy.as_ref()
            != request
                .source
                .credential_snapshot()
                .map(|snapshot| &snapshot.policy)
        {
            return Ok(ReplaceOutcome::SourceRetained {
                binding: request.expected,
                code: ReplaceFailureCode::BindingConflict,
            });
        }
        let _prepared_target = match self.prepare_binding(target_request, target_policy) {
            Ok(prepared) => prepared,
            Err(error) => {
                return Ok(preparation_failure(
                    actual.as_ref(),
                    &request.expected,
                    &error,
                ));
            }
        };
        Ok(unsupported_runtime_handoff(&request.expected))
    }

    fn detach(&self, binding_id: Uuid) -> Result<(), BackendError> {
        let _lifecycle = self.lifecycle();
        let mut bindings = self.state.bindings();
        self.detach_binding_locked(&mut bindings, binding_id)
    }

    fn bindings(&self) -> Result<Vec<Binding>, BackendError> {
        let mut bindings: Vec<_> = self
            .state
            .bindings()
            .values()
            .map(|active| active.binding.clone())
            .collect();
        bindings.sort_by_key(|binding| binding.request.binding_id);
        Ok(bindings)
    }

    fn subscribe(&self, id: Uuid, class: SubscriberClass) -> Receiver<ViolationEvent> {
        self.state.events.subscribe(id, class)
    }

    fn unsubscribe(&self, id: Uuid) {
        self.state.events.unsubscribe(id);
    }

    fn record_required_delivery_loss(&self, count: u64) {
        self.state.events.record_required_delivery_loss(count);
    }

    fn subscribe_security_events(&self) -> Receiver<SecurityEvent> {
        self.state.security_events.subscribe()
    }

    fn record_security_delivery_loss(&self, count: u64) {
        self.state.security_events.record_delivery_loss(count);
    }
}

fn prepare_runtime(
    clear: impl FnOnce() -> Result<(), BackendError>,
    drain: impl FnOnce() -> Result<usize, BackendError>,
) -> Result<usize, BackendError> {
    clear()?;
    drain()
}

impl Drop for ActPlaneBackend {
    fn drop(&mut self) {
        let active = self
            .state
            .bindings()
            .values()
            .map(|binding| binding.binding.request.binding_id)
            .collect::<Vec<_>>();
        for binding_id in active {
            let mut bindings = self.state.bindings();
            if let Err(error) = self.detach_binding_locked(&mut bindings, binding_id) {
                log::error!(
                    "agentsight-enforcer could not clear binding {binding_id} during shutdown: {error}"
                );
            }
        }
        // Also covers failed installs that left no active binding.
        for error in inode_policy::clear(&self.engine) {
            log::error!("agentsight-enforcer shutdown: {error}");
        }
        self.stop.store(true, Ordering::Release);
        let poller = self
            .poller
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .take();
        if let Some(poller) = poller
            && poller.join().is_err()
        {
            log::error!("agentsight-enforcer ActPlane poller panicked during shutdown");
        }
    }
}

fn spawn_poller(
    engine: Arc<PinnedEngine>,
    state: Arc<RuntimeState>,
    stop: Arc<AtomicBool>,
) -> JoinHandle<()> {
    thread::spawn(move || {
        let callback_state = Arc::clone(&state);
        if let Err(error) = engine.run(&stop, move |raw| {
            let active = callback_state.bindings().get(&raw.domain_id).cloned();
            if let Some(active) = active {
                publish_raw_violation(raw, &active, &callback_state);
            }
        }) {
            let message = format!("violation poller stopped: {error}");
            log::error!("{message}");
            *state.runtime_error() = Some(message);
        }
    })
}

/// Publishes one kernel event on both streams under a single identity.
///
/// `/api/enforcement/violations` resolves a violation's case through the
/// evidence ids stored in `risk_evidence_links`, so the raw violation and its
/// normalized sink evidence must carry the same `event_id`.
fn publish_raw_violation(raw: Violation, active: &ActiveBinding, state: &RuntimeState) {
    // A file-deletion violation and the audit evidence it stands for must share
    // one id; otherwise the violation row cannot resolve to the case built from
    // that evidence and the UI has nothing to link to.
    let file_evidence = file_deletion_events(&raw, active, state);
    let event_id = file_evidence
        .as_ref()
        .map_or_else(Uuid::new_v4, |events| events[0].event_id);
    state
        .events
        .publish(convert_violation(raw.clone(), active, event_id));
    if let Some(events) = file_evidence {
        // Correlation fails closed while referenced evidence is missing, so the
        // decision keeps its place behind the file event on the hub.
        for event in events {
            state.security_events.publish(event);
        }
    }
    if raw.op == 3
        && raw.provenance.is_some()
        && let Some(policy) = active.credential_policy.as_ref()
    {
        let label = active
            .label_names
            .get(&raw.matched_label)
            .cloned()
            .unwrap_or_else(|| format!("label-0x{:x}", raw.matched_label));
        match convert_security_events(raw, active, policy, &label, event_id) {
            Ok(events) => {
                for event in events {
                    state.security_events.publish(event);
                }
            }
            Err(error) => {
                let message = format!("normalize ActPlane evidence: {error}");
                log::error!("{message}");
                *state.runtime_error() = Some(message);
            }
        }
    }
}

fn domain_id(binding_id: Uuid) -> u32 {
    let bytes = binding_id.as_bytes();
    let id = bytes
        .chunks_exact(4)
        .map(|chunk| u32::from_be_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]))
        .fold(0, std::ops::BitXor::bitxor);
    match id {
        0 | GLOBAL_ACTIVE_DOMAIN_ID => 1,
        id => id,
    }
}

#[derive(Debug, Error, PartialEq, Eq)]
enum ProcessStatError {
    #[error("process stat is missing the command terminator")]
    MissingCommand,
    #[error("process stat is missing field 22")]
    MissingStartTime,
    #[error("process stat field 22 is not an unsigned integer")]
    InvalidStartTime,
}

fn parse_process_start_time(stat: &str) -> Result<u64, ProcessStatError> {
    let tail = stat
        .rsplit_once(") ")
        .map(|(_, tail)| tail)
        .ok_or(ProcessStatError::MissingCommand)?;
    tail.split_whitespace()
        .nth(19)
        .ok_or(ProcessStatError::MissingStartTime)?
        .parse()
        .map_err(|_| ProcessStatError::InvalidStartTime)
}

/// Reads a `/proc` text file, decoding non-UTF-8 bytes lossily.
///
/// `/proc/<pid>/stat` embeds a process name that may contain non-UTF-8 bytes.
/// Lossy decoding preserves the ASCII start-time field behind that name.
fn read_proc_text_lossy(path: &str) -> std::io::Result<String> {
    fs::read(path).map(|bytes| String::from_utf8_lossy(&bytes).into_owned())
}

fn read_process_start_time(pid: i32) -> Result<u64, BackendError> {
    let stat = read_proc_text_lossy(&format!("/proc/{pid}/stat"))
        .map_err(|error| BackendError::KernelFailure(format!("read /proc/{pid}/stat: {error}")))?;
    parse_process_start_time(&stat)
        .map_err(|error| BackendError::KernelFailure(format!("parse /proc/{pid}/stat: {error}")))
}

fn credential_apply_request(
    request: ApplyCredentialPolicy,
) -> Result<(ApplyPolicy, CredentialExfiltrationPolicy), BackendError> {
    let policy_dsl = compile_credential_exfiltration_policy(&request.policy)?;
    let policy = request.policy;
    Ok((
        ApplyPolicy {
            binding_id: request.binding_id,
            agent_id: request.agent_id,
            session_id: request.session_id,
            root_pid: request.root_pid,
            process_start_time: request.process_start_time,
            policy_id: policy.policy_id.clone(),
            policy_revision: policy.revision.to_string(),
            policy_dsl,
            policy_mode: Some(policy.mode),
            file_protection_policy: None,
        },
        policy,
    ))
}

fn replacement_failure_code(error: &BackendError) -> ReplaceFailureCode {
    crate::backend::backend_failure_code(error)
}

fn validation_failure_code(error: &ReplaceValidationError) -> ReplaceFailureCode {
    match error {
        ReplaceValidationError::CredentialPolicy(_)
        | ReplaceValidationError::PolicyPayload(_)
        | ReplaceValidationError::SourcePolicySnapshot(_) => ReplaceFailureCode::CompileFailure,
        ReplaceValidationError::SameBindingId
        | ReplaceValidationError::SourceNotEnforced
        | ReplaceValidationError::SourceDomainMissing
        | ReplaceValidationError::AgentMismatch
        | ReplaceValidationError::SessionMismatch
        | ReplaceValidationError::SourcePolicyMismatch
        | ReplaceValidationError::TargetAcknowledgementMismatch
        | ReplaceValidationError::RuntimeDomainMismatch => ReplaceFailureCode::BindingConflict,
    }
}

fn preparation_failure(
    actual: Option<&ActiveBinding>,
    expected: &Binding,
    error: &BackendError,
) -> ReplaceOutcome {
    let code = replacement_failure_code(error);
    if actual.is_some_and(|active| active.binding == *expected) {
        ReplaceOutcome::SourceRetained {
            binding: expected.clone(),
            code,
        }
    } else {
        ReplaceOutcome::Indeterminate { code }
    }
}

fn unsupported_runtime_handoff(source: &Binding) -> ReplaceOutcome {
    ReplaceOutcome::SourceRetained {
        binding: source.clone(),
        code: ReplaceFailureCode::UnsupportedHandoff,
    }
}

/// Translates the stable credential-exfiltration model into pinned ActPlane DSL.
///
/// The current ActPlane endpoint-condition ABI can represent one trusted target
/// per rule, so more than one is rejected. Observe and audit policies use notify
/// rules plus adapter-side TTL and `public_ipv4` filtering.
///
/// Enforce mode is rejected by design: the pinned kernel `block ... endpoint "*"`
/// rule cannot tell a public destination from a private one, so it would deny
/// loopback and RFC1918 traffic before userspace could classify it. Compilation
/// fails closed until the ABI can express public-only scope.
///
/// # Errors
///
/// Returns a compile failure for invalid policy fields, unsafe DSL literals,
/// unsupported enforcement semantics or trusted targets, or pinned compiler
/// rejection.
pub fn compile_credential_exfiltration_policy(
    policy: &CredentialExfiltrationPolicy,
) -> Result<String, BackendError> {
    policy
        .validate()
        .map_err(|error| BackendError::CompileFailure(error.to_string()))?;
    validate_label(&policy.taint_label)?;

    let mut sources = policy.source_patterns.clone();
    sources.sort();
    sources.dedup();
    for source in &sources {
        validate_literal("source pattern", source)?;
    }

    let mut trusted = policy.trusted_endpoints.clone();
    trusted.sort();
    trusted.dedup();
    for endpoint in &trusted {
        validate_literal("trusted endpoint", endpoint)?;
    }
    if trusted.len() > 1 {
        return Err(BackendError::CompileFailure(
            "the pinned ActPlane ABI supports one trusted endpoint exception per rule".into(),
        ));
    }
    // Enforce mode is rejected: the kernel LSM block rule uses `endpoint "*"`
    // which denies ALL outbound (including private/loopback), and the public/private
    // classification happens only after the kernel has already dropped the connection.
    // Until the BPF engine can express public-only scope, enforce remains unsafe.
    // TODO(roadmap): re-enable when ActPlane supports `scope public` or CIDR exclusions.
    if policy.mode == PolicyMode::Enforce {
        return Err(BackendError::CompileFailure(
            "enforce mode is not yet supported: kernel cannot distinguish public vs private destinations".into(),
        ));
    }

    let mut dsl = String::from("source AGENT = exec \"**\"\n");
    for source in sources {
        dsl.push_str(&format!(
            "source {} = file \"{}\"\n",
            policy.taint_label, source
        ));
    }
    dsl.push_str("rule agentsight-credential-exfiltration:\n  ");
    dsl.push_str("notify connect endpoint \"*\" if ");
    dsl.push_str(&policy.taint_label);
    if let Some(endpoint) = trusted.first() {
        dsl.push_str(" unless target \"");
        dsl.push_str(endpoint);
        dsl.push('"');
    }
    dsl.push_str("\n  because \"credential-derived data reached an untrusted network target\"\n");

    compile_str(&dsl).map_err(BackendError::CompileFailure)?;
    Ok(dsl)
}

fn validate_label(label: &str) -> Result<(), BackendError> {
    let valid = label.chars().enumerate().all(|(index, character)| {
        character == '_'
            || character.is_ascii_uppercase()
            || (index > 0 && character.is_ascii_digit())
    });
    if valid {
        Ok(())
    } else {
        Err(BackendError::CompileFailure(
            "taint label must use uppercase ASCII letters, digits, or underscore".into(),
        ))
    }
}

fn validate_literal(kind: &str, value: &str) -> Result<(), BackendError> {
    if value.is_empty()
        || value.len() >= 127
        || value
            .chars()
            .any(|character| character == '"' || character == '\\' || character.is_control())
    {
        return Err(BackendError::CompileFailure(format!(
            "{kind} contains unsupported DSL characters or exceeds 126 bytes"
        )));
    }
    Ok(())
}

fn convert_security_events(
    raw: Violation,
    active: &ActiveBinding,
    policy: &CredentialExfiltrationPolicy,
    taint_label: &str,
    sink_event_id: Uuid,
) -> Result<Vec<SecurityEvent>, BackendError> {
    convert_security_events_at(
        raw,
        active,
        policy,
        taint_label,
        now_ns(),
        monotonic_now_ns(),
        sink_event_id,
    )
}

fn convert_security_events_at(
    raw: Violation,
    active: &ActiveBinding,
    policy: &CredentialExfiltrationPolicy,
    taint_label: &str,
    observed_at_ns: u64,
    monotonic_now_ns: Option<u64>,
    sink_event_id: Uuid,
) -> Result<Vec<SecurityEvent>, BackendError> {
    let provenance = raw.provenance.as_ref().ok_or_else(|| {
        BackendError::KernelFailure("ActPlane connect violation lacks source provenance".into())
    })?;
    let monotonic_now_ns = monotonic_now_ns.ok_or_else(|| {
        BackendError::KernelFailure(
            "monotonic time is unavailable for credential taint TTL evaluation".into(),
        )
    })?;
    let taint_age_ns = monotonic_now_ns
        .checked_sub(provenance.timestamp_ns)
        .ok_or_else(|| {
            BackendError::KernelFailure(
                "credential provenance timestamp is newer than monotonic time".into(),
            )
        })?;
    let taint_ttl_ns = policy
        .taint_ttl_secs
        .checked_mul(1_000_000_000)
        .ok_or_else(|| BackendError::CompileFailure("taint TTL exceeds nanoseconds".into()))?;
    let destination_class = classify_destination(&raw.target);
    if taint_age_ns >= taint_ttl_ns
        || destination_class != DestinationClass::Public
        || policy
            .trusted_endpoints
            .iter()
            .any(|trusted| trusted_endpoint_covers(trusted, &raw.target))
    {
        return Ok(Vec::new());
    }
    let policy_revision = active
        .binding
        .request
        .policy_revision
        .parse::<u64>()
        .map_err(|_| {
            BackendError::CompileFailure(format!(
                "policy revision '{}' is not numeric",
                active.binding.request.policy_revision
            ))
        })?;
    let rule_id = active
        .rule_names
        .get(raw.rule_id as usize)
        .cloned()
        .or_else(|| Some(raw.rule_id.to_string()));
    let reason = active
        .reasons
        .get(raw.rule_id as usize)
        .cloned()
        .unwrap_or_else(|| "credential taint reached an untrusted network target".into());
    let sink_time = monotonic_to_epoch_ns(raw.timestamp_ns, monotonic_now_ns, observed_at_ns);
    let source_time =
        monotonic_to_epoch_ns(provenance.timestamp_ns, monotonic_now_ns, observed_at_ns);
    let source_start =
        process_start_time(active, provenance.pid, provenance.process_start_boottime);
    let target_start = process_start_time(active, raw.pid, raw.process_start_boottime);
    let source_identity = event_identity(active, provenance.pid, None, source_start);
    let sink_identity = event_identity(active, raw.pid, Some(raw.ppid), target_start);
    let source_event_id = Uuid::new_v4();
    let taint_event_id = Uuid::new_v4();
    let decision_event_id = Uuid::new_v4();
    let policy_id = active.binding.request.policy_id.clone();
    let source_path = redact_home_path(&provenance.target);
    let destination = raw.target.clone();

    Ok(vec![
        SecurityEvent {
            event_id: source_event_id,
            occurred_at_ns: source_time,
            observed_at_ns,
            identity: source_identity,
            kind: SecurityEventKind::FileAction(FileAction {
                policy_id: policy_id.clone(),
                policy_revision,
                operation: operation_name(provenance.op).into(),
                path: source_path,
                resource_class: "credential".into(),
                succeeded: true,
                errno: None,
                rule_id: rule_id.clone(),
            }),
        },
        SecurityEvent {
            event_id: taint_event_id,
            occurred_at_ns: source_time,
            observed_at_ns,
            identity: sink_identity.clone(),
            kind: SecurityEventKind::TaintTransition(TaintTransition {
                policy_id: policy_id.clone(),
                policy_revision,
                label: taint_label.into(),
                transition: if provenance.pid == raw.pid {
                    TaintTransitionKind::Add
                } else {
                    TaintTransitionKind::Inherit
                },
                source_pid: provenance.pid,
                source_process_start_time: source_start,
                target_pid: raw.pid,
                target_process_start_time: target_start,
                reason: "ActPlane reported the first source provenance for the matched label"
                    .into(),
            }),
        },
        SecurityEvent {
            event_id: sink_event_id,
            occurred_at_ns: sink_time,
            observed_at_ns,
            identity: sink_identity.clone(),
            kind: SecurityEventKind::NetworkAction(NetworkAction {
                policy_id: policy_id.clone(),
                policy_revision,
                direction: NetworkDirection::Outbound,
                destination: destination.clone(),
                destination_class,
                protocol: "tcp".into(),
                succeeded: !raw.blocked,
                errno: raw.blocked.then_some(libc::EPERM),
                rule_id: rule_id.clone(),
            }),
        },
        SecurityEvent {
            event_id: decision_event_id,
            occurred_at_ns: sink_time,
            observed_at_ns,
            identity: sink_identity,
            kind: SecurityEventKind::PolicyDecision(PolicyDecision {
                policy_id,
                policy_revision,
                source_event_id,
                sink_event_id,
                mode: policy.mode,
                requested_effect: effect(raw.effect),
                blocked: raw.blocked,
                killed: raw.killed,
                errno: raw.blocked.then_some(libc::EPERM),
                risk_score: if raw.blocked { 95 } else { 85 },
                reason,
            }),
        },
    ])
}

fn process_start_time(active: &ActiveBinding, pid: i32, start_boottime: u64) -> u64 {
    if pid == active.kernel_pid {
        active.binding.request.process_start_time
    } else {
        ebpf_ifc_engine::procfs_start_time_from_boottime(
            start_boottime,
            active.procfs_start_time_bias,
        )
        .unwrap_or(0)
    }
}

fn event_identity(
    active: &ActiveBinding,
    pid: i32,
    ppid: Option<i32>,
    process_start_time: u64,
) -> EventIdentity {
    EventIdentity {
        binding_id: active.binding.request.binding_id,
        agent_id: active.binding.request.agent_id.clone(),
        agent_name: None,
        session_id: active.binding.request.session_id.clone(),
        conversation_id: None,
        tool_call_id: None,
        pid,
        process_start_time,
        ppid,
        cgroup_id: None,
        protocol_version: PROTOCOL_VERSION,
        enforcer_version: env!("CARGO_PKG_VERSION").into(),
        actplane_revision: ACTPLANE_REVISION.into(),
    }
}

fn redact_home_path(path: &str) -> String {
    if let Some(relative) = path.strip_prefix("/root/") {
        return format!("~/{relative}");
    }
    if let Some(relative) = path.strip_prefix("/home/")
        && let Some((_, remainder)) = relative.split_once('/')
    {
        return format!("~/{remainder}");
    }
    path.into()
}

fn classify_destination(destination: &str) -> DestinationClass {
    classify_public_ipv4_destination(destination)
}

/// Splits a destination into its address and optional port.
///
/// Accepts both the bare address the kernel reports for a connect and the
/// `address:port` spelling product policies are written in.
fn destination_address(destination: &str) -> Option<(IpAddr, Option<u16>)> {
    if let Ok(address) = destination.parse::<IpAddr>() {
        return Some((address, None));
    }
    destination
        .parse::<SocketAddr>()
        .ok()
        .map(|socket| (socket.ip(), Some(socket.port())))
}

/// Whether a policy trusted endpoint exempts a reported destination.
///
/// The kernel reports a connect destination as a port-less dotted IPv4 address
/// (`ebpf-ifc-engine`'s `decode`), while operators author trusted endpoints as
/// `host:port` (the dashboard suggests `10.0.0.8:443`). Comparing the two as
/// strings therefore never exempts the target the operator named. Compare
/// addresses instead: an endpoint without a port covers every port, and one
/// with a port covers a destination reporting the same address. The kernel
/// reports no port at all, so a trusted endpoint that names one still exempts
/// its address. Hostnames are not resolved here and stay untrusted.
fn trusted_endpoint_covers(trusted: &str, destination: &str) -> bool {
    if trusted == destination {
        return true;
    }
    let Some((trusted_address, trusted_port)) = destination_address(trusted) else {
        return false;
    };
    let Some((destination_address, destination_port)) = destination_address(destination) else {
        return false;
    };
    if trusted_address != destination_address {
        return false;
    }
    destination_port.is_none_or(|port| trusted_port.is_none_or(|trusted| trusted == port))
}

/// Operations whose denial the file-deletion policy reports.
const FILE_DELETION_OPS: [u32; 3] = [5, 6, 7];

/// Builds the file event and the decision event for a file-deletion match.
///
/// Returns `None` for other operations and when the binding cannot yield a
/// numeric policy revision: a violation without a case is still honest, while a
/// case carrying an invented revision would be evidence that cannot be audited.
fn file_deletion_events(
    raw: &Violation,
    active: &ActiveBinding,
    state: &RuntimeState,
) -> Option<[SecurityEvent; 2]> {
    if !FILE_DELETION_OPS.contains(&raw.op) {
        return None;
    }
    let policy_revision = match active.binding.request.policy_revision.parse::<u64>() {
        Ok(revision) => revision,
        Err(_) if active.binding.request.file_protection_policy.is_some() => {
            // Structured revisions are protocol tags; the raw violation remains available.
            return None;
        }
        Err(_) => {
            let message = format!(
                "policy revision '{}' is not numeric",
                active.binding.request.policy_revision
            );
            log::error!("{message}");
            *state.runtime_error() = Some(message);
            return None;
        }
    };
    let rule_index = raw.rule_id as usize;
    let operation = operation_name(raw.op);
    let observed_at_ns = now_ns();
    let occurred_at_ns = monotonic_now_ns()
        .map(|monotonic_now_ns| {
            monotonic_to_epoch_ns(raw.timestamp_ns, monotonic_now_ns, observed_at_ns)
        })
        .unwrap_or(observed_at_ns);
    let identity = event_identity(
        active,
        raw.pid,
        Some(raw.ppid),
        process_start_time(active, raw.pid, raw.process_start_boottime),
    );
    Some(SecurityEvent::file_operation_decision(
        identity,
        occurred_at_ns,
        observed_at_ns,
        FileDecision {
            policy_id: active.binding.request.policy_id.clone(),
            policy_revision,
            operation: operation.into(),
            path: redact_home_path(&raw.target),
            resource_class: "protected_path".into(),
            rule_id: active
                .rule_names
                .get(rule_index)
                .cloned()
                .or_else(|| Some(raw.rule_id.to_string())),
            // An unset product mode still records the case; only an explicit
            // Observe skips case creation.
            mode: active
                .binding
                .request
                .policy_mode
                .unwrap_or(PolicyMode::Audit),
            requested_effect: effect(raw.effect),
            blocked: raw.blocked,
            killed: raw.killed,
            errno: raw.blocked.then_some(libc::EPERM),
            risk_score: if raw.blocked { 90 } else { 60 },
            reason: active
                .reasons
                .get(rule_index)
                .cloned()
                .unwrap_or_else(|| format!("file deletion policy matched {operation}")),
        },
    ))
}

fn convert_violation(raw: Violation, active: &ActiveBinding, event_id: Uuid) -> ViolationEvent {
    let monotonic_now_ns = monotonic_now_ns();
    let observed_at_ns = now_ns();
    convert_violation_at(raw, active, observed_at_ns, monotonic_now_ns, event_id)
}

fn convert_violation_at(
    raw: Violation,
    active: &ActiveBinding,
    observed_at_ns: u64,
    monotonic_now_ns: Option<u64>,
    event_id: Uuid,
) -> ViolationEvent {
    let rule_index = raw.rule_id as usize;
    let occurred_at_ns = monotonic_now_ns
        .map(|monotonic_now_ns| {
            monotonic_to_epoch_ns(raw.timestamp_ns, monotonic_now_ns, observed_at_ns)
        })
        .unwrap_or(observed_at_ns);
    ViolationEvent {
        event_id,
        binding_id: active.binding.request.binding_id,
        agent_id: active.binding.request.agent_id.clone(),
        session_id: active.binding.request.session_id.clone(),
        policy_id: active.binding.request.policy_id.clone(),
        policy_revision: active.binding.request.policy_revision.clone(),
        pid: raw.pid,
        ppid: Some(raw.ppid),
        process_start_time: process_start_time(active, raw.pid, raw.process_start_boottime),
        operation: operation_name(raw.op).into(),
        target: raw.target,
        effect: effect(raw.effect),
        blocked: raw.blocked,
        killed: raw.killed,
        rule_id: active
            .rule_names
            .get(rule_index)
            .cloned()
            .or_else(|| Some(raw.rule_id.to_string())),
        reason: active.reasons.get(rule_index).cloned(),
        occurred_at_ns,
        observed_at_ns,
        actplane_revision: ACTPLANE_REVISION.into(),
    }
}

fn operation_name(operation: u32) -> &'static str {
    match operation {
        0 => "exec",
        1 => "open",
        2 => "write",
        3 => "connect",
        4 => "recv",
        5 => "unlink",
        6 => "rename",
        7 => "rmdir",
        8 => "ordinary_write",
        9 => "read",
        10 => "link",
        _ => "unknown",
    }
}

fn effect(value: u32) -> Effect {
    match value {
        1 => Effect::Block,
        2 => Effect::Kill,
        _ => Effect::Notify,
    }
}

fn monotonic_to_epoch_ns(
    event_monotonic_ns: u64,
    monotonic_now_ns: u64,
    realtime_now_ns: u64,
) -> u64 {
    let Some(elapsed_ns) = monotonic_now_ns.checked_sub(event_monotonic_ns) else {
        return realtime_now_ns;
    };
    realtime_now_ns
        .checked_sub(elapsed_ns)
        .unwrap_or(realtime_now_ns)
}

fn monotonic_now_ns() -> Option<u64> {
    let mut timestamp = MaybeUninit::<libc::timespec>::uninit();
    // SAFETY: `clock_gettime` initializes the provided timespec on success.
    if unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, timestamp.as_mut_ptr()) } != 0 {
        return None;
    }
    // SAFETY: The successful call above initialized `timestamp`.
    let timestamp = unsafe { timestamp.assume_init() };
    let seconds = u64::try_from(timestamp.tv_sec).ok()?;
    let nanoseconds = u64::try_from(timestamp.tv_nsec).ok()?;
    if nanoseconds >= 1_000_000_000 {
        return None;
    }
    seconds.checked_mul(1_000_000_000)?.checked_add(nanoseconds)
}

fn now_ns() -> u64 {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    nanos.min(u64::MAX as u128) as u64
}

fn kernel_error(context: &str, error: std::io::Error) -> BackendError {
    BackendError::KernelFailure(format!("{context}: {error}"))
}

fn activation_error_with_cleanup(error: BackendError, cleanup: Vec<String>) -> BackendError {
    if cleanup.is_empty() {
        return error;
    }
    let diagnostic = format!("cleanup failed: {}", cleanup.join("; "));
    match error {
        BackendError::CompileFailure(message) => {
            BackendError::CompileFailure(format!("{message}; {diagnostic}"))
        }
        BackendError::KernelFailure(message) => {
            BackendError::KernelFailure(format!("{message}; {diagnostic}"))
        }
        other => BackendError::KernelFailure(format!("{other}; {diagnostic}")),
    }
}

fn kernel_error_with_cleanup(
    context: &str,
    error: std::io::Error,
    cleanup: Vec<String>,
) -> BackendError {
    let mut message = format!("{context}: {error}");
    if !cleanup.is_empty() {
        message.push_str("; cleanup failed: ");
        message.push_str(&cleanup.join("; "));
    }
    BackendError::KernelFailure(message)
}

#[cfg(test)]
mod tests {
    use std::cell::{Cell, RefCell};

    use agentsight_enforcement_protocol::{
        ApplyPolicy, Binding, BindingState, CredentialExfiltrationPolicy, DestinationScope, Effect,
        FILE_PROTECTION_POLICY_VERSION, FileProtectionPolicy, FileProtectionTarget,
        FileProtectionTargetKind, FileProtectionTopologyMode, FileProtections, PolicyMode,
        SecurityEventKind, ViolationEvent,
    };
    use ebpf_ifc_engine::{Provenance, Violation};
    use uuid::Uuid;

    use super::*;

    const _: fn(&PinnedEngine) -> std::io::Result<usize> = PinnedEngine::drain_pending_events;

    #[test]
    fn source_label_rejects_unrelated_dsl_labels_but_accepts_structured_policies() {
        let unrelated = compile_str("source UNRELATED = exec \"**\"\n").expect("compile label");
        assert!(matches!(
            source_label(Some(&unrelated)),
            Err(BackendError::CompileFailure(message))
                if message == "policy must declare a COMMAND or AGENT source label"
        ));
        assert_eq!(source_label(None).expect("structured domain label"), 1);
        for name in ["COMMAND", "AGENT"] {
            let compiled = compile_str(&format!(
                "source A = exec \"/other\"\nsource {name} = exec \"**\"\n"
            ))
            .expect("compile domain source");
            assert_eq!(
                source_label(Some(&compiled)).expect("declared source"),
                compiled.labels[name]
            );
        }
    }

    fn structured_policy_request(path: &str) -> ApplyPolicy {
        ApplyPolicy {
            binding_id: Uuid::new_v4(),
            agent_id: "structured-policy-test".into(),
            session_id: None,
            root_pid: i32::MAX,
            process_start_time: 1,
            policy_id: "file-protection".into(),
            policy_revision: "1".into(),
            policy_dsl: String::new(),
            policy_mode: Some(PolicyMode::Enforce),
            file_protection_policy: Some(FileProtectionPolicy {
                version: FILE_PROTECTION_POLICY_VERSION,
                topology_mode: FileProtectionTopologyMode::StaticAtApply,
                targets: vec![FileProtectionTarget {
                    path: path.into(),
                    kind: FileProtectionTargetKind::ExactFile,
                    protections: FileProtections {
                        delete: true,
                        ordinary_write: false,
                        read: false,
                    },
                    exclusions: Vec::new(),
                }],
            }),
        }
    }

    #[test]
    fn structured_policies_reject_non_enforcing_modes_before_path_resolution() {
        for mode in [None, Some(PolicyMode::Observe), Some(PolicyMode::Audit)] {
            for (delete, ordinary_write) in [(true, false), (false, true), (true, true)] {
                let mut request = structured_policy_request("relative/invalid");
                request.policy_mode = mode;
                let protections = &mut request
                    .file_protection_policy
                    .as_mut()
                    .expect("policy")
                    .targets[0]
                    .protections;
                protections.delete = delete;
                protections.ordinary_write = ordinary_write;
                assert!(matches!(
                    normalize_actplane_policy_payload(&request),
                    Err(BackendError::CompileFailure(message))
                        if message.contains("requires explicit policy_mode=enforce")
                ));
            }
        }
    }

    #[test]
    fn legacy_dsl_payload_validation_keeps_existing_mode_behavior() {
        let mut request = structured_policy_request("/fixture");
        request.file_protection_policy = None;
        request.policy_dsl = "source AGENT = exec \"**\"\n".into();
        for mode in [
            None,
            Some(PolicyMode::Observe),
            Some(PolicyMode::Audit),
            Some(PolicyMode::Enforce),
        ] {
            request.policy_mode = mode;
            assert!(
                normalize_actplane_policy_payload(&request)
                    .expect("DSL mode unchanged")
                    .is_none()
            );
        }
    }

    #[test]
    fn actplane_structured_delete_payload_reaches_topology_preparation() {
        let state = RuntimeState::new();
        let request = structured_policy_request("/fixture/protected");

        let normalized = normalize_actplane_policy_payload(&request)
            .expect("structured delete payload should pass backend validation")
            .expect("structured policy should be retained for topology preparation");

        assert_eq!(normalized.targets[0].path, "/fixture/protected");
        assert!(normalized.targets[0].delete);
        assert!(state.bindings().is_empty());
    }

    #[test]
    fn actplane_preparation_rejects_invalid_normalization_before_runtime_mutation() {
        let state = RuntimeState::new();
        let request = structured_policy_request("relative/path");

        let error = normalize_actplane_policy_payload(&request)
            .expect_err("invalid structured path must stop ActPlane preparation");

        assert!(matches!(
            error,
            BackendError::CompileFailure(message)
                if message.contains("target 0")
                    && message.contains("relative/path")
                    && message.contains("absolute")
        ));
        assert!(state.bindings().is_empty());
    }

    #[test]
    fn ordinary_write_reaches_topology_preparation_without_runtime_mutation() {
        let state = RuntimeState::new();
        let mut request = structured_policy_request("/fixture/protected");
        let protections = &mut request
            .file_protection_policy
            .as_mut()
            .expect("structured fixture")
            .targets[0]
            .protections;
        protections.delete = false;
        protections.ordinary_write = true;

        let normalized = normalize_actplane_policy_payload(&request)
            .expect("ordinary write should pass backend validation")
            .expect("structured policy should reach topology preparation");

        assert!(!normalized.targets[0].delete);
        assert!(normalized.targets[0].ordinary_write);
        assert!(state.bindings().is_empty());
    }

    fn active_binding() -> ActiveBinding {
        ActiveBinding {
            binding: Binding {
                request: ApplyPolicy {
                    binding_id: Uuid::new_v4(),
                    agent_id: "agent-1".into(),
                    session_id: Some("session-1".into()),
                    root_pid: 42,
                    process_start_time: 98765,
                    policy_id: "policy-1".into(),
                    policy_revision: "revision-1".into(),
                    policy_dsl: "fixture".into(),
                    policy_mode: Some(PolicyMode::Audit),
                    file_protection_policy: None,
                },
                state: BindingState::Enforced,
                message: None,
                domain_id: Some(7),
            },
            credential_policy: Some(credential_policy()),
            kernel_pid: 42,
            procfs_start_time_bias: 0,
            reasons: vec!["credential reached an external sink".into()],
            rule_names: vec!["block-exfiltration".into()],
            label_names: HashMap::from([(1, "CREDENTIAL".into())]),
            inode_policy: InodePolicy::default(),
            file_protection: None,
            pid_tree: None,
        }
    }

    fn raw_violation(timestamp_ns: u64) -> Violation {
        Violation {
            effect: 1,
            blocked: true,
            killed: false,
            comm: "curl".into(),
            pid: 43,
            ppid: 42,
            target: "8.8.8.8".into(),
            rule_id: 0,
            op: 3,
            domain_id: 7,
            session_root: 42,
            label: 1,
            matched_label: 1,
            matched_labels: 1,
            provenance: None,
            timestamp_ns,
            process_start_boottime: 9_876_500_000,
        }
    }

    fn credential_policy() -> CredentialExfiltrationPolicy {
        CredentialExfiltrationPolicy {
            policy_id: "credential-exfiltration".into(),
            revision: 3,
            source_patterns: vec!["/root/.ssh/id_rsa".into(), "/root/.aws/credentials".into()],
            trusted_endpoints: vec!["10.0.0.8".into()],
            taint_label: "CREDENTIAL".into(),
            taint_ttl_secs: 900,
            destination_scope: DestinationScope::PublicIpv4,
            mode: PolicyMode::Enforce,
        }
    }

    #[test]
    fn inode_unlink_and_rename_preserve_lowered_rule_reason_and_target() {
        let compiled = compile_str(
            "source AGENT = exec \"**\"\nsource OTHER = exec \"**\"\n\
             rule prior:\n notify connect endpoint \"*\" if AGENT or OTHER\n because \"prior\"\n\
             rule protect:\n block unlink file \"/protected\" if AGENT\n because \"keep file\"\n",
        )
        .unwrap();
        let mut active = active_binding();
        active.reasons = compiled.reasons;
        active.rule_names = compiled.meta.into_iter().map(|meta| meta.name).collect();
        for (op, name) in [(5, "unlink"), (6, "rename"), (7, "rmdir")] {
            let mut raw = raw_violation(100);
            raw.op = op;
            raw.rule_id = 2;
            raw.target = "/protected".into();
            let event = convert_violation_at(raw, &active, 200, Some(100), Uuid::new_v4());
            assert_eq!(event.operation, name);
            assert_eq!(event.target, "/protected");
            assert_eq!(event.rule_id.as_deref(), Some("protect"));
            assert_eq!(event.reason.as_deref(), Some("keep file"));
            assert_eq!(event.effect, Effect::Block);
            assert!(event.blocked);
            assert!(!event.killed);
        }
        for (op, name) in [
            (0, "exec"),
            (1, "open"),
            (2, "write"),
            (3, "connect"),
            (4, "recv"),
            (8, "ordinary_write"),
            (9, "read"),
            (10, "link"),
            (11, "unknown"),
        ] {
            assert_eq!(operation_name(op), name);
        }
    }

    #[test]
    fn credential_policy_compiles_deterministically_with_trusted_exception() {
        let mut policy = credential_policy();
        policy.mode = PolicyMode::Audit;
        let dsl =
            compile_credential_exfiltration_policy(&policy).expect("fixture policy should compile");

        assert!(dsl.starts_with("source AGENT = exec \"**\"\n"));
        assert!(dsl.contains("source CREDENTIAL = file \"/root/.aws/credentials\""));
        assert!(dsl.contains("source CREDENTIAL = file \"/root/.ssh/id_rsa\""));
        assert!(dsl.contains("notify connect endpoint \"*\" if CREDENTIAL"));
        assert!(dsl.contains("unless target \"10.0.0.8\""));
        assert!(compile_str(&dsl).is_ok());
    }

    #[test]
    fn enforce_policy_is_rejected_until_public_scope_is_representable() {
        // Enforce (block) compilation is deliberately fail-closed: the pinned
        // kernel rule blocks every endpoint, private ones included, before
        // userspace can classify the destination. Pin the rejection so
        // re-enabling it has to update this test consciously.
        let error = compile_credential_exfiltration_policy(&credential_policy())
            .expect_err("enforce mode must fail closed");

        assert!(
            error
                .to_string()
                .contains("enforce mode is not yet supported"),
            "unexpected rejection: {error}"
        );
    }

    #[test]
    fn enforce_policy_without_a_trusted_endpoint_is_rejected_too() {
        // Trusted endpoints do not change the verdict: the mode is rejected
        // whether or not an exception was configured.
        let mut policy = credential_policy();
        policy.trusted_endpoints.clear();

        assert!(
            compile_credential_exfiltration_policy(&policy).is_err(),
            "enforce mode must fail closed without a trusted endpoint as well"
        );
    }

    #[test]
    fn non_enforcing_policies_compile_without_a_trusted_endpoint() {
        for mode in [PolicyMode::Observe, PolicyMode::Audit] {
            let mut policy = credential_policy();
            policy.mode = mode;
            policy.trusted_endpoints.clear();

            let dsl = compile_credential_exfiltration_policy(&policy)
                .expect("non-enforcing policies do not require a trusted endpoint");

            assert!(dsl.contains("notify connect endpoint \"*\" if CREDENTIAL"));
            assert!(!dsl.contains("unless target"));
            assert!(compile_str(&dsl).is_ok());
        }
    }

    #[test]
    fn more_than_one_trusted_endpoint_is_rejected() {
        // The single-exception limit is checked before the mode, so it is
        // reachable — assert it in audit mode, where compilation proceeds.
        let mut policy = credential_policy();
        policy.mode = PolicyMode::Audit;
        policy.trusted_endpoints = vec!["10.0.0.8".into(), "10.0.0.9".into()];

        let error = compile_credential_exfiltration_policy(&policy)
            .expect_err("the pinned ABI takes one trusted endpoint per rule");

        assert!(error.to_string().contains("one trusted endpoint"));
    }

    #[test]
    fn credential_policy_rejects_dsl_injection() {
        let mut policy = credential_policy();
        policy.mode = PolicyMode::Audit;
        policy.source_patterns = vec!["/safe\"\nrule injected:".into()];

        assert!(compile_credential_exfiltration_policy(&policy).is_err());
    }

    #[test]
    fn checked_in_policy_fixture_compiles_in_audit_mode() {
        let policy: CredentialExfiltrationPolicy = serde_json::from_str(include_str!(
            "../../../integration-tests/fixtures/credential-exfiltration-policy.json"
        ))
        .expect("checked-in policy fixture should decode");

        let dsl = compile_credential_exfiltration_policy(&policy)
            .expect("checked-in policy fixture should compile");
        assert!(dsl.contains("notify connect endpoint"));
    }

    #[test]
    fn multiple_trusted_endpoints_fail_closed() {
        let mut policy = credential_policy();
        policy.mode = PolicyMode::Audit;
        policy.trusted_endpoints = vec!["10.0.0.8".into(), "10.0.0.9".into()];

        let error = compile_credential_exfiltration_policy(&policy)
            .expect_err("unsupported exception union must fail");
        assert!(error.to_string().contains("one trusted endpoint"));
    }

    #[test]
    fn raw_block_violation_becomes_ordered_security_evidence() {
        let mut raw = raw_violation(270_000_000_000);
        raw.provenance = Some(Provenance {
            label: 1,
            timestamp_ns: 269_000_000_000,
            process_start_boottime: 9_876_500_000,
            pid: 43,
            op: 1,
            target: "/root/.ssh/id_rsa".into(),
        });

        let mut active = active_binding();
        active.binding.request.policy_revision = "3".into();
        let policy = active
            .credential_policy
            .clone()
            .expect("fixture credential policy should exist");
        let events = convert_security_events_at(
            raw,
            &active,
            &policy,
            "CREDENTIAL",
            1_784_000_000_000_000_000,
            Some(271_000_000_000),
            Uuid::new_v4(),
        )
        .expect("fixture violation should convert");

        let SecurityEventKind::FileAction(source) = &events[0].kind else {
            panic!("first evidence must be a file action");
        };
        assert_eq!(source.path, "~/.ssh/id_rsa");
        let SecurityEventKind::TaintTransition(taint) = &events[1].kind else {
            panic!("second evidence must be a taint transition");
        };
        assert_eq!(taint.label, "CREDENTIAL");
        assert!(matches!(
            events[2].kind,
            SecurityEventKind::NetworkAction(_)
        ));
        let SecurityEventKind::PolicyDecision(decision) = &events[3].kind else {
            panic!("last evidence must be a policy decision");
        };
        assert!(decision.blocked);
        assert_eq!(decision.errno, Some(libc::EPERM));
        assert_eq!(decision.source_event_id, events[0].event_id);
        assert_eq!(decision.sink_event_id, events[2].event_id);
    }

    #[test]
    fn raw_notify_violation_preserves_audit_allow_outcome() {
        let mut raw = raw_violation(270_000_000_000);
        raw.effect = 0;
        raw.blocked = false;
        raw.provenance = Some(Provenance {
            label: 1,
            timestamp_ns: 269_000_000_000,
            process_start_boottime: 9_876_500_000,
            pid: 43,
            op: 1,
            target: "/root/.aws/credentials".into(),
        });
        let mut active = active_binding();
        active.binding.request.policy_revision = "3".into();
        let policy = active
            .credential_policy
            .as_mut()
            .expect("fixture credential policy should exist");
        policy.mode = PolicyMode::Audit;
        let policy = policy.clone();

        let events = convert_security_events_at(
            raw,
            &active,
            &policy,
            "CREDENTIAL",
            1_784_000_000_000_000_000,
            Some(271_000_000_000),
            Uuid::new_v4(),
        )
        .expect("audit violation should convert");

        let SecurityEventKind::FileAction(source) = &events[0].kind else {
            panic!("first evidence must be the credential read");
        };
        assert_eq!(source.operation, "open");
        assert_eq!(source.path, "~/.aws/credentials");
        let SecurityEventKind::TaintTransition(taint) = &events[1].kind else {
            panic!("second evidence must be the credential taint");
        };
        assert_eq!(taint.label, "CREDENTIAL");
        let SecurityEventKind::NetworkAction(network) = &events[2].kind else {
            panic!("third evidence must be a network action");
        };
        assert!(network.succeeded);
        assert_eq!(network.errno, None);
        let SecurityEventKind::PolicyDecision(decision) = &events[3].kind else {
            panic!("last evidence must be a policy decision");
        };
        assert_eq!(decision.mode, PolicyMode::Audit);
        assert!(!decision.blocked);
        assert_eq!(decision.errno, None);
    }

    #[test]
    fn raw_notify_violation_preserves_product_observe_mode() {
        let mut raw = raw_violation(270_000_000_000);
        raw.effect = 0;
        raw.blocked = false;
        raw.provenance = Some(Provenance {
            label: 1,
            timestamp_ns: 269_000_000_000,
            process_start_boottime: 9_876_500_000,
            pid: 43,
            op: 1,
            target: "/root/.aws/credentials".into(),
        });
        let mut active = active_binding();
        active.binding.request.policy_revision = "3".into();
        let policy = active
            .credential_policy
            .as_mut()
            .expect("fixture credential policy should exist");
        policy.mode = PolicyMode::Observe;
        let policy = policy.clone();

        let events = convert_security_events_at(
            raw,
            &active,
            &policy,
            "CREDENTIAL",
            1_784_000_000_000_000_000,
            Some(271_000_000_000),
            Uuid::new_v4(),
        )
        .expect("observe violation should convert");

        let SecurityEventKind::PolicyDecision(decision) = &events[3].kind else {
            panic!("last evidence must be a policy decision");
        };
        assert_eq!(decision.mode, PolicyMode::Observe);
        assert!(!decision.blocked);
    }

    #[test]
    fn expired_taint_produces_no_security_evidence() {
        let mut raw = raw_violation(270_000_000_000);
        raw.effect = 0;
        raw.blocked = false;
        raw.provenance = Some(Provenance {
            label: 1,
            timestamp_ns: 200_000_000_000,
            process_start_boottime: 9_876_500_000,
            pid: 43,
            op: 1,
            target: "/root/.aws/credentials".into(),
        });
        let mut active = active_binding();
        active.binding.request.policy_revision = "3".into();
        let policy = active
            .credential_policy
            .as_mut()
            .expect("fixture credential policy should exist");
        policy.mode = PolicyMode::Audit;
        policy.taint_ttl_secs = 60;
        let policy = policy.clone();

        let events = convert_security_events_at(
            raw,
            &active,
            &policy,
            "CREDENTIAL",
            1_784_000_000_000_000_000,
            Some(271_000_000_000),
            Uuid::new_v4(),
        )
        .expect("expired taint should normalize safely");

        assert!(events.is_empty());
    }

    #[test]
    fn non_global_and_ipv6_sinks_produce_no_security_evidence() {
        for destination in [
            "0.0.0.0",
            "0.1.2.3",
            "10.0.0.8",
            "100.64.0.1",
            "127.0.0.1",
            "169.254.1.1",
            "192.0.0.9",
            "192.0.2.1",
            "192.88.99.1",
            "198.18.0.1",
            "198.51.100.10",
            "203.0.113.1",
            "224.0.0.1",
            "240.0.0.1",
            "255.255.255.255",
            "2606:4700:4700::1111",
        ] {
            let mut raw = raw_violation(270_000_000_000);
            raw.effect = 0;
            raw.blocked = false;
            raw.target = destination.into();
            raw.provenance = Some(Provenance {
                label: 1,
                timestamp_ns: 269_000_000_000,
                process_start_boottime: 9_876_500_000,
                pid: 43,
                op: 1,
                target: "/root/.aws/credentials".into(),
            });
            let mut active = active_binding();
            active.binding.request.policy_revision = "3".into();
            let policy = active
                .credential_policy
                .as_mut()
                .expect("fixture credential policy should exist");
            policy.mode = PolicyMode::Audit;
            let policy = policy.clone();

            let events = convert_security_events_at(
                raw,
                &active,
                &policy,
                "CREDENTIAL",
                1_784_000_000_000_000_000,
                Some(271_000_000_000),
                Uuid::new_v4(),
            )
            .expect("out-of-scope destination should normalize safely");

            assert!(
                events.is_empty(),
                "{destination} must not be a product sink"
            );
        }
    }

    #[test]
    fn one_raw_violation_keeps_one_identity_across_both_streams() {
        // The production getters read the live monotonic clock, so the taint
        // must be fresh relative to it for the evidence chain to be emitted.
        let now = monotonic_now_ns().expect("monotonic clock should be readable");
        let mut raw = raw_violation(now);
        raw.provenance = Some(Provenance {
            label: 1,
            timestamp_ns: now - 1_000_000_000,
            process_start_boottime: 9_876_500_000,
            pid: 43,
            op: 1,
            target: "/root/.ssh/id_rsa".into(),
        });
        let mut active = active_binding();
        active.binding.request.policy_revision = "3".into();
        let state = RuntimeState::new();
        let violations = state
            .events
            .subscribe(Uuid::new_v4(), SubscriberClass::BestEffort);
        let evidence = state.security_events.subscribe();

        publish_raw_violation(raw, &active, &state);

        let violation = violations
            .try_recv()
            .expect("the raw violation must be published");
        let sink = evidence
            .try_iter()
            .find(|event| matches!(event.kind, SecurityEventKind::NetworkAction(_)))
            .expect("the evidence chain must contain the sink event");
        assert_eq!(
            violation.event_id, sink.event_id,
            "the raw violation and its normalized sink evidence describe one kernel event; \
             /api/enforcement/violations resolves case_id through the evidence id"
        );
    }

    #[test]
    fn a_file_deletion_violation_publishes_its_decision_under_one_identity() {
        // Every operation the file-deletion policy reports must reach the audit
        // stream, not just unlink: a rename or rmdir denial is the same product
        // promise and used to stop at the violation hub.
        for (op, operation) in [(5u32, "unlink"), (6, "rename"), (7, "rmdir")] {
            let now = monotonic_now_ns().expect("monotonic clock should be readable");
            let mut raw = raw_violation(now);
            raw.op = op;
            raw.target = "/root/.ssh/id_rsa".into();
            raw.blocked = true;
            let mut active = active_binding();
            active.binding.request.policy_revision = "3".into();
            let state = RuntimeState::new();
            let violations = state
                .events
                .subscribe(Uuid::new_v4(), SubscriberClass::BestEffort);
            let evidence = state.security_events.subscribe();

            publish_raw_violation(raw, &active, &state);

            let violation = violations
                .try_recv()
                .expect("the raw violation must be published");
            let pair: Vec<_> = evidence.try_iter().collect();
            assert_eq!(
                pair.len(),
                2,
                "{operation}: a file-deletion match publishes the file event and its decision"
            );
            // Correlation fails closed while referenced evidence is missing, so
            // the file event has to precede the decision that names it.
            let SecurityEventKind::FileAction(action) = &pair[0].kind else {
                panic!("{operation}: the first published event must be the file action");
            };
            assert_eq!(action.operation, operation);
            assert!(
                !action.succeeded,
                "{operation}: the denial must be recorded"
            );
            let SecurityEventKind::PolicyDecision(decision) = &pair[1].kind else {
                panic!("{operation}: the second published event must be the decision");
            };
            assert_eq!(
                pair[0].event_id, violation.event_id,
                "{operation}: the violation row resolves its case through the file \
                 evidence id, so a separate id here leaves the UI with nothing to link to"
            );
            // A denied file operation has no separate taint origin, so the
            // decision names that one file event as both source and sink.
            assert_eq!(
                decision.source_event_id, pair[0].event_id,
                "{operation}: the decision must reference the file event as its source"
            );
            assert_eq!(
                decision.sink_event_id, pair[0].event_id,
                "{operation}: the decision must reference the file event as its sink"
            );
        }
    }

    #[test]
    fn a_file_deletion_violation_without_a_numeric_revision_publishes_no_case() {
        // `active_binding` keeps the non-numeric revision from the request. A
        // case carrying an invented revision would be evidence that cannot be
        // audited, so the decision is dropped and the error is made visible.
        let now = monotonic_now_ns().expect("monotonic clock should be readable");
        let mut raw = raw_violation(now);
        raw.op = 6;
        let state = RuntimeState::new();
        let violations = state
            .events
            .subscribe(Uuid::new_v4(), SubscriberClass::BestEffort);
        let evidence = state.security_events.subscribe();

        publish_raw_violation(raw, &active_binding(), &state);

        assert!(
            violations.try_recv().is_ok(),
            "the raw violation is still published"
        );
        assert!(
            evidence.try_iter().next().is_none(),
            "no case evidence is published without a numeric revision"
        );
        assert!(
            state.runtime_error().is_some(),
            "the dropped case must leave a visible error"
        );
    }

    #[test]
    fn structured_file_protection_without_numeric_revision_preserves_runtime_health() {
        let now = monotonic_now_ns().expect("monotonic clock should be readable");
        let mut raw = raw_violation(now);
        raw.op = 6;
        raw.blocked = true;
        let mut active = active_binding();
        active.binding.request = structured_policy_request("/tmp/protected-tree");
        active.binding.request.policy_revision = "agentsight-tree-deny-read-v1".into();
        let state = RuntimeState::new();
        let violations = state
            .events
            .subscribe(Uuid::new_v4(), SubscriberClass::BestEffort);
        let evidence = state.security_events.subscribe();

        publish_raw_violation(raw, &active, &state);

        let violation = violations
            .try_recv()
            .expect("the raw violation must remain available");
        assert_eq!(violation.policy_revision, "agentsight-tree-deny-read-v1");
        assert!(
            evidence.try_iter().next().is_none(),
            "a structured revision tag cannot produce a numeric audit case"
        );
        assert!(
            state.runtime_error().is_none(),
            "an auxiliary case conversion must not disable the enforcement control plane"
        );
    }

    #[test]
    fn trusted_endpoints_are_compared_as_addresses_with_optional_ports() {
        assert!(trusted_endpoint_covers("8.8.8.8", "8.8.8.8"));
        assert!(trusted_endpoint_covers("8.8.8.8", "8.8.8.8:443"));
        assert!(trusted_endpoint_covers("8.8.8.8:443", "8.8.8.8"));
        assert!(trusted_endpoint_covers("8.8.8.8:443", "8.8.8.8:443"));
        assert!(!trusted_endpoint_covers("8.8.8.8:443", "8.8.8.8:8443"));
        assert!(!trusted_endpoint_covers("8.8.8.9", "8.8.8.8"));
        assert!(!trusted_endpoint_covers("git.example.com:443", "8.8.8.8"));
        assert!(!trusted_endpoint_covers("8.8.8.8", "git.example.com:443"));
    }

    #[test]
    fn a_trusted_endpoint_written_as_host_port_exempts_its_destination() {
        let mut raw = raw_violation(270_000_000_000);
        raw.effect = 0;
        raw.blocked = false;
        raw.target = "8.8.8.8".into();
        raw.provenance = Some(Provenance {
            label: 1,
            timestamp_ns: 269_000_000_000,
            process_start_boottime: 9_876_500_000,
            pid: 43,
            op: 1,
            target: "/root/.aws/credentials".into(),
        });
        let mut active = active_binding();
        active.binding.request.policy_revision = "3".into();
        let policy = active
            .credential_policy
            .as_mut()
            .expect("fixture credential policy should exist");
        policy.mode = PolicyMode::Audit;
        policy.trusted_endpoints = vec!["8.8.8.8:443".into()];
        let policy = policy.clone();

        let events = convert_security_events_at(
            raw,
            &active,
            &policy,
            "CREDENTIAL",
            1_784_000_000_000_000_000,
            Some(271_000_000_000),
            Uuid::new_v4(),
        )
        .expect("trusted destination should normalize safely");

        assert!(
            events.is_empty(),
            "the destination an operator named as trusted must not become credential-exfiltration evidence"
        );
    }

    #[test]
    fn an_unlisted_public_destination_still_produces_evidence() {
        let mut raw = raw_violation(270_000_000_000);
        raw.effect = 0;
        raw.blocked = false;
        raw.target = "8.8.8.8".into();
        raw.provenance = Some(Provenance {
            label: 1,
            timestamp_ns: 269_000_000_000,
            process_start_boottime: 9_876_500_000,
            pid: 43,
            op: 1,
            target: "/root/.aws/credentials".into(),
        });
        let mut active = active_binding();
        active.binding.request.policy_revision = "3".into();
        let policy = active
            .credential_policy
            .as_mut()
            .expect("fixture credential policy should exist");
        policy.mode = PolicyMode::Audit;
        policy.trusted_endpoints = vec!["8.8.8.9:443".into()];
        let policy = policy.clone();

        let events = convert_security_events_at(
            raw,
            &active,
            &policy,
            "CREDENTIAL",
            1_784_000_000_000_000_000,
            Some(271_000_000_000),
            Uuid::new_v4(),
        )
        .expect("audit violation should convert");

        assert_eq!(
            events.len(),
            4,
            "a public destination outside the trusted list must stay evidence"
        );
    }

    #[test]
    fn domain_id_is_stable_and_nonzero() {
        let id = Uuid::parse_str("00000000-0000-4000-8000-000000000123")
            .expect("fixture UUID should parse");
        assert_eq!(domain_id(id), domain_id(id));
        assert_ne!(domain_id(id), 0);
    }

    #[test]
    fn unsupported_runtime_handoff_retains_source_before_any_kernel_step() {
        let source = active_binding().binding;
        let before = source.clone();
        let outcome = unsupported_runtime_handoff(&source);

        assert_eq!(
            outcome,
            ReplaceOutcome::SourceRetained {
                binding: source.clone(),
                code: ReplaceFailureCode::UnsupportedHandoff,
            }
        );
        assert_eq!(source, before, "fail-closed handoff must not touch runtime");
    }

    #[test]
    fn unsupported_handoff_leaves_pid_reuse_and_concurrent_forks_under_source() {
        let source = active_binding().binding;
        let members = [(42, 101), (42, 999), (43, 102), (44, 103)];
        let before = members;
        let outcome = unsupported_runtime_handoff(&source);

        assert!(matches!(outcome, ReplaceOutcome::SourceRetained { .. }));
        assert_eq!(members, before);
    }

    #[test]
    fn prepare_runtime_clears_stale_state_before_draining_events() {
        let operations = RefCell::new(Vec::new());

        let drained = prepare_runtime(
            || {
                operations.borrow_mut().push("clear");
                Ok(())
            },
            || {
                operations.borrow_mut().push("drain");
                Ok(3)
            },
        )
        .expect("runtime preparation should succeed");

        assert_eq!(drained, 3);
        assert_eq!(operations.into_inner(), ["clear", "drain"]);
    }

    #[test]
    fn activation_failure_preserves_cleanup_diagnostics_and_error_kind() {
        for compile_failure in [true, false] {
            let make_error = || {
                if compile_failure {
                    BackendError::CompileFailure("activation failed".into())
                } else {
                    BackendError::KernelFailure("activation failed".into())
                }
            };
            for cleanup in [vec![], vec!["unbind failed".into(), "clear failed".into()]] {
                let failed_cleanup = !cleanup.is_empty();
                let error = activation_error_with_cleanup(make_error(), cleanup);
                assert_eq!(
                    std::mem::discriminant(&error),
                    std::mem::discriminant(&make_error())
                );
                assert!(error.to_string().contains("activation failed"));
                assert_eq!(error.to_string().contains("cleanup failed"), failed_cleanup);
                if failed_cleanup {
                    assert!(error.to_string().contains("unbind failed; clear failed"));
                }
            }
        }
    }

    #[test]
    fn prepare_runtime_skips_drain_when_cleanup_fails() {
        let drain_called = Cell::new(false);

        let result = prepare_runtime(
            || Err(BackendError::KernelFailure("clear failed".into())),
            || {
                drain_called.set(true);
                Ok(0)
            },
        );

        assert!(matches!(
            result,
            Err(BackendError::KernelFailure(message)) if message == "clear failed"
        ));
        assert!(!drain_called.get());
    }

    #[test]
    fn domain_id_never_uses_the_reserved_global_domain() {
        let id = Uuid::parse_str("ffffffff-0000-0000-0000-000000000000")
            .expect("fixture UUID should parse");
        assert_ne!(domain_id(id), GLOBAL_ACTIVE_DOMAIN_ID);
    }

    #[test]
    fn root_event_start_time_uses_kernel_identity() {
        let mut active = active_binding();
        active.kernel_pid = 4100;
        assert_eq!(process_start_time(&active, 4100, 0), 98765);
    }

    #[test]
    fn proc_start_time_handles_parenthesized_comm() {
        let stat = "42 (a tricky) name) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 98765";
        assert_eq!(parse_process_start_time(stat), Ok(98765));
    }

    #[test]
    fn read_proc_text_lossy_keeps_ascii_fields_across_invalid_bytes() {
        // /proc/<pid>/stat embeds the comm between parentheses, and the kernel
        // allows non-NUL non-UTF-8 bytes in a comm. `read_to_string` rejected
        // the whole file, failing binding preparation (KernelFailure) for a
        // valid target; the lossy read keeps the ASCII start-time field.
        let dir = std::env::temp_dir().join(format!("enforcer_stat_{}", std::process::id()));
        fs::create_dir_all(&dir).expect("create temp dir");
        let path = dir.join("stat");
        let mut stat = b"42 (qoder".to_vec();
        stat.push(0xff);
        stat.extend_from_slice(
            b") S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 45678 1000 100 0 0 0 0 0 0 0 0 0 0 0 0 17 0 0 0 0 0 0\n",
        );
        fs::write(&path, &stat).expect("write non-UTF-8 stat");

        let text = read_proc_text_lossy(path.to_str().unwrap()).expect("lossy read must succeed");
        assert!(text.starts_with("42 (qoder\u{fffd}) S "));
        assert_eq!(parse_process_start_time(&text), Ok(45678));

        assert!(read_proc_text_lossy("/proc/2000000000/stat").is_err());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn monotonic_event_time_is_converted_to_unix_epoch() {
        let occurred_at_ns =
            monotonic_to_epoch_ns(270_000_000_000, 271_000_000_000, 1_784_000_000_000_000_000);

        assert_eq!(occurred_at_ns, 1_783_999_999_000_000_000);
    }

    #[test]
    fn invalid_clock_relationships_fall_back_to_observation_time() {
        assert_eq!(monotonic_to_epoch_ns(30, 20, 5), 5);
        assert_eq!(monotonic_to_epoch_ns(10, 20, 5), 5);
    }

    #[test]
    fn violation_adapter_maps_fields_and_converts_fixed_observation() {
        let active = active_binding();
        let raw = raw_violation(270_000_000_000);

        let event: ViolationEvent = convert_violation_at(
            raw,
            &active,
            1_784_000_000_000_000_000,
            Some(271_000_000_000),
            Uuid::new_v4(),
        );
        assert_eq!(event.binding_id, active.binding.request.binding_id);
        assert_eq!(event.agent_id, "agent-1");
        assert_eq!(event.session_id.as_deref(), Some("session-1"));
        assert_eq!(event.policy_id, "policy-1");
        assert_eq!(event.policy_revision, "revision-1");
        assert_eq!(event.pid, 43);
        assert_eq!(event.ppid, Some(42));
        assert_eq!(event.effect, Effect::Block);
        assert!(event.blocked);
        assert!(!event.killed);
        assert_eq!(event.operation, "connect");
        assert_eq!(event.target, "8.8.8.8");
        assert_eq!(event.rule_id.as_deref(), Some("block-exfiltration"));
        assert_eq!(
            event.reason.as_deref(),
            Some("credential reached an external sink")
        );
        assert_eq!(event.occurred_at_ns, 1_783_999_999_000_000_000);
        assert_eq!(event.observed_at_ns, 1_784_000_000_000_000_000);
        assert_eq!(event.actplane_revision, ACTPLANE_REVISION);
    }

    #[test]
    fn violation_adapter_falls_back_when_monotonic_read_fails() {
        let active = active_binding();
        let observed_at_ns = 1_784_000_000_000_000_000;

        let event = convert_violation_at(
            raw_violation(270_000_000_000),
            &active,
            observed_at_ns,
            None,
            Uuid::new_v4(),
        );

        assert_eq!(event.occurred_at_ns, observed_at_ns);
        assert_eq!(event.observed_at_ns, observed_at_ns);
    }

    #[test]
    fn violation_adapter_falls_back_for_future_monotonic_event() {
        let observed_at_ns = 1_784_000_000_000_000_000;
        let event = convert_violation_at(
            raw_violation(272_000_000_000),
            &active_binding(),
            observed_at_ns,
            Some(271_000_000_000),
            Uuid::new_v4(),
        );

        assert_eq!(event.occurred_at_ns, observed_at_ns);
    }

    #[test]
    fn violation_adapter_falls_back_when_epoch_subtraction_underflows() {
        let observed_at_ns = 5;
        let event = convert_violation_at(
            raw_violation(10),
            &active_binding(),
            observed_at_ns,
            Some(20),
            Uuid::new_v4(),
        );

        assert_eq!(event.occurred_at_ns, observed_at_ns);
    }
}
