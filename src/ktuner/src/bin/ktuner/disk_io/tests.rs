// SPDX-License-Identifier: Apache-2.0
use super::*;

const BASE: &str = "8 0 sda 10 2 100 3 40 4 200 5 8 7 9";
const END: &str = "8 0 sda 15 3 1124 8 42 6 2248 7 0 9 10 0 0 0 0 0 0";
const IDLE: &str = "259 2 nvme0n1p2 0 0 0 0 0 0 0 0 0 0 0";

fn report(first: &str, last: &str, ms: u64) -> Result<Value> {
    with_identity(first, last, ms, |_| Ok(Identity::default()))
}

fn with_identity(
    first: &str,
    last: &str,
    ms: u64,
    identify: impl FnMut(&str) -> Result<Identity>,
) -> Result<Value> {
    let now = Instant::now();
    let mut input = [
        (now, format!("{first}\n{IDLE}\n").into_bytes()),
        (
            now + Duration::from_millis(ms),
            format!("{IDLE}\n{last}\n").into_bytes(),
        ),
    ]
    .into_iter();
    observe(
        &["nvme0n1p2".into(), "sda".into(), "nvme0n1p2".into()],
        || input.next().context("unexpected sample"),
        identify,
        || {},
    )
}

#[test]
fn joins_by_device_and_uses_elapsed_time_and_kernel_sectors() {
    let result = report(BASE, END, 250).unwrap();
    assert_eq!(result["elapsed_ms"], 250.0);
    let rows = result["devices"].as_array().unwrap();
    assert_eq!(rows.len(), 2);
    assert_eq!(rows[0]["device"], "nvme0n1p2");
    assert_eq!(rows[0]["read_iops"], 0.0);
    assert_eq!(rows[0]["write_mib_per_sec"], 0.0);
    assert_eq!(
        rows[1],
        json!({
            "device": "sda", "reads": 5, "writes": 2,
            "sectors_read": 1024, "sectors_written": 2048,
            "read_iops": 20.0, "write_iops": 8.0,
            "read_mib_per_sec": 2.0, "write_mib_per_sec": 4.0
        })
    );
}

#[test]
fn rejects_incomplete_or_inconsistent_samples() {
    for bad in [
        String::new(),
        format!("{END}\n{END}"),
        END.replace("8 0 sda", "8 1 sda"),
        END.replace("8 0 sda", "9 0 sda"),
        END.replace("1124", "unknown"),
        "8 0 sda 8 1 1 4".into(),
        END.replace("15 ", "9 "),
        END.replace("1124", "99"),
        END.replace("42 ", "39 "),
        END.replace("2248", "199"),
    ] {
        let err = report(BASE, &bad, 500).unwrap_err();
        assert!(err.to_string().contains("sda"), "{err}");
    }
    assert!(report(BASE, END, 0).is_err());
}

#[test]
fn subtracts_large_counters_before_converting_to_rates() {
    let first = BASE.replace("100", "18446744073709551614");
    let last = BASE.replace("100", "18446744073709551615");
    let row = &report(&first, &last, 1000).unwrap()["devices"][1];
    assert_eq!(row["sectors_read"], 1);
    assert_eq!(row["read_mib_per_sec"], 1.0 / 2048.0);
}

#[test]
fn missing_first_sample_fails_before_waiting() {
    let error = observe(
        &["sdb".into(), "sda".into()],
        || Ok((Instant::now(), vec![])),
        |_| Ok(Identity::default()),
        || panic!("waited for a missing device"),
    )
    .unwrap_err();
    assert!(error.to_string().contains("sdb"));
}

#[test]
fn rejects_reused_device_numbers_even_if_all_counters_increase() {
    for (before, after) in [
        (Some(1), Some(2)),
        (Some(1), None),
        (None, Some(2)),
        (Some(2), Some(2)),
    ] {
        let mut sequences = [before, after].into_iter();
        let result = with_identity(BASE, END, 500, |name| {
            let sequence = if name == "sda" {
                sequences.next().context("unexpected sequence read")?
            } else {
                Some(42)
            };
            Ok(Identity {
                sequence,
                partition: None,
                accounting: None,
            })
        });
        if before == after {
            assert_eq!(result.unwrap()["devices"][1]["reads"], 5);
        } else {
            assert!(result
                .unwrap_err()
                .to_string()
                .contains("disk sequence changed for sda"));
        }
    }
}

#[test]
fn requires_a_single_device_name_before_looking_up_identity() {
    for name in ["", ".", "..", "/dev/sda", "sda/", "sda/other"] {
        assert!(identity(name).is_err(), "{name}");
    }
}

#[test]
fn rejects_recreated_partitions_even_with_the_same_disk_sequence() {
    let first = (8, 100);
    let other = (8, 101);
    for (before, after) in [
        (Some(first), Some(other)),
        (Some(first), Some((9, 100))),
        (Some(first), None),
        (None, Some(other)),
        (Some(first), Some(first)),
    ] {
        let mut markers = [before, after].into_iter();
        let result = with_identity(BASE, END, 500, |name| {
            let partition = if name == "sda" {
                markers.next().context("unexpected identity read")?
            } else {
                None
            };
            Ok(Identity {
                sequence: Some(9),
                partition,
                accounting: None,
            })
        });
        if before == after {
            assert_eq!(result.unwrap()["devices"][1]["reads"], 5);
        } else {
            assert!(result
                .unwrap_err()
                .to_string()
                .contains("partition changed for sda"));
        }
    }
}

#[test]
fn distinguishes_disabled_statistics_from_idle_devices() {
    for (before, after, error) in [
        (Some(false), Some(true), "disabled"),
        (Some(true), Some(false), "disabled"),
        (Some(false), Some(false), "disabled"),
        (Some(true), None, "availability changed"),
        (None, Some(true), "availability changed"),
        (Some(true), Some(true), ""),
        (None, None, ""),
    ] {
        let mut flags = [before, after].into_iter();
        let result = with_identity(BASE, BASE, 500, |name| {
            let accounting = if name == "sda" {
                flags.next().context("unexpected queue read")?
            } else {
                Some(true)
            };
            Ok(Identity {
                accounting,
                ..Identity::default()
            })
        });
        if error.is_empty() {
            assert_eq!(result.unwrap()["devices"][1]["writes"], 0);
        } else {
            assert!(result
                .unwrap_err()
                .to_string()
                .contains(&format!("{error} for sda")));
        }
    }
}
