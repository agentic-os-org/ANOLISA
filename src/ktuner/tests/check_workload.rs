use serde_json::Value;
use std::process::Command;

fn check(args: &[&str]) -> (i32, Value) {
    let output = Command::new(env!("CARGO_BIN_EXE_ktuner"))
        .arg("check")
        .args(args)
        .output()
        .expect("run check");
    assert!(
        output.stderr.is_empty(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let report: Value = serde_json::from_slice(&output.stdout).expect("JSON report");
    let rows = report["recommendations"]
        .as_array()
        .expect("recommendations");
    let code = output.status.code().expect("normal exit");
    assert_eq!(code, i32::from(!rows.is_empty()));
    (code, report)
}

#[test]
fn explicit_profiles_keep_the_observation_separate() {
    let (_, automatic) = check(&[]);
    assert!(automatic.get("detected_workload").is_none());
    for name in [
        "mixed",
        "memory-intensive",
        "network-intensive",
        "io-throughput",
        "io-latency",
    ] {
        let (_, planned) = check(&["--workload", name]);
        assert_eq!(planned["workload"], name);
        assert!(planned["detected_workload"].is_string());
        assert_eq!(
            planned.as_object().unwrap().len(),
            automatic.as_object().unwrap().len() + 1
        );
    }
}

#[test]
fn filters_apply_to_the_selected_workload() {
    let (code, report) = check(&[
        "--workload",
        "io-latency",
        "--category",
        "net",
        "--only",
        "vm.dirty_ratio",
    ]);
    assert_eq!(code, 0);
    assert_eq!(report["workload"], "io-latency");
    assert_eq!(report["unmatched_only"][0], "vm.dirty_ratio");
    assert_eq!(report["predicted_score"], report["score"]);
}

#[test]
fn only_check_accepts_one_known_workload() {
    for args in [
        &["check", "--workload", "database"][..],
        &["check", "--workload", "mixed", "--workload", "io-latency"],
        &["tune", "--dry-run", "--workload", "mixed"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_ktuner"))
            .args(args)
            .output()
            .expect("run ktuner");
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
        let error: Value = serde_json::from_slice(&output.stderr).expect("JSON error");
        assert!(error["error"].as_str().unwrap().contains("--workload"));
    }
}

#[test]
fn planned_latency_uses_the_engine_advice_before_filtering() {
    let info = ktuner_engine::gather_system_info().expect("read host settings");
    let eval = ktuner_engine::rules::evaluate_with_workload(
        &info,
        &ktuner_engine::WorkloadType::IoLatency,
    )
    .expect("evaluate a planned workload");
    let expected = eval
        .recommendations
        .iter()
        .find(|rec| rec.param == "vm.dirty_ratio");
    let (_, report) = check(&["--workload", "io-latency", "--only", "vm.dirty_ratio"]);
    let rows = report["recommendations"].as_array().unwrap();
    assert_eq!(rows.len(), usize::from(expected.is_some()));
    if let Some(rec) = expected {
        assert_eq!(rows[0]["param"], rec.param);
        assert_eq!(rows[0]["recommended"], rec.recommended_value);
    }
}
