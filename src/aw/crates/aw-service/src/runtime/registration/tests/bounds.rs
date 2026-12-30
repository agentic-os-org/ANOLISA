//! Registration and polling must bound input independently of the active policy.

use super::*;
use crate::{Availability, CallbackWindow};

#[test]
fn status_releases_the_registry_while_counting_busy_hooks() {
    let f = Fixture::new();
    let (_, id) = sdk::task(&f, "status");
    let hooks = Arc::clone(
        &f.runtime.instances.lock().unwrap()[&id]
            .as_ref()
            .unwrap()
            .hooks,
    );
    let baseline = Arc::strong_count(&hooks);
    thread::scope(|scope| {
        let guard = hooks.lock().unwrap();
        let status = scope.spawn(|| f.runtime.resource_status());
        wait_for(|| Arc::strong_count(&hooks) > baseline && f.runtime.instances.try_lock().is_ok());
        drop(guard);
        let usage = status.join().unwrap().unwrap();
        assert_eq!(usage["usage"]["bindings"], 2);
        assert_eq!(usage["usage"]["correlations"], 0);
    });
}

#[test]
fn approval_poll_checks_count_and_byte_length_before_deduplication() {
    let f = Fixture::new();
    let poll = |active: Vec<String>| Operation::ApprovalNext {
        instance_id: "root".into(),
        active,
    };
    let valid = poll(vec!["x".repeat(256); 8192]);
    let decoded = serde_json::from_value::<Operation>(json!(valid)).unwrap();
    let run = |op| {
        f.runtime.handle(
            op,
            Instant::now() + Duration::from_secs(5),
            &AtomicBool::new(false),
        )
    };
    assert_eq!(run(decoded).unwrap()["cancelled"], json!(["x".repeat(256)]));
    for active in [
        vec!["x".into(); 8193],
        vec!["\u{e9}".repeat(129)],
        vec![String::new()],
    ] {
        let op = poll(active);
        assert!(serde_json::from_value::<Operation>(json!(op)).is_err());
        code(run(op), "approval_active_invalid");
    }
}

#[test]
fn callback_windows_allow_known_inactive_events_and_reject_unknown_keys() {
    let f = Fixture::new();
    let make = |key: &str, events: Vec<String>| {
        let mut command = sdk::command(&f, key, Availability::Required);
        if let RegistrationCommand::RegisterSdk {
            callback_windows, ..
        } = &mut command
        {
            for event in events {
                callback_windows.insert(
                    event,
                    CallbackWindow::PerHook {
                        max_hook_budget_ms: 25000,
                    },
                );
            }
        }
        command
    };
    let valid = make("valid", vec!["tool.before".into(), "turn.stop".into()]);
    f.call(serde_json::from_value(json!(valid)).unwrap())
        .unwrap();
    for (key, events) in [
        ("unknown", vec!["tool.unknown".to_string()]),
        ("long", vec!["x".repeat(65)]),
        ("many", (0..17).map(|i| format!("event.{i}")).collect()),
    ] {
        let command = make(key, events);
        assert!(serde_json::from_value::<RegistrationCommand>(json!(command)).is_err());
        code(f.call(command), "sdk_callback_windows_invalid");
    }
}
