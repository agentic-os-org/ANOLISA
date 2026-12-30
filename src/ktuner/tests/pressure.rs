//! Exercise the public pressure command on hosts with or without PSI.

use std::process::Command;

#[test]
fn pressure_reports_a_sample_or_a_json_error() {
    let out = Command::new(env!("CARGO_BIN_EXE_ktuner"))
        .args(["pressure", "--interval-ms", "5"])
        .output()
        .unwrap();
    if out.status.code() == Some(2) {
        let error: serde_json::Value = serde_json::from_slice(&out.stderr).unwrap();
        assert!(error["error"].as_str().unwrap().contains("PSI"), "{error}");
        assert!(out.stdout.is_empty());
        return;
    }
    assert!(out.status.success());
    let body: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(body["scope"], "system");
    assert_eq!(body["interval_ms"], 5);
    let mut found = false;
    for name in ["cpu", "memory", "io"] {
        let value = body.get(name).unwrap();
        if !value.is_null() {
            found = true;
            assert!(value["elapsed_us"].as_u64().unwrap() >= 5_000);
            assert!(value["some_us"].is_u64());
            let full = value.get("full_us").unwrap();
            assert!(full.is_null() || (name != "cpu" && full.is_u64()));
        }
    }
    assert!(found);
}

#[test]
fn pressure_rejects_zero_interval() {
    let out = Command::new(env!("CARGO_BIN_EXE_ktuner"))
        .args(["pressure", "--interval-ms", "0"])
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(2));
    assert!(out.stdout.is_empty());
    let error: serde_json::Value = serde_json::from_slice(&out.stderr).unwrap();
    assert!(error["error"].as_str().unwrap().contains("--interval-ms"));
}
