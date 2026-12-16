//! Request a cooperative change; only the application can confirm native readiness.

use super::{Arguments, Exit, Result};
use aw_service::{
    launch_service::config_revision, Operation, ProcessIdentity, SdkControl, SdkIntent,
    SDK_CONTROL_VERSION,
};
use serde_json::json;
use std::{
    path::Path,
    thread,
    time::{Duration, Instant},
};

fn discovery_expired(error: &aw_service::Error) -> bool {
    use std::io::ErrorKind;
    match error {
        aw_service::Error::Rejected(code) => {
            matches!(code.as_str(), "deadline_range" | "deadline_exceeded")
        }
        aw_service::Error::Io(io) => {
            matches!(io.kind(), ErrorKind::TimedOut | ErrorKind::UnexpectedEof)
        }
        _ => false,
    }
}

pub(super) fn run(args: &Arguments) -> Result<Exit> {
    args.check(
        &[
            "--action",
            "--config",
            "--binding",
            "--socket",
            "--application",
            "--sdk-pid",
            "--timeout-ms",
        ],
        false,
    )?;
    let timeout: u64 = args
        .flags
        .get("--timeout-ms")
        .map(String::as_str)
        .unwrap_or("5000")
        .parse()?;
    if !(100..=30000).contains(&timeout) {
        return Err("SDK control timeout must be 100..30000 ms".into());
    }
    super::run::install_signals()?;
    let deadline = Instant::now() + Duration::from_millis(timeout);
    let process = args
        .flags
        .get("--sdk-pid")
        .map(|pid| -> Result<ProcessIdentity> { Ok(ProcessIdentity::read(pid.parse()?)?) })
        .transpose()?;
    let service;
    let client = if process.is_some() && !args.flags.contains_key("--socket") {
        let config = Path::new(args.required("--config")?);
        let raw = super::read_file(config, aw_config::MAX_DOCUMENT_BYTES)?;
        // Preserve legacy mismatch reporting before validating edited input.
        let short = aw_config::parse_value(&raw)
            .ok()
            .is_some_and(|value| value["apiVersion"] == "aw/v1alpha2");
        let bytes = if short {
            crate::configuration::load(config, args.flags.get("--binding").map(Path::new))?.bytes
        } else {
            raw
        };
        service = super::connection::connect_or_start(
            config,
            &bytes,
            deadline,
            || {
                Ok(aw_service::launch_service::ensure_service_cancellable(
                    &bytes,
                    &std::env::current_exe()?,
                    deadline,
                    &super::run::CANCELLED,
                )?)
            },
            |client| {
                if client.identity().config_revision != config_revision(&bytes) {
                    return Err("service configuration does not match the supplied file; use aw update for active instances or stop the service before attaching the edited configuration".into());
                }
                Ok(())
            },
        )?;
        service.parts().0
    } else {
        &super::connect_service(args, deadline)?
    };
    let call = |command| {
        client.call_cancellable(
            Operation::SdkControl { command },
            deadline,
            &super::run::CANCELLED,
        )
    };
    let status = client.call_cancellable(Operation::Status, deadline, &super::run::CANCELLED)?;
    if status["sdk_control_protocol"] != SDK_CONTROL_VERSION {
        return Err("sdk_control_unsupported".into());
    }
    let action = args.required("--action")?;
    if action == "list" {
        println!("{}", call(SdkControl::List)?);
        return Ok(Exit::Code(0));
    }
    let intent = match action {
        "attach" => SdkIntent::Attach,
        "detach" => SdkIntent::Detach,
        _ => return Err("unsupported SDK control action".into()),
    };
    let application_id = if let Some(process) = &process {
        loop {
            if Instant::now() >= deadline {
                return Err("sdk_control_application_not_found".into());
            }
            process.check()?;
            // The server may close an expired discovery RPC before writing a reply.
            let listing = match call(SdkControl::List) {
                Err(error) if Instant::now() >= deadline && discovery_expired(&error) => {
                    return Err("sdk_control_application_not_found".into());
                }
                result => result?,
            };
            let matches = listing["applications"]
                .as_array()
                .ok_or("sdk_control_invalid_list")?
                .iter()
                .filter(|app| app["process"] == process.metadata())
                .collect::<Vec<_>>();
            if matches.len() > 1 {
                return Err("sdk_control_ambiguous_process".into());
            }
            if let Some(app) = matches.first() {
                break app["application_id"]
                    .as_str()
                    .ok_or("sdk_control_invalid_application")?
                    .to_owned();
            }
            thread::sleep(
                Duration::from_millis(25).min(deadline.saturating_duration_since(Instant::now())),
            );
        }
    } else {
        args.required("--application")?.to_owned()
    };
    let request_id = std::fs::read_to_string("/proc/sys/kernel/random/uuid")?
        .trim()
        .to_owned();
    let mut result = call(SdkControl::Request {
        application_id: application_id.clone(),
        request_id: request_id.clone(),
        intent,
        timeout_ms: timeout,
    })?;
    while result["state"] == "pending" && Instant::now() < deadline {
        if let Some(process) = &process {
            process.check()?;
        }
        thread::sleep(
            Duration::from_millis(50).min(deadline.saturating_duration_since(Instant::now())),
        );
        if Instant::now() >= deadline {
            break;
        }
        result = call(SdkControl::Query {
            application_id: application_id.clone(),
            request_id: request_id.clone(),
        })?;
    }
    if result["state"] == "pending" {
        result["error"] = json!("sdk_control_acknowledgement_timeout");
    }
    let success = result["state"] == "completed";
    println!(
        "{}",
        json!({"application_id":application_id,"result":result})
    );
    Ok(Exit::Code(if success { 0 } else { 1 }))
}
