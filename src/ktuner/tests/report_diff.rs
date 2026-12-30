//! Compare saved reports through the public CLI without writing to the kernel.

use serde_json::{json, Value};
use std::io::Write;
use std::path::PathBuf;
use std::process::{Command, Output};
use std::sync::atomic::{AtomicUsize, Ordering};

struct Saved(PathBuf);

impl Drop for Saved {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

fn save(bytes: &[u8]) -> Saved {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let path = std::env::temp_dir().join(format!(
        "ktuner-diff-{}-{}.json",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    ));
    let mut file = std::fs::File::create_new(&path).unwrap();
    let saved = Saved(path);
    file.write_all(bytes).unwrap();
    saved
}

fn compare(before: &Saved, after: &Saved) -> Output {
    run_diff("diff", before, after)
}

fn run_diff(command: &str, before: &Saved, after: &Saved) -> Output {
    Command::new(env!("CARGO_BIN_EXE_ktuner"))
        .arg(command)
        .arg(&before.0)
        .arg(&after.0)
        .output()
        .unwrap()
}

fn report(rows: &[Value]) -> Saved {
    save(
        &serde_json::to_vec(&json!({
            "score": 30, "total_checked": 220, "recommendations": rows
        }))
        .unwrap(),
    )
}

fn row(param: &str) -> Value {
    json!({"param": param, "current": "60", "recommended": "1", "writable": true,
           "category": "performance", "subcategory": "memory",
           "confidence": "high", "reason": "before"})
}

fn result(out: Output, code: i32) -> Value {
    assert_eq!(out.status.code(), Some(code), "{out:?}");
    assert!(out.stderr.is_empty(), "{out:?}");
    serde_json::from_slice(&out.stdout).unwrap()
}

#[test]
fn saved_check_round_trips_without_changes() {
    let out = Command::new(env!("CARGO_BIN_EXE_ktuner"))
        .arg("check")
        .output()
        .unwrap();
    assert!(matches!(out.status.code(), Some(0 | 1)), "{out:?}");
    let snapshot = save(&out.stdout);
    assert_eq!(
        result(compare(&snapshot, &snapshot), 0),
        json!({"added": {}, "changed": {}, "removed": {}})
    );
    assert_eq!(std::fs::read(&snapshot.0).unwrap(), out.stdout);
}

#[test]
fn matching_ignores_order_host_metadata_and_explanations() {
    let mut a = row("vm.swappiness");
    let b = row("vm.dirty_ratio");
    let before = report(&[a.clone(), b.clone()]);
    a["reason"] = json!("another language");
    let after = save(
        &serde_json::to_vec(&json!({
            "system": {"cpu_cores": 64}, "score": 55, "total_checked": 221,
            "recommendations": [b, a]
        }))
        .unwrap(),
    );
    assert_eq!(
        result(compare(&before, &after), 0),
        json!({"added": {}, "changed": {}, "removed": {}})
    );
}

#[test]
fn same_score_can_hide_changes_in_both_directions() {
    let mut a = row("vm.swappiness");
    let before = report(&[row("block/sda/scheduler"), a.clone()]);
    a["current"] = json!("25");
    a["recommended"] = json!("0");
    let new = row("block/sdA/scheduler");
    let after = report(&[a.clone(), new.clone()]);
    let diff = result(compare(&before, &after), 1);
    let reverse = result(compare(&after, &before), 1);
    assert_eq!(diff["added"], reverse["removed"]);
    assert_eq!(diff["removed"], reverse["added"]);
    assert_eq!(diff["added"]["block/sdA/scheduler"]["current"], "60");
    assert_eq!(diff["removed"]["block/sda/scheduler"]["recommended"], "1");
    let changes = diff["changed"].as_object().unwrap();
    assert_eq!(changes.len(), 1);
    let delta = &changes["vm.swappiness"];
    assert_eq!(delta["before"]["current"], "60");
    assert_eq!(delta["after"]["current"], "25");
    assert_eq!(delta["after"]["recommended"], "0");
    assert_eq!(
        delta["after"],
        reverse["changed"]["vm.swappiness"]["before"]
    );
    assert!(delta["before"].get("reason").is_none());
    assert_eq!(diff, result(compare(&before, &report(&[new, a])), 1));
}

#[test]
fn changes_to_the_plan_alone_are_visible() {
    let a = row("vm.swappiness");
    let before = report(std::slice::from_ref(&a));
    for (field, value) in [
        ("writable", json!(false)),
        ("skip_reason", json!("unwritable")),
        ("recommended", json!("5")),
        ("confidence", json!("medium")),
        ("category", json!("security")),
        ("subcategory", json!("io")),
    ] {
        let mut b = a.clone();
        b[field] = value.clone();
        let diff = result(compare(&before, &report(&[b])), 1);
        assert_eq!(diff["changed"]["vm.swappiness"]["after"][field], value);
    }
}

#[test]
fn malformed_or_ambiguous_input_fails_before_any_output() {
    let valid = report(&[row("vm.swappiness")]);
    let other = row("vm.dirty_ratio");
    let invalid = [
        save(b"{"),
        save(br#"{"recommendations":[]}"#),
        save(br#"{"score":30,"total_checked":210}"#),
        report(&[json!({"param":"vm.swappiness"})]),
        report(&[row(" ")]),
        report(&[other.clone(), other]),
    ];
    for bad in invalid {
        for output in [compare(&valid, &bad), compare(&bad, &valid)] {
            assert_eq!(output.status.code(), Some(2));
            assert!(output.stdout.is_empty());
            let error: Value = serde_json::from_slice(&output.stderr).unwrap();
            assert!(
                error["error"]
                    .as_str()
                    .unwrap()
                    .contains(bad.0.to_str().unwrap()),
                "{error}"
            );
        }
    }
}

// Bench reports identify measurements by metric, independently of request order.
fn measurements(rows: &[Value]) -> Saved {
    save(&serde_json::to_vec(&json!({"benchmarks": rows})).unwrap())
}

#[test]
fn compare_bench_reports_in_baseline_order_with_each_metrics_direction() {
    let before = measurements(&[
        json!({"metric":"syscall", "unit":"ns/call", "value":100}),
        json!({"metric":"io-throughput", "unit":"MiB/s", "value":50}),
    ]);
    let after = measurements(&[
        json!({"metric":"io-throughput", "unit":"MiB/s", "value":40}),
        json!({"metric":"syscall", "unit":"ns/call", "value":120}),
    ]);
    let delta = result(run_diff("bench-diff", &before, &after), 1);
    assert_eq!(
        delta,
        json!({"threshold_percent":10.0, "comparisons":[
            {"metric":"syscall","unit":"ns/call","before":100.0,"after":120.0,
             "change_percent":20.0,"degraded":true},
            {"metric":"io-throughput","unit":"MiB/s","before":50.0,"after":40.0,
             "change_percent":-20.0,"degraded":true}
        ]})
    );
    let reverse = result(run_diff("bench-diff", &after, &before), 0);
    assert_eq!(reverse["comparisons"][0]["metric"], "io-throughput");
    assert_eq!(reverse["comparisons"][0]["degraded"], false);
}

#[test]
fn bench_diff_tolerates_the_threshold_and_flags_a_single_regression() {
    let sample = |time, rate| {
        measurements(&[
            json!({"metric":"context-switch", "unit":"μs/RTT", "value":time}),
            json!({"metric":"memory-bandwidth", "unit":"GB/s", "value":rate}),
        ])
    };
    let baseline = sample(1.0, 10.0);
    let compare_to = |file: &Saved| run_diff("bench-diff", &baseline, file);
    let at = result(compare_to(&sample(1.1, 9.0)), 0);
    assert_eq!(at["comparisons"][0]["change_percent"], 10.0);
    assert_eq!(at["comparisons"][1]["change_percent"], -10.0);
    let over = result(compare_to(&sample(1.1, 8.999)), 1);
    assert_eq!(over["comparisons"][0]["degraded"], false);
    assert_eq!(over["comparisons"][1]["degraded"], true);
}

#[test]
fn invalid_bench_pairs_do_not_publish_partial_results() {
    let a = json!({"metric":"memory-latency","unit":"ns/access","value":33});
    let b = json!({"metric":"network-latency","unit":"μs/RTT","value":44});
    let valid = measurements(&[a.clone(), b.clone()]);
    let mut invalid = vec![
        save(b"{"),
        save(
            r#"{"benchmarks":[["memory-latency","ns/access",33],["network-latency","μs/RTT",44]]}"#
                .as_bytes(),
        ),
        report(&[]),
        measurements(&[]),
        measurements(std::slice::from_ref(&a)),
        measurements(&[a.clone(), b.clone(), b.clone()]),
        measurements(&[
            a.clone(),
            json!({"metric":"io-latency","unit":"μs/write","value":1}),
        ]),
    ];
    for (key, value) in [
        ("metric", json!("unknown")),
        ("unit", json!("ms")),
        ("value", json!(null)),
        ("value", json!(0)),
        ("value", json!(-1)),
    ] {
        let mut bad = b.clone();
        bad[key] = value;
        invalid.push(measurements(&[a.clone(), bad]));
    }
    for bad in invalid {
        for out in [
            run_diff("bench-diff", &valid, &bad),
            run_diff("bench-diff", &bad, &valid),
        ] {
            assert_eq!(out.status.code(), Some(2), "{out:?}");
            assert!(out.stdout.is_empty());
            let err: Value = serde_json::from_slice(&out.stderr).unwrap();
            let message = err["error"].as_str().unwrap();
            assert!(
                message.contains(valid.0.to_string_lossy().as_ref())
                    || message.contains(bad.0.to_string_lossy().as_ref()),
                "{message}"
            );
        }
    }
}

#[test]
fn bench_diff_preserves_the_first_readings_beyond_the_threshold() {
    let sample = |time, rate| {
        measurements(&[
            json!({"metric":"syscall","unit":"ns/call","value":time}),
            json!({"metric":"io-throughput","unit":"MiB/s","value":rate}),
        ])
    };
    let before = sample(1.0, 1.0);
    let after = sample(1.1000000000000003, 0.8999999999999999);
    let out = result(run_diff("bench-diff", &before, &after), 1);
    for row in out["comparisons"].as_array().unwrap() {
        assert_eq!(row["degraded"], true);
        assert!(row["change_percent"].as_f64().unwrap().abs() > 10.0);
    }

    // The exact percentage is just above ten but rounds to 10.0.
    let a = sample(1520.2554167850049, 246.27219492984608);
    let b = sample(1672.2809584635054, 221.64497543686147);
    let out = result(run_diff("bench-diff", &a, &b), 1);
    assert_eq!(out["comparisons"][0]["degraded"], true);
    assert_eq!(out["comparisons"][1]["degraded"], true);

    let within = sample(1.0999999999999999, 0.9000000000000001);
    let out = run_diff("bench-diff", &before, &within);
    assert_eq!(out.status.code(), Some(0));
    let text = String::from_utf8(out.stdout).unwrap();
    assert!(text.contains("1.0999999999999999"));
    assert!(text.contains("0.9000000000000001"));
}
