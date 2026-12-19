//! Source identity for paid causal analyses; not part of the HTTP response.

use agentsight_atif::AtifTrajectory;
use serde_json::Value;
use sha2::{Digest, Sha256};

/// Grounding reads preceding evidence as well as the selected round. The
/// pipeline also uses the session's last timestamp as its reference clock.
pub(super) fn fingerprint(
    trajectory: &AtifTrajectory,
    round: std::ops::Range<usize>,
) -> Result<String, serde_json::Error> {
    let steps = &trajectory.steps[..round.end];
    let message_shapes: Vec<bool> = steps
        .iter()
        .map(|step| step.message_is_content_parts)
        .collect();
    let mut value = serde_json::to_value((
        &trajectory.session_id,
        round.start,
        steps,
        message_shapes,
        trajectory
            .steps
            .last()
            .and_then(|step| step.timestamp.as_deref()),
    ))?;
    // Step.extra and tool arguments may contain maps whose iteration order
    // changes on reload. Equal input must still reuse its paid analysis.
    value.sort_all_objects();
    Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(&value)?)))
}

/// Bumped whenever round slicing or task extraction changes what a cached case
/// represents for the same ATIF steps:
/// - v1: initial source identity covering round bounds, preceding steps, and clock.
/// - v2: ignores system-injected user steps for round boundaries and strips
///   injected context tags from extracted task/contra summaries.
const SOURCE_IDENTITY_VERSION: u64 = 2;

/// Outcome of loading and fingerprinting the live trajectory before cache lookup.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum SourceState<'a> {
    /// Live trajectory loaded; `Some(hash)` when the requested round fingerprinted cleanly.
    Loaded(Option<&'a str>),
    /// Every eligible store confirmed the trajectory is absent (`404`), so a
    /// previously paid cached case may still be served after purge.
    ConfirmedMissing,
    /// At least one store failed to read or decode (`500`); never serve stale cache.
    LoadFailed,
}

/// Old rows have no source identity (or an older identity version). Keep them
/// readable when the trajectory was purged; when a source exists, recompute
/// once so stale task/round results are replaced under the current version.
pub(super) fn restored_case(mut value: Value, source: SourceState<'_>) -> Option<Value> {
    let metadata = value.as_object_mut()?.remove("_agentsight_causal_source");
    match source {
        SourceState::LoadFailed | SourceState::Loaded(None) => return None,
        SourceState::Loaded(Some(hash)) => {
            let metadata = metadata?;
            let version = metadata.get("version").and_then(Value::as_u64);
            if version != Some(SOURCE_IDENTITY_VERSION)
                || metadata.get("hash").and_then(Value::as_str) != Some(hash)
            {
                return None;
            }
        }
        SourceState::ConfirmedMissing => {
            if let Some(metadata) = metadata {
                let version = metadata.get("version").and_then(Value::as_u64);
                if !matches!(version, Some(1..=SOURCE_IDENTITY_VERSION)) {
                    return None;
                }
            }
        }
    }
    value.is_object().then_some(value)
}

pub(super) fn persisted_case(
    case: &super::CausalCase,
    source: Option<&str>,
) -> Result<String, serde_json::Error> {
    let mut value = serde_json::to_value(case)?;
    // Keep the existing case fields at the root so older binaries can still
    // display the case after a rollback. This reader strips private metadata.
    if let Some(object) = value.as_object_mut() {
        object.insert(
            "_agentsight_causal_source".into(),
            serde_json::json!({"version": SOURCE_IDENTITY_VERSION, "hash": source}),
        );
    }
    serde_json::to_string(&value)
}
