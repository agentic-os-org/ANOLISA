//! Bounded verification of a suspected log rewrite without opening the file.

use std::os::unix::fs::MetadataExt;
use std::path::PathBuf;
use std::time::{Duration, Instant};

use anyhow::{Context, Result, ensure};
use structopt::StructOpt;

/// Sample metadata only. Short truncations can occur between observations.
#[derive(Debug, StructOpt)]
pub struct CheckWrites {
    /// Existing regular file to observe (symlinks are rejected)
    #[structopt(parse(from_os_str))]
    file: PathBuf,
    /// Observation duration in seconds (1 to 60)
    #[structopt(long, default_value = "15")]
    seconds: u64,
}

#[derive(Default)]
struct Refills {
    previous: u64,
    truncated_from: Option<u64>,
    cycles: u64,
}

impl Refills {
    fn observe(&mut self, size: u64) {
        if size == 0 && self.previous > 0 {
            self.truncated_from = Some(self.previous);
        } else if let Some(before) = self.truncated_from
            && size >= before - before / 10
        {
            self.cycles += 1;
            self.truncated_from = None;
        }
        self.previous = size;
    }
}

impl CheckWrites {
    /// Stop on rotation so evidence from different files is never combined.
    pub fn execute(self) -> Result<()> {
        ensure!(
            (1..=60).contains(&self.seconds),
            "--seconds must be 1 to 60"
        );
        let metadata = || {
            self.file
                .symlink_metadata()
                .with_context(|| format!("cannot stat {}", self.file.display()))
        };
        let initial = metadata()?;
        ensure!(initial.is_file(), "expected a regular file");
        let start = Instant::now();
        let mut refills = Refills::default();
        refills.observe(initial.len());
        let mut samples = 1;
        while start.elapsed() < Duration::from_secs(self.seconds) {
            std::thread::sleep(Duration::from_millis(5));
            let current = metadata()?;
            ensure!(
                current.is_file()
                    && current.dev() == initial.dev()
                    && current.ino() == initial.ino(),
                "file replaced during observation"
            );
            refills.observe(current.len());
            samples += 1;
        }
        println!(
            "{}",
            serde_json::json!({
                "samples": samples, "elapsed_ms": start.elapsed().as_millis(),
                "initial_bytes": initial.len(), "final_bytes": refills.previous,
                "observed_refills": refills.cycles,
                "repeated_refills": refills.cycles >= 3
            })
        );
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::Refills;

    #[test]
    fn counts_completed_refills_once_and_ignores_appends() {
        let mut refills = Refills::default();
        for size in [100, 200, 300, 0, 0, 10, 269] {
            refills.observe(size);
        }
        assert_eq!(refills.cycles, 0);
        for size in [270, 300, 310, 0, 320, 0, 330, 0] {
            refills.observe(size);
        }
        assert_eq!(refills.cycles, 3);
    }
}
