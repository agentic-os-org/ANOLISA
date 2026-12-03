//! Replace one unit in the closed scenario registry without adding a wire scenario.

use std::collections::BTreeMap;
use std::sync::Arc;

use semantic_arbiter::contract::{AnswerValue, Reason, Scenario, UnitAnswer};
use semantic_arbiter::judgment::{JudgmentUnit, JudgmentUnitRegistry, SnapshotUnit, TaskScopeUnit};
use semantic_arbiter::model::{NoulProbability, NoulQuestion};

struct ReviewedPreservationUnit;

impl JudgmentUnit for ReviewedPreservationUnit {
    fn scenario(&self) -> Scenario {
        Scenario::Preservation
    }

    fn questions(&self) -> Vec<(&'static str, NoulQuestion)> {
        vec![(
            "reviewed-preservation",
            NoulQuestion::new("Does the reviewed task require preserving this resource?".into()),
        )]
    }

    fn decide(
        &self,
        baseline: &UnitAnswer,
        probabilities: &BTreeMap<String, NoulProbability>,
        threshold: u32,
    ) -> UnitAnswer {
        let Some(probability) = probabilities.get("reviewed-preservation") else {
            return UnitAnswer {
                value: AnswerValue::Unknown,
                confidence_ppm: 0,
                reason: Reason::Undetermined,
                ..baseline.clone()
            };
        };
        if probability.supports_yes(threshold) {
            UnitAnswer {
                unit: baseline.unit,
                value: AnswerValue::Preserve,
                confidence_ppm: probability.yes_ppm(),
                reason: Reason::Preserved,
                evidence_refs: baseline.evidence_refs.clone(),
            }
        } else {
            UnitAnswer {
                unit: baseline.unit,
                value: AnswerValue::Unknown,
                confidence_ppm: 0,
                reason: Reason::Undetermined,
                evidence_refs: baseline.evidence_refs.clone(),
            }
        }
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let registry = JudgmentUnitRegistry::new(
        Arc::new(ReviewedPreservationUnit),
        Arc::new(TaskScopeUnit),
        Arc::new(SnapshotUnit),
    )?;
    let question_ids: Vec<_> = [
        Scenario::Preservation,
        Scenario::TaskScope,
        Scenario::Snapshot,
    ]
    .into_iter()
    .flat_map(|scenario| {
        registry
            .unit(scenario)
            .questions()
            .into_iter()
            .map(|(id, _)| id)
    })
    .collect();
    println!("{}", question_ids.join(" "));
    Ok(())
}
