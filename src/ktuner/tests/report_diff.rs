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
    Command::new(env!("CARGO_BIN_EXE_ktuner"))
        .arg("diff")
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
