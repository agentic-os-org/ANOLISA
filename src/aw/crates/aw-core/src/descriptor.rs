//! Offline SDK deployment compilation using existing Hook capability admission.

use crate::admission::{AdapterCapabilities, AdmissionEngine, AdmissionError, PolicyCandidate};
use aw_contracts::deployment::VERSION;
pub use aw_contracts::deployment::{Availability, DeploymentDescriptor};
use serde_json::json;
use std::path::Path;

/// Deployment compilation failures without configuration values in diagnostics.
#[derive(Debug, thiserror::Error)]
pub enum DescriptorError {
    /// Configuration or supplied profile failed static Hook admission.
    #[error(transparent)]
    Admission(#[from] AdmissionError),
    /// The compiled document violates the deployment contract.
    #[error(transparent)]
    Contract(#[from] aw_contracts::Error),
    /// Deployment requires resolvable locations accepted by the local service.
    #[error("deployment descriptor requires valid explicit service locations")]
    Endpoint,
    /// Native fallback conflicts with an applicable enabled required event.
    #[error("native fallback conflicts with an enabled required event")]
    Availability,
    /// A supplied hint differs from compilation of the exact deployment inputs.
    #[error("deployment descriptor does not match the configuration, target or profile")]
    Mismatch,
}

/// Optional startup hints requested by the caller's Adapter deployment profile.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct CompileOptions {
    /// Emit `observe_session_start: true` when `session.start` is applicable.
    pub session_start_hint: bool,
}

/// Compiles deployment hints without probing Providers, installing or activating Hooks.
///
/// The caller supplies an existing trusted Adapter profile and its availability
/// choice. Static admission checks all applicable enabled events and steps.
/// Required-event availability checks use the same target projection as admission,
/// retaining empty events and uncertain native aliases.
///
/// # Errors
/// Rejects invalid configuration, unsupported profile requirements, unresolved
/// endpoints and availability conflicts. A successful compile does not establish
/// Provider admission, installed wiring, Service Ready or native adoption.
pub fn compile(
    bytes: &[u8],
    target: &str,
    capabilities: AdapterCapabilities,
    availability: Availability,
) -> Result<DeploymentDescriptor, DescriptorError> {
    compile_with_options(
        bytes,
        target,
        capabilities,
        availability,
        CompileOptions::default(),
    )
}

/// Select offline deployment availability from the target's projected requirements.
pub fn availability(
    requirements: &[aw_config::requirements::HookRequirement<'_>],
    requires_service: bool,
) -> Availability {
    let optional_only =
        !requirements.is_empty() && requirements.iter().all(|event| event.best_effort_only());
    if requirements.iter().any(|event| event.required) || (requires_service && !optional_only) {
        Availability::Required
    } else {
        Availability::NativeFallback
    }
}

/// Compiles deployment hints with explicit profile-declared [`CompileOptions`].
///
/// # Errors
/// Rejects invalid configuration, unsupported profile requirements, unresolved
/// endpoints and availability conflicts.
pub fn compile_with_options(
    bytes: &[u8],
    target: &str,
    capabilities: AdapterCapabilities,
    availability: Availability,
    options: CompileOptions,
) -> Result<DeploymentDescriptor, DescriptorError> {
    let candidate = AdmissionEngine::new()?.preflight(bytes, target, capabilities)?;
    from_candidate(&candidate, availability, options, None)
}

/// Compiles configured SDK profiles for the endpoint already resolved by the launcher.
///
/// # Errors
/// Returns compilation errors for invalid configuration, capability or endpoint.
pub fn compile_for_endpoint(
    bytes: &[u8],
    target: &str,
    capabilities: AdapterCapabilities,
    availability: Availability,
    endpoint: &Path,
) -> Result<DeploymentDescriptor, DescriptorError> {
    let candidate = AdmissionEngine::new()?.preflight(bytes, target, capabilities)?;
    from_candidate(
        &candidate,
        availability,
        CompileOptions::default(),
        Some(endpoint),
    )
}

/// Derive deployment hints from the same admission that supplies the SDK payload.
///
/// # Errors
/// Rejects unavailable endpoints, conflicting availability or invalid hints.
pub fn from_candidate(
    candidate: &PolicyCandidate,
    availability: Availability,
    options: CompileOptions,
    resolved_endpoint: Option<&Path>,
) -> Result<DeploymentDescriptor, DescriptorError> {
    let target = candidate.target();
    let config = candidate.configuration();
    let spec = &config.as_value()["spec"];
    let requirements =
        aw_config::requirements::project(config, target).map_err(AdmissionError::Configuration)?;
    // Startup hints union positive selectors per mode. Reject lossy projections
    // even if an entrypoint later gains support for live exclusions.
    if aw_config::requirements::has_tool_exclusions(&requirements) {
        return Err(AdmissionError::Rejected("startup hints cannot encode exclude_tools").into());
    }
    if availability == Availability::NativeFallback
        && requirements.iter().any(|event| event.required)
    {
        return Err(DescriptorError::Availability);
    }
    let daemon = &spec["daemon"];
    let state = daemon["state_dir"]
        .as_str()
        .ok_or(DescriptorError::Endpoint)?;
    let endpoint = daemon["endpoint"]
        .as_str()
        .ok_or(DescriptorError::Endpoint)?;
    let endpoint = aw_config::service_paths::resolve_semantic(
        Path::new(state),
        Path::new(endpoint),
        resolved_endpoint,
    )
    .map_err(|_| DescriptorError::Endpoint)?;
    let profile = candidate.capabilities();
    let mut value = json!({
        "version": VERSION,
        "configuration_sha256": candidate.revision(),
        "target": candidate.target(),
        "profile": {
            "adapter": profile.adapter,
            "version": profile.version,
            "entrypoint": profile.entrypoint,
        },
        "endpoint": endpoint,
        "wait_for_input_submit": requirements.iter().any(|event| event.event == "input.submit"),
        "availability": availability,
    });
    if let Some(policy) =
        aw_config::requirements::startup_tool_policy(config.as_value(), &requirements)
    {
        value["tool_policy"] = policy;
    }
    if aw_config::direct_model_transport(&spec["agents"][target]) {
        value["model_transport"] = serde_json::json!("direct");
    }
    if let Some(binding) = candidate.profiles().binding() {
        value["instrumentation_profiles"] = json!(binding);
    }
    let hosts = aw_config::plaintext_http_hosts(&spec["agents"][target]);
    if !hosts.is_empty() {
        value["allow_plaintext_http_hosts"] = serde_json::json!(hosts);
    }
    if options.session_start_hint
        && requirements
            .iter()
            .any(|event| event.event == "session.start")
    {
        value["observe_session_start"] = json!(true);
    }
    let encoded = aw_contracts::canonical::bytes(&value)?;
    Ok(DeploymentDescriptor::parse(&encoded)?)
}

/// Recompiles and compares every deployment hint against authoritative inputs.
///
/// Use at deployment verification time. SDK startup can check the exact-byte
/// digest and trusted target/profile identity without parsing YAML or invoking
/// a compiler; the server must still perform runtime admission.
///
/// # Errors
/// Returns compilation errors for invalid inputs or [`DescriptorError::Mismatch`]
/// when a well-shaped descriptor contains stale or changed hints.
pub fn verify(
    descriptor: &DeploymentDescriptor,
    bytes: &[u8],
    target: &str,
    capabilities: AdapterCapabilities,
    availability: Availability,
) -> Result<(), DescriptorError> {
    verify_with_options(
        descriptor,
        bytes,
        target,
        capabilities,
        availability,
        CompileOptions::default(),
    )
}

/// Recompiles with explicit [`CompileOptions`] and compares every deployment hint.
///
/// # Errors
/// Returns compilation errors for invalid inputs or [`DescriptorError::Mismatch`]
/// when a well-shaped descriptor contains stale or changed hints.
pub fn verify_with_options(
    descriptor: &DeploymentDescriptor,
    bytes: &[u8],
    target: &str,
    capabilities: AdapterCapabilities,
    availability: Availability,
    options: CompileOptions,
) -> Result<(), DescriptorError> {
    if descriptor != &compile_with_options(bytes, target, capabilities, availability, options)? {
        return Err(DescriptorError::Mismatch);
    }
    Ok(())
}
