//! Bounded callback transport dispatches only dialect mapping to native adapters.

use super::{
    adapter::{self, Adapter, HookBinding, HookOutput},
    Arguments, Exit, Result,
};
use aw_service::{Client, EventHandle, Operation};
use std::{
    io::Write,
    time::{Duration, Instant},
};

pub(super) fn close_operation(
    instance_id: String,
    event: &str,
    normalized: &serde_json::Value,
    missing_call: &'static str,
) -> Result<Operation> {
    let session_id = normalized["session_id"]
        .as_str()
        .ok_or("missing session")?
        .into();
    let operation = if event == "input.submit" {
        Operation::CloseInputEvent {
            instance_id,
            session_id,
            turn_id: normalized["turn_id"].as_str().ok_or("missing turn")?.into(),
        }
    } else {
        Operation::CloseHookEvent {
            instance_id,
            event: event.into(),
            session_id,
            call_id: normalized["tool"]["call_id"]
                .as_str()
                .ok_or(missing_call)?
                .into(),
        }
    };
    Ok(operation)
}

// The outer command must not turn a delivery failure into a neutral reply.
#[derive(Debug)]
pub(super) struct DeliveryError(pub(super) aw_adapter::Error);

impl std::fmt::Display for DeliveryError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        self.0.fmt(f)
    }
}

impl std::error::Error for DeliveryError {}

// Rejected native output and ordinary command failures use the active action.
// StepDelivery already handles optional timeouts. Other optional failures must propagate.
pub(super) fn can_report_failure(output: &serde_json::Value) -> bool {
    if output["kind"] == "native" {
        return output["status"] == "ok"
            || (output["status"] == "error" && output["assurance"] != "best_effort");
    }
    aw_adapter::callback::recoverable_provider_fault(output)
}

pub(super) fn failure_reply(adapter: &dyn Adapter, blocked: bool) -> HookOutput {
    let mut output = adapter.reply(blocked);
    output
        .stderr
        .extend_from_slice(b"AW step failed; query instance audit for metadata\n");
    output
}

pub(super) fn callback(args: &Arguments) -> Exit {
    let selected = args
        .required("--adapter")
        .and_then(|name| adapter::select(name).map_err(Into::into));
    let adapter = match selected {
        Ok(adapter) => adapter,
        Err(error) => {
            eprintln!("aw hook failed: {error}");
            return Exit::Code(1);
        }
    };
    match invoke(args, adapter) {
        Ok(exit) => exit,
        Err(error) => {
            eprintln!("aw hook failed: {error}");
            let event = args.flags.get("--event").map_or("", String::as_str);
            let dialect = args.flags.get("--adapter").map_or("", String::as_str);
            // Only the native bridge knows which tool selectors matched when
            // transport fails. A synthetic decision could deny an unrelated tool
            // or release an unchecked result.
            if error.is::<DeliveryError>()
                || aw_adapter::callback::propagate_failure(dialect, event)
                || args.flags.contains_key("--close-event")
                || args.flags.contains_key("--event-receipt")
                || args
                    .flags
                    .get("--on-error")
                    .is_some_and(|value| value == "withhold_result")
            {
                return Exit::Code(1);
            }
            let blocked = matches!(event, "input.submit" | "tool.before" | "security.violation")
                && args.flags.get("--on-error").is_some_and(|v| v == "block");
            match emit(adapter.reply(blocked)) {
                Ok(exit) => exit,
                Err(error) => {
                    eprintln!("aw hook response failed: {error}");
                    Exit::Code(1)
                }
            }
        }
    }
}

fn invoke(args: &Arguments, adapter: &dyn Adapter) -> Result<Exit> {
    if !args.flags.contains_key("--close-event")
        && args
            .flags
            .get("--step")
            .is_some_and(|step| step == aw_adapter::reload::DISPATCH)
    {
        return emit(super::dispatch::invoke(args, adapter)?);
    }
    args.check(
        &[
            "--adapter",
            "--binding",
            "--event",
            "--step",
            "--on-error",
            "--close-event",
            "--event-receipt",
        ],
        false,
    )?;
    let binding = HookBinding::read(args.required("--binding")?)?;
    let deadline = deadline(args, &binding)?;
    let input = read_input(deadline)?;
    invoke_bound(args, adapter, binding, input, deadline)
}

pub(super) fn deadline(args: &Arguments, binding: &HookBinding) -> Result<Instant> {
    deadline_at(args, binding, Instant::now())
}

pub(super) const TRANSPORT_ALLOWANCE: Duration = Duration::from_secs(2);

pub(super) fn deadline_at(
    args: &Arguments,
    binding: &HookBinding,
    started: Instant,
) -> Result<Instant> {
    let event = args.required("--event")?;
    let route = binding
        .events
        .get(event)
        .ok_or("event is absent from binding")?;
    budget_deadline(
        started,
        route.budget_ms,
        args.flags.contains_key("--close-event"),
    )
}

fn budget_deadline(started: Instant, budget_ms: u64, close: bool) -> Result<Instant> {
    if !(1..=55000).contains(&budget_ms) {
        return Err("invalid event budget".into());
    }
    let deadline =
        started + TRANSPORT_ALLOWANCE + Duration::from_millis(if close { 0 } else { budget_ms });
    if deadline <= Instant::now() {
        return Err("event transport deadline expired".into());
    }
    Ok(deadline)
}

// Resident SDK callers retain errors unless response adoption permits report recovery.
// The legacy hook command retains its configured native failure reply above.
pub(super) fn invoke_bound(
    args: &Arguments,
    adapter: &dyn Adapter,
    binding: HookBinding,
    input: Vec<u8>,
    deadline: Instant,
) -> Result<Exit> {
    let close = match args.flags.get("--close-event").map(String::as_str) {
        None => false,
        Some("true") if aw_adapter::callback::supports_event_close(args.required("--adapter")?) => {
            true
        }
        _ => return Err("unsupported event cleanup bridge".into()),
    };
    let receipt = match args.flags.get("--event-receipt").map(String::as_str) {
        None => false,
        Some("true") if binding.adapter == "claude-sdk" && !close => true,
        _ => return Err("unsupported event receipt bridge".into()),
    };
    let event = args.required("--event")?;
    let step = args.required("--step")?;
    let on_error = args.required("--on-error")?;

    if binding.adapter != args.required("--adapter")? {
        return Err("callback adapter does not match the binding".into());
    }
    let route = binding
        .events
        .get(event)
        .ok_or("event is absent from binding")?;
    if route.steps.get(step).map(String::as_str) != Some(on_error)
        || !(1..=55000).contains(&route.budget_ms)
    {
        return Err("step or budget does not match binding".into());
    }
    let (normalized, value, input) = aw_adapter::callback::normalize(
        adapter,
        &binding.adapter,
        &binding.native_context(),
        event,
        input,
        route.replacement_step.is_some(),
    )?;
    let client = Client::from_identity(&binding.socket, binding.binding.identity.clone());
    if close {
        let operation = close_operation(
            binding.binding.instance_id,
            event,
            &normalized,
            "missing call",
        )?;
        client.call(operation, deadline)?;
        return Ok(Exit::Code(0));
    }
    if step == adapter::OBSERVE_STEP {
        client.call(
            Operation::ObserveHookEvent {
                instance_id: binding.binding.instance_id,
                event: normalized,
                native_input: input,
            },
            deadline,
        )?;
        let mut output = adapter.reply(false);
        if receipt {
            output.stdout = br#"{"event_complete":true}"#.to_vec();
        }
        return emit(output);
    }
    let has_projection = normalized["tool"].get("result_projection").is_some();
    let handle: EventHandle = serde_json::from_value(client.call(
        Operation::OpenHookEvent {
            instance_id: binding.binding.instance_id.clone(),
            event: normalized,
            native_input: input,
        },
        deadline,
    )?)?;
    let invoked = client.call(
        Operation::InvokeStep {
            event_id: handle.event_id.clone(),
            instance_id: binding.binding.instance_id.clone(),
            step_id: step.into(),
            native_environment: Some(std::env::vars_os().collect()),
        },
        deadline,
    );
    let replayed = invoked
        .as_ref()
        .is_ok_and(|value| value["stop_replay"] == true);
    let mut complete =
        invoked.is_ok() && (replayed || handle.steps.last().map(String::as_str) == Some(step));
    let result: Result<HookOutput> = invoked.map_err(Into::into).and_then(|output| {
        let can_report = can_report_failure(&output);
        let replaces_result = route.replacement_step.as_deref() == Some(step);
        // InvokeStep confirmed selection. Apply the command's action before
        // the outer transport handler defers unknown results to the bridge.
        let native_command = output["kind"] == "native"
            && !replaces_result
            && matches!(on_error, "block" | "report")
            && !receipt
            && !args.flags.contains_key("--action"); // Scope invocations retain errors.
        aw_adapter::callback::StepDelivery {
            on_error,
            replaces_result,
            has_projection,
            report_observer: false,
        }
        .reply(
            adapter,
            &binding.adapter,
            event,
            &value,
            output,
            &mut std::io::stderr(),
        )
        .or_else(|error| {
            if on_error == "report" && !can_report {
                Err(DeliveryError(error).into())
            } else if native_command {
                Ok(failure_reply(adapter, on_error == "block"))
            } else {
                Err(error.into())
            }
        })
    });
    // SDK loops stop on vetoes or fail-closed errors; unvisited steps cannot complete the event.
    if !replayed
        && matches!(event, "input.submit" | "tool.before" | "turn.stop")
        && handle.steps.last().map(String::as_str) != Some(step)
        && aw_adapter::callback::stops_before(&binding.adapter, result.as_ref().ok(), on_error)
    {
        if let Err(error) = client.call(
            Operation::CloseEvent {
                event_id: handle.event_id,
                instance_id: binding.binding.instance_id,
            },
            deadline,
        ) {
            // Cleanup failure must not turn a denial into report-mode allow.
            eprintln!("aw hook event close failed: {error}");
            if receipt {
                return Err(error.into());
            }
        } else {
            complete = true;
        }
    }
    if receipt {
        let mut output = match result {
            Ok(output) => output,
            Err(error) => {
                eprintln!("aw hook failed: {error}");
                HookOutput {
                    exit: Exit::Code(1),
                    stdout: Vec::new(),
                    stderr: Vec::new(),
                }
            }
        };
        if !output.stdout.is_empty() {
            return Err("event receipt does not support native output rewrites".into());
        }
        output.stdout = serde_json::to_vec(&serde_json::json!({"event_complete": complete}))?;
        return emit(output);
    }
    emit(result?)
}

pub(super) fn emit(output: HookOutput) -> Result<Exit> {
    std::io::stdout().write_all(&output.stdout)?;
    std::io::stdout().flush()?;
    std::io::stderr().write_all(&output.stderr)?;
    std::io::stderr().flush()?;
    Ok(output.exit)
}

pub(super) fn read_input(deadline: Instant) -> Result<Vec<u8>> {
    read_limited_input(deadline, aw_provider::MAX_MESSAGE_BYTES)
}

pub(super) fn read_limited_input(deadline: Instant, limit: usize) -> Result<Vec<u8>> {
    let mut input = Vec::new();
    let mut buffer = [0u8; 8192];
    loop {
        if Instant::now() >= deadline {
            return Err("hook stdin deadline exceeded".into());
        }
        let mut fd = libc::pollfd {
            fd: libc::STDIN_FILENO,
            events: libc::POLLIN,
            revents: 0,
        };
        let millis = deadline
            .saturating_duration_since(Instant::now())
            .as_millis()
            .clamp(1, 100) as i32;
        // SAFETY: poll borrows a valid pollfd, read writes at most the buffer length.
        let ready = unsafe { libc::poll(&mut fd, 1, millis) };
        if ready < 0 {
            let error = std::io::Error::last_os_error();
            if error.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            return Err(error.into());
        }
        if ready == 0 {
            continue;
        }
        let count =
            unsafe { libc::read(libc::STDIN_FILENO, buffer.as_mut_ptr().cast(), buffer.len()) };
        if count < 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        if count == 0 {
            return Ok(input);
        }
        input.extend_from_slice(&buffer[..count as usize]);
        if input.len() > limit {
            return Err("native hook stdin exceeds size limit".into());
        }
    }
}

#[cfg(test)]
mod deadline_tests {
    use super::*;

    #[test]
    fn discovery_consumes_one_transport_budget_without_renewal() {
        let started = Instant::now() - Duration::from_millis(1500);
        for budget in [1, 1200, 55000] {
            let deadline = budget_deadline(started, budget, false).unwrap();
            assert_eq!(deadline - started, Duration::from_millis(budget + 2000));
            assert!(started + TRANSPORT_ALLOWANCE < deadline);
            assert!(deadline < started + Duration::from_millis(budget + 3000));
        }
        assert_eq!(
            budget_deadline(started, 55000, true).unwrap(),
            started + TRANSPORT_ALLOWANCE
        );
        let expired = Instant::now() - Duration::from_secs(60);
        assert!(budget_deadline(expired, 55000, false).is_err());
        for invalid in [0, 55001] {
            assert!(budget_deadline(started, invalid, false).is_err());
        }
    }
}
