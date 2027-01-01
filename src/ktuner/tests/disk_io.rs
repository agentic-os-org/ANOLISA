// SPDX-License-Identifier: Apache-2.0
//! Check the read-only command's public argument and error contracts.
#![cfg(target_os = "linux")]

use std::process::Command;

fn rejects(args: &[&str], expected: &str) {
    let output = Command::new(env!("CARGO_BIN_EXE_ktuner"))
        .arg("disk-io")
        .args(args)
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(2));
    assert!(output.stdout.is_empty());
    let body: serde_json::Value = serde_json::from_slice(&output.stderr).unwrap();
    let error = body["error"].as_str().unwrap();
    assert!(error.contains(expected), "{error}");
}

#[test]
fn requires_a_device_and_bounds_the_sample_window() {
    rejects(&[], "<DEVICES>");
    for interval in ["0", "60001"] {
        rejects(&["--interval-ms", interval, "sda"], "invalid value");
    }
}

#[test]
fn absent_device_names_the_missing_input_without_a_partial_report() {
    rejects(
        &["--interval-ms", "1", "missing-ktuner-device"],
        "missing-ktuner-device",
    );
}
