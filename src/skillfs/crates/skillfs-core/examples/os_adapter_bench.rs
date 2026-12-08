//! Measure uncached conversion of a sorted SKILL.md corpus with built-in rules.
//! Run from src/skillfs with:
//! `cargo run --release -p skillfs-core --example os_adapter_bench -- ../os-skills`
//!
//! Loading, file I/O, and output hashing are outside the timed region. Each
//! target uses three warmups and five samples of twenty corpus passes. The
//! length-prefixed output digest permits comparison across implementations.

use std::hint::black_box;
use std::path::Path;
use std::time::Instant;

use sha2::{Digest, Sha256};
use skillfs_core::os_adapter::{OsAdapterStage, TargetSelector};
use skillfs_core::transform::TransformStage;

fn collect(root: &Path, inputs: &mut Vec<String>) -> std::io::Result<()> {
    let mut entries = std::fs::read_dir(root)?.collect::<Result<Vec<_>, _>>()?;
    entries.sort_by_key(|entry| entry.file_name());
    for entry in entries {
        if entry.file_type()?.is_dir() {
            collect(&entry.path(), inputs)?;
        } else if entry.file_name() == "SKILL.md" && entry.file_type()?.is_file() {
            inputs.push(std::fs::read_to_string(entry.path())?);
        }
    }
    Ok(())
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let source = std::env::args()
        .nth(1)
        .ok_or("supply os-skills source directory")?;
    let mut inputs = Vec::new();
    collect(Path::new(&source), &mut inputs)?;
    if inputs.is_empty() {
        return Err("no SKILL.md documents found".into());
    }
    println!(
        "documents={} bytes={}",
        inputs.len(),
        inputs.iter().map(String::len).sum::<usize>()
    );
    for target in [TargetSelector::Ubuntu, TargetSelector::Alinux] {
        let stage = OsAdapterStage::load_default(target)?;
        let run = || {
            for input in &inputs {
                black_box(stage.apply(black_box(input)));
            }
        };
        for _ in 0..3 {
            run();
        }
        let mut samples = Vec::new();
        for _ in 0..5 {
            let start = Instant::now();
            for _ in 0..20 {
                run();
            }
            samples.push(start.elapsed().as_secs_f64() * 1000.0 / 20.0);
        }
        samples.sort_by(f64::total_cmp);
        let mut digest = Sha256::new();
        for input in &inputs {
            let output = stage.apply(input);
            digest.update((output.len() as u64).to_le_bytes());
            digest.update(output.as_bytes());
        }
        println!(
            "target={target:?} median_ms={:.3} samples_ms={samples:.3?} sha256={:x}",
            samples[2],
            digest.finalize()
        );
    }
    Ok(())
}
