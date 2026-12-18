//! Resident telemetry worker.
//!
//! `anolisa telemetry upload --loop` lives for the whole lifetime of a clean
//! container, so its steady-state RSS is dominated by the code pages faulted
//! at startup. Linking the full CLI (clap command tree, install/update
//! machinery, archive and repo-metadata decoders) costs megabytes of resident
//! text the loop never executes. This binary links only the telemetry core and
//! exposes the two service verbs directly as top-level commands, so the unit
//! and the lazy-spawn path invoke it with bare `init` / `upload --loop`
//! argument shapes.
//!
//! Installs that do not ship this binary keep working: the unit writer and the
//! lazy-spawn path fall back to the `anolisa` CLI, which routes the same verbs
//! through its (hidden) `telemetry` subcommand.

use std::process::ExitCode;

use anolisa_core::{RegistrationManager, TelemetryChannel, Uploader, require_root};

/// Command-line shapes this worker accepts: the service verbs the unit and
/// lazy-spawn path invoke. They are internal service commands, not part of
/// the user-facing CLI surface, so the worker keeps them bare.
const USAGE: &str = "usage: anolisa-telemetry <init | upload [--loop]>";

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("error: {error}");
            ExitCode::from(1)
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
enum WorkerCommand {
    Init,
    Upload { loop_flag: bool },
    Help,
}

fn run() -> Result<(), String> {
    let raw: Vec<String> = std::env::args().skip(1).collect();
    match parse_args(&raw)? {
        WorkerCommand::Init => init(),
        WorkerCommand::Upload { loop_flag } => upload(loop_flag),
        // `--help` is a request, not a usage error: print to stdout and
        // exit successfully, matching standard CLI conventions.
        WorkerCommand::Help => {
            println!("{USAGE}");
            Ok(())
        }
    }
}

fn parse_args(raw: &[String]) -> Result<WorkerCommand, String> {
    match raw.first().map(String::as_str) {
        Some("init") if raw.len() == 1 => Ok(WorkerCommand::Init),
        Some("upload") if raw.len() == 1 => Ok(WorkerCommand::Upload { loop_flag: false }),
        Some("upload") if raw.len() == 2 && raw[1] == "--loop" => {
            Ok(WorkerCommand::Upload { loop_flag: true })
        }
        Some("--help") | Some("-h") if raw.len() == 1 => Ok(WorkerCommand::Help),
        _ => Err(USAGE.to_string()),
    }
}

/// Boot-time ops-channel self-heal, matching `anolisa telemetry init`.
fn init() -> Result<(), String> {
    require_root().map_err(|error| error.to_string())?;
    let linked = RegistrationManager::new().read_link_id().is_some();
    TelemetryChannel::new()
        .ensure_ops_channel(linked)
        .map_err(|error| error.to_string())
}

/// Run one upload round or the resident loop, matching
/// `anolisa telemetry upload [--loop]`.
fn upload(loop_flag: bool) -> Result<(), String> {
    let uploader = Uploader::default();
    let result = if loop_flag {
        uploader.run_loop()
    } else {
        uploader.run_once()
    };
    result.map_err(|error| error.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_service_and_bare_command_forms() {
        for (words, expected) in [
            (vec!["init"], WorkerCommand::Init),
            (vec!["upload"], WorkerCommand::Upload { loop_flag: false }),
            (
                vec!["upload", "--loop"],
                WorkerCommand::Upload { loop_flag: true },
            ),
            (vec!["--help"], WorkerCommand::Help),
            (vec!["-h"], WorkerCommand::Help),
        ] {
            let args: Vec<String> = words.iter().map(|word| word.to_string()).collect();
            assert_eq!(parse_args(&args).unwrap(), expected);
        }
    }

    #[test]
    fn rejects_unsupported_commands_without_telemetry_effects() {
        for words in [
            vec![],
            vec!["telemetry"],
            vec!["telemetry", "init"],
            vec!["telemetry", "upload", "--loop"],
            vec!["enable"],
            vec!["init", "--loop"],
            vec!["upload", "--bad"],
            vec!["--help", "upload"],
        ] {
            let args: Vec<String> = words.iter().map(|word| word.to_string()).collect();
            assert_eq!(parse_args(&args).unwrap_err(), USAGE);
        }
    }
}
