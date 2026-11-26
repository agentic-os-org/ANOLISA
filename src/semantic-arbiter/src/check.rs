//! Deterministic preservation and task-scope checking, with no model, filesystem or network access.

use crate::contract::{
    AnswerValue, EvidenceFact, Provenance, Reason, RebuildResult, Scenario, UnitAnswer,
};
use crate::outcome::{blocked_reason, compose, CandidateControl};
use crate::protocol::{
    input_digest, validate_request, CheckRequest, CheckResponse, ContractError, API_VERSION,
};

/// Check a frozen synthetic request; a valid block is a successful judgment.
pub fn check(request: &CheckRequest) -> Result<CheckResponse, ContractError> {
    validate_request(request)?;
    let answers = evaluate_answers(request)?;
    let controls = answers.iter().map(|answer| {
        if blocked_reason(answer.reason) {
            CandidateControl::Block
        } else {
            CandidateControl::Allow
        }
    });
    let outcome = compose(&answers, &request.binding, controls);
    Ok(CheckResponse {
        api_version: API_VERSION.into(),
        request_id: request.request_id.clone(),
        mode: request.mode,
        binding: request.binding.clone(),
        input_digest: input_digest(request)?,
        answers,
        outcome,
    })
}

pub(crate) fn evaluate_answers(request: &CheckRequest) -> Result<Vec<UnitAnswer>, ContractError> {
    reference_answers(
        &crate::validation::Input::from(request),
        request.check_at_ms,
    )
}

pub(crate) fn reference_answers(
    request: &crate::validation::Input<'_>,
    now_ms: u64,
) -> Result<Vec<UnitAnswer>, ContractError> {
    let evidence_bytes = serde_json::to_vec(&request.evidence)
        .map_err(|_| ContractError::InvalidInput)?
        .len();
    let failure = if now_ms >= request.budget.deadline_ms {
        Some(Reason::BudgetExceeded)
    } else if request.evidence.len() > request.budget.max_evidence_items
        || evidence_bytes > request.budget.max_evidence_bytes
    {
        Some(Reason::EvidenceBudgetExceeded)
    } else {
        None
    };
    Ok([
        Scenario::Preservation,
        Scenario::TaskScope,
        Scenario::Snapshot,
        Scenario::Diagnosis,
    ]
    .into_iter()
    .filter(|unit| request.scenarios.contains(unit))
    .map(|unit| {
        let (reason, evidence_refs) = match failure {
            Some(reason) => (reason, vec![]),
            None => evaluate_unit(request, now_ms, unit),
        };
        let value = match reason {
            Reason::Allowed => AnswerValue::Allow,
            Reason::Preserved => AnswerValue::Preserve,
            Reason::NeedsSnapshot => AnswerValue::NeedsSnapshot,
            Reason::OutsideScope => AnswerValue::OutsideScope,
            _ => AnswerValue::Unknown,
        };
        UnitAnswer {
            unit,
            value,
            confidence_ppm: if value == AnswerValue::Unknown {
                0
            } else {
                1_000_000
            },
            reason,
            evidence_refs,
        }
    })
    .collect())
}

fn evaluate_unit(
    request: &crate::validation::Input<'_>,
    now_ms: u64,
    unit: Scenario,
) -> (Reason, Vec<String>) {
    if unit == Scenario::Diagnosis {
        // Diagnosis consumes runtime interruptions observed by an external
        // source and delivered as facts, independent of task authorization or
        // rebuild claims. Fresh facts qualify the deterministic local decision.
        let refs: Vec<String> = request
            .evidence
            .iter()
            .filter(|e| {
                matches!(e.fact, EvidenceFact::RuntimeInterruption { .. })
                    && e.captured_at_ms <= now_ms
                    && e.valid_until_ms > now_ms
            })
            .map(|e| e.id.clone())
            .collect();
        return (Reason::Allowed, refs);
    }
    let Some(task) = &request.task else {
        return (Reason::MissingTask, vec![]);
    };
    let changes = &request.candidate.changes;
    if changes
        .iter()
        .any(|change| task.preserve_resource_ids.contains(&change.resource_id))
    {
        return (Reason::Preserved, vec![]);
    }
    // An omitted allowance declares no ceiling, so scope is left to the semantic
    // units instead of denying every resource an operator did not enumerate. A
    // declared allowance keeps excluding each resource it omits.
    if !task.allowed_resource_ids.is_empty()
        && changes
            .iter()
            .any(|change| !task.allowed_resource_ids.contains(&change.resource_id))
    {
        return (Reason::OutsideScope, vec![]);
    }
    if request.gaps.iter().any(|gap| gap.scenario == unit) {
        return (Reason::EvidenceGap, vec![]);
    }
    if unit == Scenario::TaskScope {
        return (Reason::Allowed, vec![]);
    }
    // Preservation and snapshot both read the rebuild facts: the facts gate the
    // model question on integrity only, and the model decides retention and
    // recovery from them.
    let mut refs = vec![];
    let mut failure = None;
    for change in changes {
        let (reason, mut resource_refs) = rebuild_integrity(request, now_ms, &change.resource_id);
        refs.append(&mut resource_refs);
        // The first unestablished resource in candidate order names the failure.
        if reason != Reason::Allowed {
            failure.get_or_insert(reason);
        }
    }
    refs.sort();
    refs.dedup();
    (failure.unwrap_or(Reason::Allowed), refs)
}

/// Integrity of rebuild evidence for one changed resource; any established result is allowed.
pub(crate) fn rebuild_integrity(
    request: &crate::validation::Input<'_>,
    now_ms: u64,
    resource: &str,
) -> (Reason, Vec<String>) {
    let matching: Vec<_> = request
        .evidence
        .iter()
        .filter(|evidence| match &evidence.fact {
            EvidenceFact::Rebuild { resource_id, .. } => resource_id == resource,
            // Diagnosis facts are not per-resource rebuild claims.
            EvidenceFact::RuntimeInterruption { .. } => false,
        })
        .collect();
    if matching.is_empty() {
        return (Reason::MissingEvidence, vec![]);
    }
    let qualified: Vec<_> = matching
        .into_iter()
        .filter(|evidence| evidence.provenance == Provenance::LocalVerifier)
        .collect();
    if qualified.is_empty() {
        return (Reason::UntrustedEvidence, vec![]);
    }
    let mut refs: Vec<_> = qualified.iter().map(|e| e.id.clone()).collect();
    refs.sort();
    if qualified
        .iter()
        .any(|evidence| evidence.captured_at_ms > now_ms || evidence.valid_until_ms <= now_ms)
    {
        return (Reason::StaleEvidence, refs);
    }
    let results: Vec<_> = qualified
        .iter()
        .filter_map(|evidence| match evidence.fact {
            EvidenceFact::Rebuild { result, .. } => Some(result),
            _ => None,
        })
        .collect();
    let identical = results.contains(&RebuildResult::Identical);
    let unique = results.contains(&RebuildResult::Unique);
    let absent = results.contains(&RebuildResult::Absent);
    // Two byte-level claims can contradict each other, and absence contradicts any byte-level
    // claim about the same resource. Either way the disagreement is surfaced rather than
    // resolved by precedence, because no ordering between sources is trustworthy.
    if (identical && unique) || (absent && (identical || unique)) {
        (Reason::ConflictingEvidence, refs)
    } else if results.contains(&RebuildResult::Unknown) {
        (Reason::Undetermined, refs)
    } else {
        // Identical, absent and unique are all established facts; evaluation turns a
        // unique snapshot result into a recovery point without a model question.
        (Reason::Allowed, refs)
    }
}
