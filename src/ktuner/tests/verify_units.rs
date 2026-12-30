use ktuner_engine::bench::BenchResult;
use ktuner_engine::tuner::verify_and_report;

fn metric(name: &str, value: f64, unit: &str) -> BenchResult {
    BenchResult {
        name: name.into(),
        value,
        unit: unit.into(),
    }
}

#[test]
fn latency_in_different_units_is_not_a_numeric_improvement() {
    let before = [metric("sync", 900.0, "ns"), metric("read", 100.0, "MiB/s")];
    let after = [metric("read", 65.0, "MiB/s"), metric("sync", 2.0, "μs")];

    assert_eq!(
        verify_and_report(&before, &after).degraded,
        ["sync", "read"]
    );
}

#[test]
fn a_unit_conflict_within_either_run_counts_once_in_any_order() {
    let ns = metric("sync", 100.0, "ns");
    let us = metric("sync", 100.0, "μs");
    let single = std::slice::from_ref(&ns);
    let mut mixed = [ns.clone(), ns.clone(), us];

    for _ in 0..mixed.len() {
        assert_eq!(verify_and_report(&mixed, single).degraded, ["sync"]);
        assert_eq!(verify_and_report(single, &mixed).degraded, ["sync"]);
        mixed.rotate_left(1);
    }
}

#[test]
fn matching_units_keep_the_normal_thresholds() {
    let before = [metric("sync", 900.0, "ns"), metric("read", 100.0, "MiB/s")];
    let after = [metric("read", 90.0, "MiB/s"), metric("sync", 990.0, "ns")];
    assert!(verify_and_report(&before, &after).degraded.is_empty());
}
