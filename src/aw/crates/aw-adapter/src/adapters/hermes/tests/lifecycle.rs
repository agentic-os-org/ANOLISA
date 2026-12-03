//! Hermes lifecycle event and reason mapping.

use super::*;

#[test]
fn lifecycle_distinguishes_hermes_turn_end_from_session_finalization() {
    let context = NativeContext {
        target: "hermes".into(),
        instance_id: "instance".into(),
        cwd: "/work".into(),
    };
    let mut native =
        json!({"hook_event_name":"on_session_start","session_id":"session","cwd":"/work"});
    assert!(Hermes.normalize(&context, "session.start", &native).is_ok());
    native["hook_event_name"] = json!("on_session_end");
    native["turn_id"] = json!("turn");
    native["reason"] = json!("interrupted_by_user");
    assert!(Hermes.normalize(&context, "turn.stop", &native).is_ok());
    assert!(Hermes.normalize(&context, "session.end", &native).is_err());
    native["hook_event_name"] = json!("on_session_finalize");
    native["reason"] = json!("shutdown");
    assert_eq!(
        Hermes.normalize(&context, "session.end", &native).unwrap()["native"]["reason"],
        "shutdown"
    );
}

#[test]
fn sdk_lifecycle_routes_are_optional_and_observe_only() {
    for interactive in [false, true] {
        let full = crate::deployment::hermes_gateway_sdk(interactive);
        let lifecycle = ["session.start", "turn.stop", "session.end"];
        for mask in 0..8 {
            let mut registered = full.clone();
            for (index, event) in lifecycle.iter().enumerate() {
                if mask & (1 << index) == 0 {
                    registered.events.remove(*event);
                } else {
                    assert_eq!(registered.events[*event], ["observe"]);
                }
            }
            validate_sdk(&registered).unwrap();
        }
        let mut unsupported = full;
        unsupported
            .events
            .get_mut("turn.stop")
            .unwrap()
            .push("block".into());
        assert!(validate_sdk(&unsupported).is_err());
    }
}
