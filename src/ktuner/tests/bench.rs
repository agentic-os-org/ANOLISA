// SPDX-License-Identifier: Apache-2.0
//! Exercise the actual selection and the single JSON response on each stream.
#![cfg(target_os = "linux")]

use serde_json::Value;
use std::process::{Command, Output};

fn bench(metrics: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_ktuner"))
        .arg("bench")
        .args(metrics)
        .output()
        .unwrap()
}

#[test]
fn selected_metrics_keep_first_request_order_and_numeric_units() {
    let output = bench(&["memory-bandwidth", "syscall", "memory-bandwidth"]);
    assert!(output.status.success(), "{output:?}");
    assert!(output.stderr.is_empty());
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    let rows = report["benchmarks"].as_array().unwrap();
    assert_eq!(rows.len(), 2);
    for (row, (metric, unit)) in rows
        .iter()
        .zip([("memory-bandwidth", "GB/s"), ("syscall", "ns/call")])
    {
        assert_eq!(row["metric"], metric);
        assert_eq!(row["unit"], unit);
        assert!(row["value"].as_f64().is_some_and(f64::is_finite));
    }
}

#[test]
fn missing_and_unknown_metrics_are_usage_errors() {
    for metrics in [&[][..], &["io-latency", "typo"]] {
        let output = bench(metrics);
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
        let body: Value = serde_json::from_slice(&output.stderr).unwrap();
        let error = body["error"].as_str().unwrap();
        assert!(
            error.contains(if metrics.is_empty() {
                "METRICS"
            } else {
                "typo"
            }),
            "{error}"
        );
    }
}

#[test]
fn a_failed_measurement_discards_earlier_samples() {
    // Limit only the child. An ignored SIGXFSZ makes the scratch write
    // return EFBIG. The two output pipes are unaffected by the limit.
    let output = Command::new("/bin/sh")
        .args(["-c", "ulimit -f 0 && trap '' XFSZ && exec \"$@\"", "bench"])
        .arg(env!("CARGO_BIN_EXE_ktuner"))
        .args(["bench", "syscall", "io-latency"])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert!(output.stdout.is_empty());
    let body: Value = serde_json::from_slice(&output.stderr).unwrap();
    assert!(body["error"].as_str().unwrap().contains("io-latency"));
}

#[test]
fn refused_memory_buffers_report_the_failed_metric_only() {
    // Restrict only the CLI process. At 24 MiB the two metrics cannot
    // hold their working sets. On 64-bit, 48 MiB admits the shuffle
    // buffer but leaves insufficient space for the second index array.
    for (metric, kib) in [
        ("memory-bandwidth", "24576"),
        ("memory-latency", "24576"),
        #[cfg(target_pointer_width = "64")]
        ("memory-latency", "49152"),
    ] {
        let output = Command::new("/bin/sh")
            .args([
                "-c",
                r#"ulimit -c 0 && ulimit -v "$1" && shift && exec "$@""#,
                "bench",
                kib,
            ])
            .arg(env!("CARGO_BIN_EXE_ktuner"))
            .args(["bench", "syscall", metric])
            .output()
            .unwrap();
        assert_eq!(
            output.status.code(),
            Some(2),
            "{metric} at {kib} KiB: {output:?}"
        );
        assert!(output.stdout.is_empty());
        let body: Value = serde_json::from_slice(&output.stderr).unwrap();
        assert!(body["error"].as_str().unwrap().contains(metric), "{body}");
    }
}
