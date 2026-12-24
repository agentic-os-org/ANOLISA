//! Compare saved recommendations without requiring a particular host or root.
use serde_json::{json, Value};
use std::{
    fs,
    process::Command,
    sync::atomic::{AtomicUsize, Ordering},
};

fn compare(before: &str, after: Option<&str>, code: i32) -> Value {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let dir = std::env::temp_dir().join(format!(
        "ktuner-diff-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    ));
    fs::create_dir(&dir).unwrap();
    fs::write(dir.join("before"), before).unwrap();
    if let Some(data) = after {
        fs::write(dir.join("after"), data).unwrap();
    }
    let out = Command::new(env!("CARGO_BIN_EXE_ktuner"))
        .current_dir(&dir)
        .args(["diff", "before", "after"])
        .output()
        .unwrap();
    assert_eq!(fs::read_to_string(dir.join("before")).unwrap(), before);
    fs::remove_file(dir.join("before")).unwrap();
    if let Some(data) = after {
        assert_eq!(fs::read_to_string(dir.join("after")).unwrap(), data);
        fs::remove_file(dir.join("after")).unwrap();
    }
    fs::remove_dir(dir).unwrap();
    assert_eq!(out.status.code(), Some(code), "{out:?}");
    if code == 2 {
        assert!(out.stdout.is_empty());
        let err: Value = serde_json::from_slice(&out.stderr).unwrap();
        assert!(err["error"].is_string());
        return err;
    }
    assert!(out.stderr.is_empty(), "{out:?}");
    serde_json::from_slice(&out.stdout).unwrap()
}

fn row(name: &str) -> Value {
    json!({"param":name, "current":"1","recommended":"2","writable":true})
}

#[test]
fn ignores_order_explanations_and_host_metadata() {
    let mut a = row("a");
    a["reason"] = json!("old wording");
    let left = json!({"score": 40, "recommendations": [row("z"), a]});
    let right = json!({"score": 60, "recommendations":[row("a"),row("z")]});
    assert_eq!(
        compare(&left.to_string(), Some(&right.to_string()), 0),
        json!({"added":[], "removed":[], "changed":[]})
    );
}

#[test]
fn compares_exact_names_in_order_and_keeps_both_sides() {
    let left = json!({"recommendations":[row("vm.x"),row("z"),row("b"),row("a"),row("q")]});
    let mut a = row("a");
    a["current"] = json!("0");
    let mut b = row("b");
    b["recommended"] = json!("3");
    let mut z = row("z");
    z["writable"] = json!(false);
    z["skip_reason"] = json!("unwritable");
    let right = json!({"recommendations":[z,row("vm/x"),b,row("A"),a]});
    let delta = compare(&left.to_string(), Some(&right.to_string()), 1);
    assert_eq!(delta["added"], json!([row("A"), row("vm/x")]));
    assert_eq!(delta["removed"], json!([row("q"), row("vm.x")]));
    let changes = delta["changed"].as_array().unwrap();
    assert_eq!(changes.len(), 3);
    assert_eq!(changes[0]["before"], row("a"));
    assert_eq!(changes[0]["after"], a);
    assert_eq!(changes[1]["before"], row("b"));
    assert_eq!(changes[1]["after"], b);
    assert_eq!(changes[2]["before"], row("z"));
    assert_eq!(changes[2]["after"], z);
}

#[test]
fn skip_reason_alone_changes_applicability() {
    let left = json!({"recommendations":[row("x")]});
    let mut right = left.clone();
    right["recommendations"][0]["skip_reason"] = json!("runtime_dangerous");
    let delta = compare(&left.to_string(), Some(&right.to_string()), 1);
    assert_eq!(
        delta["changed"][0]["after"]["skip_reason"],
        "runtime_dangerous"
    );
}

#[test]
fn invalid_input_on_either_side_emits_no_delta() {
    let valid = json!({"recommendations":[row("a")]}).to_string();
    for bad in [
        "{".to_string(),
        "{}".to_string(),
        json!({"recommendations":{}}).to_string(),
        json!({"recommendations":[row("x"),row("x")]}).to_string(),
        json!({"recommendations":[row("x"),row(" ")]}).to_string(),
        json!({"recommendations":[row("x"),{"param":"y"}]}).to_string(),
        json!({"recommendations":[{"param":"x","current":1,"recommended":"2","writable":true}]})
            .to_string(),
    ] {
        assert!(compare(&bad, Some(&valid), 2)["error"]
            .as_str()
            .unwrap()
            .contains("before"));
        assert!(compare(&valid, Some(&bad), 2)["error"]
            .as_str()
            .unwrap()
            .contains("after"));
    }
    assert!(compare(&valid, None, 2)["error"]
        .as_str()
        .unwrap()
        .contains("after"));
}
