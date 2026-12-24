//! Exercise installed callbacks with an unavailable external service.

use super::{action, locators, prepare, send_action, setup, spawn, start, wait, Fixture};
use serde_json::{json, Value};
use std::fs;

fn offline(required: bool) -> Fixture {
    let fixture = Fixture::new();
    prepare(&fixture);
    let mut document = fixture.document();
    fixture.provider(&mut document);
    let events = &mut document["spec"]["events"];
    events.as_object_mut().unwrap().remove("tool.before");
    events["tool.after"]["required"] = json!(required);
    events["tool.after"]["steps"][0]["assurance"] = json!("best_effort");
    fixture.save(&document);
    // Leave the external endpoint absent for the entire session.
    setup(&fixture, false);
    fixture
}

#[test]
fn optional_startup_preserves_callbacks_and_reclaims_native_only_owners() {
    let fixture = offline(false);
    let host = start(&fixture, &fixture.root);
    let owners = locators(&fixture);
    let [path] = owners.as_slice() else {
        panic!("expected one native-only locator: {owners:?}");
    };
    let original = fs::read(path).unwrap();
    let mut record: Value = serde_json::from_slice(&original).unwrap();
    assert_eq!(record["native_only"], "qoder");
    assert!(record.get("binding").is_none());

    record["launch"]["args_digest"] = json!("stale");
    fs::write(path, record.to_string()).unwrap();
    assert_eq!(action(&fixture, 0, "turn")[0]["code"], 2);
    assert!(!fixture.root.join("model-dispatch-0.json").exists());
    fs::write(path, &original).unwrap();

    let callbacks = action(&fixture, 1, "turn");
    // Prompt, PreToolUse, PostToolUse and the idle notification.
    assert_eq!(callbacks.as_array().unwrap().len(), 4, "{callbacks}");
    assert!(
        callbacks
            .as_array()
            .unwrap()
            .iter()
            .all(|hook| hook["code"] == 0),
        "{callbacks}"
    );
    assert!(fixture.root.join("model-dispatch-1.json").exists());
    assert_eq!(action(&fixture, 2, "other-close")[0]["code"], 0);
    assert_eq!(fs::read(path).unwrap(), original);
    assert_eq!(action(&fixture, 3, "close")[0]["code"], 0);
    assert!(!path.exists());

    // A second session can reuse this PID. Without SessionEnd, removal must
    // recover the abandoned locator after the owner has actually exited.
    let restarted = action(&fixture, 4, "restart");
    assert!(
        restarted
            .as_array()
            .unwrap()
            .iter()
            .all(|hook| hook["code"] == 0),
        "{restarted}"
    );
    assert_eq!(wait(path)["native_only"], "qoder");
    host.signal(libc::SIGKILL);
    assert!(!host.finish().status.success());
    assert!(path.exists());
    setup(&fixture, true);
    assert!(locators(&fixture).is_empty());
}

#[test]
fn required_startup_rejects_the_same_service_outage() {
    let fixture = offline(true);
    let host = spawn(&fixture, &fixture.root);
    let callbacks = wait(&fixture.root.join("native-start.json"));
    assert!(
        callbacks
            .as_array()
            .unwrap()
            .iter()
            .any(|hook| hook["code"] == 2
                && hook["stderr"].as_str().unwrap().contains("service I/O")),
        "{callbacks}"
    );
    assert!(locators(&fixture).is_empty());
    assert_eq!(action(&fixture, 0, "turn")[0]["code"], 2);
    assert!(!fixture.root.join("model-dispatch-0.json").exists());
    send_action(&fixture.root, 1, "stop");
    assert!(host.finish().status.success());
    setup(&fixture, true);
}
