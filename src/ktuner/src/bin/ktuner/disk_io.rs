// SPDX-License-Identifier: Apache-2.0
//! Observe block traffic without issuing requests to the selected devices.

use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::time::{Duration, Instant};

#[derive(Debug)]
struct Counts {
    device: (u32, u32),
    reads: u64,
    sectors_read: u64,
    writes: u64,
    sectors_written: u64,
}

impl Counts {
    fn parse(major: &str, minor: &str, fields: &[&str]) -> Result<Self> {
        // Linux diskstats fields 1, 3, 5 and 7. Older partitions with
        // only four fields use a different layout. Discard and flush
        // statistics appended to the eleven common fields are optional.
        ensure!(fields.len() >= 11, "incomplete disk statistics");
        Ok(Self {
            device: (major.parse()?, minor.parse()?),
            reads: fields[0].parse()?,
            sectors_read: fields[2].parse()?,
            writes: fields[4].parse()?,
            sectors_written: fields[6].parse()?,
        })
    }

    fn rates(&self, old: &Self, device: &str, seconds: f64) -> Result<Value> {
        ensure!(
            self.device == old.device,
            "device number changed for {device}"
        );
        let delta = |end: u64, start| {
            end.checked_sub(start)
                .with_context(|| format!("disk counter decreased for {device}"))
        };
        let reads = delta(self.reads, old.reads)?;
        let writes = delta(self.writes, old.writes)?;
        let sectors_read = delta(self.sectors_read, old.sectors_read)?;
        let sectors_written = delta(self.sectors_written, old.sectors_written)?;
        // The kernel counts sectors in 512-byte units on all devices.
        let mib_per_sec = |sectors: u64| sectors as f64 / 2048.0 / seconds;
        Ok(json!({
            "device": device,
            "reads": reads,
            "writes": writes,
            "sectors_read": sectors_read,
            "sectors_written": sectors_written,
            "read_iops": reads as f64 / seconds,
            "write_iops": writes as f64 / seconds,
            "read_mib_per_sec": mib_per_sec(sectors_read),
            "write_mib_per_sec": mib_per_sec(sectors_written),
        }))
    }
}

fn snapshot<'a>(
    raw: &[u8],
    wanted: &HashSet<&'a str>,
    order: &[&str],
) -> Result<HashMap<&'a str, Counts>> {
    let mut rows = HashMap::new();
    for line in raw.split(|&b| b == b'\n') {
        let Ok(line) = std::str::from_utf8(line) else {
            continue;
        };
        let mut parts = line.split_ascii_whitespace();
        let (Some(major), Some(minor), Some(name)) = (parts.next(), parts.next(), parts.next())
        else {
            continue;
        };
        let Some(&device) = wanted.get(name) else {
            continue;
        };
        let counts = Counts::parse(major, minor, &parts.take(11).collect::<Vec<_>>())
            .with_context(|| format!("invalid disk statistics for {device}"))?;
        ensure!(
            rows.insert(device, counts).is_none(),
            "duplicate disk statistics for {device}"
        );
    }
    for name in order {
        ensure!(
            rows.contains_key(name),
            "missing disk statistics for {name}"
        );
    }
    Ok(rows)
}

fn read_stats() -> Result<(Instant, Vec<u8>)> {
    let start = Instant::now();
    let bytes = std::fs::read("/proc/diskstats").context("cannot read /proc/diskstats")?;
    Ok((start + start.elapsed() / 2, bytes))
}

#[derive(Default)]
struct Identity {
    sequence: Option<u64>,
    partition: Option<(u64, u64)>,
    accounting: Option<bool>,
}

// The class entry is a symlink. Resolve its parent through the kernel
// to find the containing disk's sequence for a partition.
fn identity(name: &str) -> Result<Identity> {
    use std::os::unix::fs::MetadataExt;

    ensure!(
        Path::new(name).file_name() == Some(name.as_ref()),
        "invalid device name {name}"
    );
    let mut path = Path::new("/sys/class/block").join(name);
    let unavailable = |e: &std::io::Error| {
        matches!(
            e.kind(),
            std::io::ErrorKind::NotFound | std::io::ErrorKind::PermissionDenied
        )
    };
    // Rereading a partition table can recreate a partition with the
    // same number and diskseq but fresh counters. Compare its sysfs
    // marker as well, even if the geometry still looks identical.
    let partition = match std::fs::metadata(path.join("partition")) {
        Ok(marker) => {
            path.push("..");
            Some((marker.dev(), marker.ino()))
        }
        Err(e) if unavailable(&e) => None,
        Err(e) => return Err(e).with_context(|| format!("cannot identify partition {name}")),
    };
    let sequence = match std::fs::read_to_string(path.join("diskseq")) {
        Ok(value) => Some(
            value
                .trim()
                .parse()
                .with_context(|| format!("invalid disk sequence for {name}"))?,
        ),
        Err(e) if unavailable(&e) => None,
        Err(e) => return Err(e).with_context(|| format!("cannot read disk sequence for {name}")),
    };
    // A partition shares its disk's queue. With statistics disabled,
    // counters can stay flat throughout a busy interval.
    let accounting = match std::fs::read_to_string(path.join("queue/iostats")) {
        Ok(value) => match value.trim() {
            "0" => Some(false),
            "1" => Some(true),
            _ => anyhow::bail!("invalid I/O statistics flag for {name}"),
        },
        Err(e) if unavailable(&e) => None,
        Err(e) => {
            return Err(e).with_context(|| format!("cannot read I/O statistics flag for {name}"))
        }
    };
    Ok(Identity {
        sequence,
        partition,
        accounting,
    })
}

fn observe(
    devices: &[String],
    mut read: impl FnMut() -> Result<(Instant, Vec<u8>)>,
    mut identify: impl FnMut(&str) -> Result<Identity>,
    wait: impl FnOnce(),
) -> Result<Value> {
    let mut wanted = HashSet::new();
    let order: Vec<_> = devices
        .iter()
        .map(String::as_str)
        .filter(|&d| wanted.insert(d))
        .collect();
    let mut checked = |name: &str| -> Result<Identity> {
        let state = identify(name)?;
        ensure!(
            state.accounting != Some(false),
            "I/O statistics disabled for {name}"
        );
        Ok(state)
    };
    let initial = order
        .iter()
        .map(|d| checked(d))
        .collect::<Result<Vec<_>>>()?;
    let (start, raw) = read()?;
    let before = snapshot(&raw, &wanted, &order)?;
    wait();
    let (end, raw) = read()?;
    let after = snapshot(&raw, &wanted, &order)?;
    let seconds = end.duration_since(start).as_secs_f64();
    ensure!(seconds > 0.0, "empty disk sampling interval");
    let rows = order
        .into_iter()
        .zip(initial)
        .map(|(d, previous)| {
            let current = checked(d)?;
            ensure!(
                current.accounting == previous.accounting,
                "I/O statistics availability changed for {d}"
            );
            ensure!(
                current.sequence == previous.sequence,
                "disk sequence changed for {d}"
            );
            ensure!(
                current.partition == previous.partition,
                "partition changed for {d}"
            );
            after[d].rates(&before[d], d, seconds)
        })
        .collect::<Result<Vec<_>>>()?;
    Ok(json!({"elapsed_ms": seconds * 1000.0, "devices": rows}))
}

/// Measure read and write rates over one shared interval.
///
/// # Errors
/// Returns an error if a requested device cannot be compared across samples.
pub(super) fn sample(devices: &[String], interval_ms: u64) -> Result<Value> {
    observe(devices, read_stats, identity, || {
        std::thread::sleep(Duration::from_millis(interval_ms))
    })
}

#[cfg(test)]
#[path = "disk_io/tests.rs"]
mod tests;
