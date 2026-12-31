//! Measure system-wide Linux PSI stalls over a single observation window.

use std::path::Path;
use std::time::{Duration, Instant};

use anyhow::{ensure, Result};
use serde_json::{json, Value};

struct Reading {
    at: Instant,
    some: u64,
    full: Option<u64>,
}

// Kernel averages span the preceding 10, 60 or 300 seconds. Only the
// cumulative microsecond counter can isolate the requested window.
fn total(text: &str, kind: &str) -> Option<u64> {
    let mut rows = text.lines().filter_map(|line| {
        let mut fields = line.split_ascii_whitespace();
        (fields.next()? == kind).then_some(fields)
    });
    let mut values = rows
        .next()?
        .filter_map(|field| field.strip_prefix("total="));
    let value = values.next()?.parse().ok()?;
    (rows.next().is_none() && values.next().is_none()).then_some(value)
}

fn parse(text: &str, resource: &str) -> Option<Reading> {
    Some(Reading {
        at: Instant::now(),
        some: total(text, "some")?,
        // System CPU full is undefined, even on kernels printing a zero row.
        full: if resource == "cpu" {
            None
        } else {
            total(text, "full")
        },
    })
}

fn delta(start: Reading, end: Reading) -> Option<Value> {
    let some = end.some.checked_sub(start.some)?;
    let full = end.full.zip(start.full).and_then(|(b, a)| b.checked_sub(a));
    Some(json!({
        "elapsed_us": end.at.duration_since(start.at).as_micros(),
        "some_us": some,
        "full_us": full,
    }))
}

/// Sample all resources around one wait. The reads are sequential, so each
/// resource has its own elapsed time. Fail only when no pair is usable.
pub(super) fn sample(interval_ms: u32) -> Result<Value> {
    let root = Path::new("/proc/pressure");
    sample_with(
        interval_ms,
        |name| {
            let text = std::fs::read_to_string(root.join(name)).ok()?;
            parse(&text, name)
        },
        std::thread::sleep,
    )
}

fn sample_with(
    interval_ms: u32,
    mut read_one: impl FnMut(&str) -> Option<Reading>,
    wait: impl FnOnce(Duration),
) -> Result<Value> {
    let resources = ["cpu", "memory", "io"];
    let first = resources.map(&mut read_one);
    ensure!(
        first.iter().any(Option::is_some),
        "no readable system PSI counters in /proc/pressure"
    );
    wait(Duration::from_millis(u64::from(interval_ms)));

    let mut body = json!({"scope": "system", "interval_ms": interval_ms});
    let mut available = false;
    for (name, start) in resources.into_iter().zip(first) {
        let reading = start.and_then(|before| delta(before, read_one(name)?));
        available |= reading.is_some();
        body[name] = reading.unwrap_or(Value::Null);
    }
    ensure!(
        available,
        "no usable system PSI counter pairs in /proc/pressure"
    );
    Ok(body)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_cumulative_counters_without_using_averages_or_cpu_full() {
        let rows = "some avg10=4.20 total=9007199254740993 avg60=3.10\nfull total=0\n";
        let cpu = parse(rows, "cpu").unwrap();
        assert_eq!(cpu.some, 9_007_199_254_740_993);
        assert_eq!(cpu.full, None);
        assert_eq!(parse(rows, "io").unwrap().full, Some(0));
        assert_eq!(parse("some total=2", "cpu").unwrap().some, 2);
        for invalid in [
            "some avg10=1.04",
            "some total=-1",
            "some total=18446744073709551616",
            "some total=1 total=2",
            "some total=1\nsome total=2",
            "full total=3",
        ] {
            assert!(parse(invalid, "io").is_none(), "{invalid}");
        }
    }

    #[test]
    fn one_wait_keeps_measured_zero_and_individual_elapsed_times() {
        let start = Instant::now();
        let reading = |us, some, full| {
            Some(Reading {
                at: start + Duration::from_micros(us),
                some,
                full,
            })
        };
        let mut samples = [
            reading(0, 90, None),
            reading(8, 15, Some(6)),
            reading(19, 13, Some(8)),
            reading(1100, 90, None),
            reading(1120, 37, Some(14)),
            reading(1150, 12, Some(7)),
        ]
        .into_iter();
        let mut waits = Vec::new();
        let report = sample_with(1, |_| samples.next().unwrap(), |d| waits.push(d)).unwrap();
        assert_eq!(waits, [Duration::from_millis(1)]);
        assert_eq!(
            report,
            json!({
                "scope": "system", "interval_ms": 1,
                "cpu": {"elapsed_us": 1100, "some_us": 0, "full_us": null},
                "memory": {"elapsed_us": 1112, "some_us": 22, "full_us": 8},
                "io": null,
            })
        );
    }

    #[test]
    fn unavailable_or_decreasing_full_does_not_erase_some() {
        for end in [
            "some total=10",
            "some total=10\nfull total=1",
            "some total=10\nfull total=?",
        ] {
            let a = parse("some total=5\nfull total=2", "memory").unwrap();
            let b = parse(end, "memory").unwrap();
            let result = delta(a, b).unwrap();
            assert_eq!(result["some_us"], 5);
            assert!(result["full_us"].is_null());
        }
    }

    #[test]
    fn no_usable_pairs_is_an_error() {
        assert!(sample_with(1, |_| None, |_| panic!("no counters to wait for")).is_err());
        let mut reads = 0;
        let result = sample_with(
            1,
            |name| {
                reads += 1;
                if reads <= 3 {
                    parse("some total=2", name)
                } else {
                    None
                }
            },
            |_| {},
        );
        assert!(result.is_err());
    }
}
