use std::process::Command;

#[test]
fn disks_returns_only_the_sorted_inventory() {
    let out = Command::new(env!("CARGO_BIN_EXE_ktuner"))
        .arg("disks")
        .output()
        .expect("run ktuner disks");
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    assert!(out.stderr.is_empty());
    let body: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(body.as_object().unwrap().len(), 1);
    let disks = body["disks"].as_array().unwrap();
    let names: Vec<_> = disks.iter().map(|d| d["name"].as_str().unwrap()).collect();
    assert!(names.windows(2).all(|pair| pair[0] <= pair[1]));
    for disk in disks {
        for field in ["nr_requests", "read_ahead_kb", "rq_affinity"] {
            let reading = disk.get(field).expect("missing queue field");
            assert!(reading.is_null() || reading.is_u64());
        }
    }
}

#[test]
fn disks_does_not_accept_diagnostic_filters() {
    let out = Command::new(env!("CARGO_BIN_EXE_ktuner"))
        .args(["disks", "--category", "io"])
        .output()
        .expect("run ktuner disks");
    assert_eq!(out.status.code(), Some(2));
    assert!(out.stdout.is_empty());
    let body: serde_json::Value = serde_json::from_slice(&out.stderr).unwrap();
    assert!(body["error"].as_str().unwrap().contains("--category"));
}
