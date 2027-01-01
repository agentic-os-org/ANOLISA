// SPDX-License-Identifier: Apache-2.0
//! Compare saved benchmark measurements without probing the current host.

use anyhow::{ensure, Context, Result};
use clap::ValueEnum;
use ktuner_engine::{bench::Metric, tuner::DEGRADATION_THRESHOLD};
use serde::{de::IgnoredAny, Deserialize};
use serde_json::{json, Value};
use std::fs::File;
use std::io::BufReader;
use std::path::Path;

// Require named fields even if a positional array happens to have
// the right length. Extra report metadata does not affect the verdict.
#[derive(Deserialize)]
struct Report {
    benchmarks: Vec<Sample>,
    #[serde(flatten)]
    _metadata: IgnoredAny,
}

#[derive(Deserialize)]
struct Sample {
    metric: String,
    unit: String,
    value: Box<serde_json::value::RawValue>,
    #[serde(flatten)]
    _metadata: IgnoredAny,
}

fn read_samples(path: &Path) -> Result<Vec<(Metric, f64)>> {
    let report: Report = serde_json::from_reader(BufReader::new(File::open(path)?))?;
    ensure!(!report.benchmarks.is_empty(), "empty benchmark report");
    let mut samples = Vec::new();
    for row in report.benchmarks {
        let id = row.metric;
        // Parse the JSON number with the same precision as the saved f64
        // without changing how other commands deserialize their reports.
        let value = row
            .value
            .get()
            .parse::<f64>()
            .with_context(|| format!("invalid reading for {id}"))?;
        let metric = Metric::from_str(&id, false).map_err(anyhow::Error::msg)?;
        ensure!(
            !samples.iter().any(|&(m, _)| m == metric),
            "duplicate metric {id}"
        );
        ensure!(
            row.unit == metric.unit(),
            "expected {} for {id}, got {}",
            metric.unit(),
            row.unit
        );
        ensure!(
            value.is_finite() && value > 0.0,
            "expected a positive reading for {id}"
        );
        samples.push((metric, value));
    }
    Ok(samples)
}

// Compute a percentage from the decimal readings printed by bench.
// Subtracting binary floats first can put 1.0 -> 1.1 above 10%, and
// rounding near 10% would hide the first readings beyond the limit.
fn percent_change(old: f64, new: f64) -> Result<f64> {
    let decimal = |value: f64| -> Result<(i128, i32)> {
        let text = serde_json::to_string(&value)?;
        let (mantissa, exponent) = text.split_once('e').unwrap_or((&text, "0"));
        let places = mantissa.split_once('.').map_or(0, |(_, part)| part.len());
        let digits = mantissa.replace('.', "").parse::<i128>()?;
        Ok((digits, exponent.parse::<i32>()? - places as i32))
    };
    let (mut a, x) = decimal(old)?;
    let (mut b, y) = decimal(new)?;
    // At most 17 significant digits plus 18 places of alignment and
    // two for percent fit in i128. Wider gaps are far from the threshold.
    if x.abs_diff(y) > 18 {
        return Ok((new - old) / old * 100.0);
    }
    let scale = x.min(y);
    a *= 10_i128.pow(x.abs_diff(scale));
    b *= 10_i128.pow(y.abs_diff(scale));
    let delta = (b - a) * 100;
    let whole = (delta / a) as f64;
    let remainder = delta % a;
    let percent = whole + remainder as f64 / a as f64;
    // Retain the strict verdict even when the excess itself is less
    // than half a float step at the threshold.
    if whole.abs() == DEGRADATION_THRESHOLD && remainder != 0 && percent == whole {
        return Ok(whole.abs().next_up().copysign(whole));
    }
    Ok(percent)
}

/// Compare a complete pair in baseline order, returning a JSON body and CLI exit code.
///
/// # Errors
/// Reject invalid readings or differing metric sets before rendering any rows.
pub(super) fn compare(before: &Path, after: &Path) -> Result<(Value, i32)> {
    let load = |path: &Path| {
        read_samples(path)
            .with_context(|| format!("cannot read benchmark report {}", path.display()))
    };
    let baseline = load(before)?;
    let mut current = load(after)?;
    let mut comparisons = Vec::with_capacity(baseline.len());
    let mut regression = false;
    for (metric, old) in baseline {
        let pos = current
            .iter()
            .position(|&(m, _)| m == metric)
            .with_context(|| format!("missing metric {} in {}", json!(metric), after.display()))?;
        let new = current.swap_remove(pos).1;
        let change = percent_change(old, new)?;
        ensure!(
            change.is_finite(),
            "percentage change out of range for {}",
            json!(metric)
        );
        let degraded = match metric {
            Metric::MemoryBandwidth | Metric::IoThroughput => change < -DEGRADATION_THRESHOLD,
            Metric::Syscall
            | Metric::ContextSwitch
            | Metric::MemoryLatency
            | Metric::IoLatency
            | Metric::NetworkLatency => change > DEGRADATION_THRESHOLD,
        };
        regression |= degraded;
        comparisons.push(json!({
            "metric": metric, "unit": metric.unit(), "before": old, "after": new,
            "change_percent": change, "degraded": degraded,
        }));
    }
    if let Some((extra, _)) = current.first() {
        anyhow::bail!("unexpected metric {} in {}", json!(extra), after.display());
    }
    Ok((
        json!({"threshold_percent":DEGRADATION_THRESHOLD, "comparisons":comparisons}),
        i32::from(regression),
    ))
}
