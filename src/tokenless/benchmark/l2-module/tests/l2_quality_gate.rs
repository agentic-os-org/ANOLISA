// Copyright 2026 Alibaba Cloud
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

use serde_json::json;
use tokenless_l2_bench::l2::Category;
use tokenless_l2_bench::l2::report::{
    CategoryComparison, GapStats, Report, RunSummary, SideAggregate,
};
use tokenless_l2_bench::l2::stats::LatencyPercentiles;

fn report(category: CategoryComparison) -> Report {
    Report {
        summary: RunSummary {
            date: "2026-01-01T00:00:00Z".to_string(),
            git_sha: "test".to_string(),
            git_dirty: Some(false),
            untracked_build_inputs: Some(0),
            headroom_revision: None,
            headroom_dirty: None,
            headroom_untracked: None,
            rtk_revision: None,
            rtk_dirty: None,
            platform: "test".to_string(),
            headroom_available: category.headroom.is_some(),
            rtk_available: category.tokenless.is_some(),
            probe_model: category
                .tokenless
                .as_ref()
                .and_then(|side| side.semantic_score)
                .map(|_| "test".to_string()),
            degradations: Vec::new(),
        },
        categories: vec![category],
        tasks: Vec::new(),
    }
}

fn side(semantic_score: Option<f64>) -> SideAggregate {
    SideAggregate {
        n: 2,
        reps: 1,
        tokens_before_mean: 200.0,
        compression_mean: 0.3,
        compression_ci: (0.3, 0.3),
        compression_mean_cl100k: 0.3,
        compression_ci_cl100k: (0.3, 0.3),
        retention_passed: 2,
        retention_total: 2,
        retention_ci: (0.3, 1.0),
        retention_missing: Vec::new(),
        semantic_score,
        probed_samples: if semantic_score.is_some() { 2 } else { 0 },
        unprobed_samples: if semantic_score.is_none() { 2 } else { 0 },
        latency_ms: Some(LatencyPercentiles {
            p50: 0.5,
            p95: 0.5,
            p99: 0.5,
        }),
        latency_samples: 2,
        latency_missing: 0,
        latency_basis: "fixture".to_string(),
        hr_tokens_evidence: None,
    }
}

#[test]
fn empty_benchmark_cannot_report_a_pass() {
    let report = report(CategoryComparison {
        category: Category::Command,
        compression_gap: None,
        input_asymmetry: None,
        tokenless: None,
        headroom: None,
    });
    let data = report.to_json();
    assert_eq!(data["quality_gate"], json!([]));
    assert_eq!(
        data["quality_gate_coverage"],
        json!({
            "compression_gap": {"evaluated": 0, "unavailable": 1},
            "semantic": {"evaluated": 0, "unavailable": 2},
            "latency": {"evaluated": 0, "unavailable": 2},
        })
    );
    let markdown = report.to_markdown();
    assert!(markdown.contains("No quality checks could be evaluated."));
    assert!(!markdown.contains("All checks passed"));
}

#[test]
fn partial_benchmark_assesses_only_available_checks() {
    let mut report = report(CategoryComparison {
        category: Category::Json,
        compression_gap: None,
        input_asymmetry: None,
        tokenless: Some(side(None)),
        headroom: None,
    });
    let data = report.to_json();
    assert_eq!(
        data["quality_gate_coverage"],
        json!({
            "compression_gap": {"evaluated": 0, "unavailable": 1},
            "semantic": {"evaluated": 0, "unavailable": 2},
            "latency": {"evaluated": 1, "unavailable": 1},
        })
    );
    let markdown = report.to_markdown();
    assert!(markdown.contains("No findings from the checks with measurements."));
    assert!(!markdown.contains("All checks passed"));
    assert!(report.quality_gate().is_empty());

    report.categories[0]
        .tokenless
        .as_mut()
        .unwrap()
        .latency_ms
        .as_mut()
        .unwrap()
        .p99 = 3.0;
    let data = report.to_json();
    assert_eq!(data["quality_gate"][0]["kind"], "latency_flag");
    assert_eq!(data["quality_gate"][0]["p99_ms"], 3.0);
    let markdown = report.to_markdown();
    assert!(markdown.contains("latency_flag"));
    assert!(!markdown.contains("All checks passed"));
}

fn complete_report() -> Report {
    report(CategoryComparison {
        category: Category::Json,
        compression_gap: Some(GapStats {
            mean: 0.0,
            ci: (0.0, 0.0),
            n_pairs: 2,
        }),
        input_asymmetry: None,
        tokenless: Some(side(Some(0.98))),
        headroom: Some(side(Some(0.98))),
    })
}

#[test]
fn missing_timing_alone_prevents_a_full_pass() {
    let mut report = complete_report();
    let headroom = report.categories[0].headroom.as_mut().unwrap();
    headroom.latency_ms = None;
    headroom.latency_samples = 0;
    headroom.latency_missing = 2;

    let data = report.to_json();
    assert_eq!(data["quality_gate"], json!([]));
    assert_eq!(
        data["quality_gate_coverage"]["latency"],
        json!({"evaluated": 1, "unavailable": 1})
    );
    let markdown = report.to_markdown();
    assert!(markdown.contains("| p99 latency | 1 | 1 |"));
    assert!(!markdown.contains("All checks passed"));
}

#[test]
fn complete_benchmark_can_report_a_pass() {
    let report = complete_report();
    let data = report.to_json();
    assert_eq!(
        data["quality_gate_coverage"],
        json!({
            "compression_gap": {"evaluated": 1, "unavailable": 0},
            "semantic": {"evaluated": 2, "unavailable": 0},
            "latency": {"evaluated": 2, "unavailable": 0},
        })
    );
    assert_eq!(data["quality_gate"], json!([]));
    assert!(report.to_markdown().contains("All checks passed"));
}
