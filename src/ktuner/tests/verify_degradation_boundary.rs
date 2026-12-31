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
fn exact_ten_percent_latency_ties_are_not_degraded() {
    let before = [
        metric("syscall overhead", 110.02, "ns/call"),
        metric("context switch", 4.0, "μs/RTT"),
    ];
    let after = [
        metric("context switch", 4.4, "μs/RTT"),
        metric("syscall overhead", 121.022, "ns/call"),
    ];

    assert_eq!(
        verify_and_report(&before, &after).degraded,
        Vec::<String>::new()
    );
}

#[test]
fn just_over_and_just_under_the_latency_limit_keep_the_strict_boundary() {
    // 121.022 is exactly 10% slower than 110.02; 4.400001 is just over.
    let before = [
        metric("syscall overhead", 110.02, "ns/call"),
        metric("context switch", 4.0, "μs/RTT"),
    ];
    let after = [
        metric("context switch", 4.400001, "μs/RTT"),
        metric("syscall overhead", 121.022, "ns/call"),
    ];
    assert_eq!(
        verify_and_report(&before, &after).degraded,
        ["context switch"]
    );

    let before = [metric("syscall overhead", 110.02, "ns/call")];
    let after = [metric("syscall overhead", 121.022001, "ns/call")];
    assert_eq!(
        verify_and_report(&before, &after).degraded,
        ["syscall overhead"]
    );
}

#[test]
fn exact_ten_percent_throughput_ties_are_not_degraded() {
    for (before_value, after_value) in [(100.0, 90.0), (4.0, 3.6)] {
        let before = [metric("seq_read", before_value, "MB/s")];
        let after = [metric("seq_read", after_value, "MB/s")];
        assert_eq!(
            verify_and_report(&before, &after).degraded,
            Vec::<String>::new(),
            "{before_value} -> {after_value}"
        );
    }
}

#[test]
fn just_below_the_throughput_limit_is_degraded() {
    let before = [metric("seq_read", 100.0, "MB/s")];
    let after = [metric("seq_read", 89.9999999999, "MB/s")];
    assert_eq!(verify_and_report(&before, &after).degraded, ["seq_read"]);
}

#[test]
fn decimal_ties_do_not_combine_into_a_rollback() {
    let before = [
        metric("memcpy", 100.25, "GB/s"),
        metric("syscall overhead", 128.39, "ns/call"),
    ];
    let after = [
        metric("syscall overhead", 141.229, "ns/call"),
        metric("memcpy", 90.225, "GB/s"),
    ];
    assert!(verify_and_report(&before, &after).degraded.is_empty());

    // Small real changes beyond the rounding margin must still count.
    let slower = [
        metric("syscall overhead", 141.229_000_000_001, "ns/call"),
        metric("memcpy", 90.224_999_999_999, "GB/s"),
    ];
    assert_eq!(
        verify_and_report(&before, &slower).degraded,
        ["memcpy", "syscall overhead"]
    );
}
