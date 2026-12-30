//! CLI arguments for launching a program with Landlock.

use std::ffi::OsString;
use std::fs::File;
use std::io::{self, Write as _};
use std::path::PathBuf;

use asc_landlock::{Decision, Launch, Mode, Report};
use clap::Args;
use rustix::event::{PollFd, PollFlags, poll};

/// Launch parameters for a static file access policy.
#[derive(Debug, Args)]
pub struct LandlockRun {
    /// Install the supported filesystem rights and verify filesystem operations.
    #[arg(long, conflicts_with_all = ["policy", "command", "check", "best_effort", "status_fd"])]
    probe: bool,
    /// A file path, inline Cedar policy text or an inline Cedar source envelope.
    ///
    /// Unprojectable file restrictions and execution statements block launch by default.
    #[arg(long, required_unless_present = "probe")]
    policy: Option<PathBuf>,
    /// Allow and report incomplete Cedar projection or older Landlock ABIs.
    ///
    /// Broad read grants can remain active despite a descendant deny. Conflicting
    /// write or approval rules still withhold the affected grants when possible.
    /// ABI 1 and 2 cannot restrict file truncation.
    #[arg(long)]
    best_effort: bool,
    /// Rehearse rule installation and print a JSON report without executing the command.
    #[arg(long)]
    check: bool,
    /// Write newline-delimited launch reports to an inherited pipe's write FD.
    #[arg(long, conflicts_with = "check", value_name = "FD")]
    status_fd: Option<u32>,
    /// Executable name or path, followed by its arguments.
    #[arg(trailing_var_arg = true, required_unless_present = "probe", num_args = 1..)]
    command: Vec<OsString>,
}

impl LandlockRun {
    /// Probes the kernel, checks the selected policy, or launches the command.
    ///
    /// # Errors
    /// Returns an error on launch or reporting failures. A failed probe or check
    /// prints its report and returns a nonzero exit code.
    pub fn run(&self) -> io::Result<u8> {
        if self.probe {
            let report = asc_landlock::probe();
            write_report(io::stdout().lock(), &report)?;
            return Ok(u8::from(!report.succeeded()));
        }
        let policy_path = self
            .policy
            .as_deref()
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "missing policy"))?;
        let (program, args) = self
            .command
            .split_first()
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "missing command"))?;
        let launch = Launch {
            policy_path,
            program,
            args,
            mode: if self.best_effort {
                Mode::BestEffort
            } else {
                Mode::Strict
            },
        };
        if self.check {
            let report = launch.check();
            write_report(io::stdout().lock(), &report)?;
            return Ok(u8::from(report.decision == Decision::Reject));
        }
        let status_pipe = self
            .status_fd
            .map(asc_landlock::open_status_pipe)
            .transpose()
            .map_err(io::Error::other)?;
        let mut failure = None;
        launch
            .exec(|report| {
                if let Some(pipe) = &status_pipe {
                    write_status_report(pipe, report)?;
                }
                failure = report.error.as_ref().map(|error| error.message.clone());
                Ok(())
            })
            .map(|never| match never {})
            .map_err(|error| io::Error::other(failure.unwrap_or_else(|| error.to_string())))
    }
}

fn write_report(mut out: impl io::Write, report: &impl serde::Serialize) -> io::Result<()> {
    serde_json::to_writer(&mut out, report).map_err(io::Error::other)?;
    writeln!(out)
}

fn write_status_report(mut pipe: &File, report: &Report) -> io::Result<()> {
    let mut record = Vec::new();
    write_report(&mut record, report)?;
    let mut pending = record.as_slice();
    while !pending.is_empty() {
        match pipe.write(pending) {
            Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
            Ok(written) => pending = &pending[written..],
            Err(error) if error.kind() == io::ErrorKind::Interrupted => (),
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                // Drain the full report without changing O_NONBLOCK on the
                // supervisor's shared open file description.
                match poll(&mut [PollFd::new(pipe, PollFlags::OUT)], None) {
                    Ok(_) | Err(rustix::io::Errno::INTR) => (),
                    Err(error) => return Err(error.into()),
                }
            }
            Err(error) => return Err(error),
        }
    }
    Ok(())
}
