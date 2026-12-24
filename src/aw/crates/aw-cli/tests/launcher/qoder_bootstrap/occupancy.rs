//! A failed optional observation cannot end an admitted native request or tool.

use super::{action, prepare, send_action, setup, start, success, Fixture, Service};
use serde_json::json;

fn check_occupancy(event: &str) {
    let fixture = Fixture::new();
    prepare(&fixture);
    let mut document = fixture.document();
    fixture.provider(&mut document);
    let spec = &mut document["spec"];
    spec["providers"]["overflow"] = json!({
        "protocol":"aw-hook/v1alpha1",
        "transport":{"type":"stdio","location":"agent","argv":[
            "/bin/sh","-c","cat >/dev/null; printf '%02048d' 1"]},
        "timeout_ms":2000,"max_output_bytes":32,"config":{}
    });
    spec["events"] = json!({
        event: {"enabled":true,"required":false,"steps":[
            {"id":"overflow","provider":"overflow","effects":["observe"],"on_error":"report","assurance":"best_effort"}]},
        "tool.after":{"enabled":true,"required":false,"steps":[
            {"id":"after","provider":"policy","operation":"record","effects":["observe"],
             "on_error":"report","assurance":"best_effort"}]}
    });
    let service = Service::start(&fixture, &document);
    setup(&fixture, false);
    let host = start(&fixture, &fixture.root);
    let begin = action(&fixture, 0, "begin");
    assert_eq!(begin[0]["code"], 0, "{begin}");
    assert_eq!(service.status()["instances"][0]["requests"], 1, "{begin}");
    document["spec"]["execution"]["default_event_budget_ms"] = json!(6000);
    fixture.save(&document);
    let update = || {
        let mut command = fixture.command();
        command
            .args(["update", "--config"])
            .arg(fixture.root.join("aw.json"))
            .args(["--agent", "qoder"]);
        fixture.run(command)
    };
    let busy = update();
    assert!(!busy.status.success() && String::from_utf8_lossy(&busy.stderr).contains("busy"));
    assert_eq!(action(&fixture, 1, "end")[0]["code"], 0);
    success(update());

    let callbacks = action(&fixture, 2, "turn");
    let hooks = callbacks.as_array().unwrap();
    assert_eq!(hooks.len(), 4, "{callbacks}");
    assert!(hooks.iter().all(|h| h["code"] == 0), "{callbacks}");
    let status = service.status();
    assert_eq!(status["instances"][0]["requests"], 0);
    assert_eq!(status["instances"][0]["tools"], 0);
    let audit = service
        .client
        .call(
            aw_service::Operation::RecentExecutions,
            std::time::Instant::now() + super::super::TIMEOUT,
        )
        .unwrap();
    let records = audit["items"].as_array().unwrap();
    assert!(
        records
            .iter()
            .any(|r| r["step_id"] == "overflow" && r["failure"] == "transport"),
        "{audit}"
    );
    assert_eq!(
        records
            .iter()
            .filter(|r| r["step_id"] == "after" && r["status"] == "ok")
            .count(),
        1,
        "{callbacks} {audit}"
    );
    send_action(&fixture.root, 3, "stop");
    assert!(host.finish().status.success());
    service.released(&fixture);
    setup(&fixture, true);
}

#[test]
fn failed_optional_input_keeps_the_request_until_idle() {
    check_occupancy("input.submit");
}

#[test]
fn failed_optional_tool_check_keeps_the_after_observer() {
    check_occupancy("tool.before");
}
