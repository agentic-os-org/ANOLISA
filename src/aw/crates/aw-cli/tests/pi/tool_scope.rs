//! Pi's retained tool names and native result envelopes survive Host selector skips.

use super::*;
#[allow(dead_code)]
#[path = "../regression/tool_scope.rs"]
mod scope;

fn scoped_setup(fixture: &Fixture) -> Value {
    let document = setup(fixture);
    fs::copy(
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/pi/scoped.mjs"),
        fixture.root.join("app.mjs"),
    )
    .unwrap();
    document
}

#[test]
fn scoped_callbacks_preserve_names_skips_and_later_denials() {
    for denied in [false, true] {
        let fixture = Fixture::new();
        let mut document = scoped_setup(&fixture);
        document["spec"]["agents"]["sdk"] = json!({"adapter":"qoder-sdk","argv":["/bin/true"]});
        for (id, tools, behavior) in [
            ("first", "file_read", "native-error"),
            ("observe", "native:pi:test", "observe"),
            ("middle", "native:qoder-sdk:test", "native-error"),
            (
                "decision",
                "native:pi:test",
                if denied { "deny" } else { "observe" },
            ),
            ("last", "bash", "native-error"),
        ] {
            scope::step(
                &fixture,
                &mut document,
                "tool.before",
                id,
                &[tools],
                behavior,
            );
        }
        document["spec"]["events"]["tool.before"]["match"] = json!({"tools":["native:pi:test"]});
        scope::step(
            &fixture,
            &mut document,
            "tool.after",
            "after",
            &["*"],
            "observe",
        );
        let service = Service::start(&fixture, &document);
        assert_eq!(fixture.successful(launch(&fixture))["denied"], denied);
        assert_eq!(fixture.root.join("side-effect").exists(), !denied);
        scope::drained(&service);
        let requests = scope::invocations(&fixture);
        let labels: Vec<_> = requests
            .iter()
            .map(|request| request["label"].as_str().unwrap())
            .collect();
        assert_eq!(
            labels,
            if denied {
                vec!["observe", "decision"]
            } else {
                vec!["observe", "decision", "after"]
            }
        );
        for request in requests {
            assert_eq!(request["event"]["tool"]["name"], "test");
            assert_eq!(request["event"]["tool"]["native_name"], "test");
        }
        let mut before = vec![("first", true), ("observe", false), ("decision", false)];
        // The foreign SDK step is removed at admission, before a Pi event exists.
        if !denied {
            before.push(("last", true));
        }
        scope::audit(
            &fixture,
            "tool.before",
            &before,
            if denied { "closed" } else { "completed" },
        );
        if !denied {
            scope::audit(&fixture, "tool.after", &[("after", false)], "completed");
        }
        service.released(&fixture);
    }
}

#[test]
fn paired_replacement_preserves_structured_metadata() {
    let fixture = Fixture::new();
    let mut document = scoped_setup(&fixture);
    scope::step(
        &fixture,
        &mut document,
        "tool.after",
        "compress",
        &["native:pi:test"],
        "replace",
    );
    let service = Service::start(&fixture, &document);
    let mut command = launch(&fixture);
    command.env("PI_PAIRED", "1");
    let report = fixture.successful(command);
    let requests = scope::invocations(&fixture);
    assert_eq!(requests.len(), 1);
    let tool = &requests[0]["event"]["tool"];
    assert_eq!(
        tool["result_projection"]["text_paths"],
        json!(["/content/0/text", "/structuredContent/output"])
    );
    let mut expected = report["expected"].clone();
    assert_eq!(expected, tool["result"]);
    expected["content"][0]["text"] = json!("compact");
    expected["structuredContent"]["output"] = json!("compact");
    assert_eq!(report["result"], expected);
    service.released(&fixture);
}

#[test]
fn skipped_final_replacement_preserves_native_envelope_and_failure() {
    for error in [false, true] {
        let fixture = Fixture::new();
        let mut document = scoped_setup(&fixture);
        scope::step(
            &fixture,
            &mut document,
            "tool.before",
            "first",
            &["file_read"],
            "native-error",
        );
        scope::step(
            &fixture,
            &mut document,
            "tool.after",
            "observe",
            &["native:pi:test"],
            "observe",
        );
        scope::step(
            &fixture,
            &mut document,
            "tool.after",
            "compress",
            &["bash"],
            "replace",
        );
        let service = Service::start(&fixture, &document);
        let mut command = launch(&fixture);
        if error {
            command.env("PI_SCOPE_ERROR", "1");
        }
        let report = fixture.successful(command);
        assert_eq!(report["denied"], false);
        assert_eq!(report["result"], report["expected"]);
        assert_eq!(report["result"]["isError"], error);
        assert!(fixture.root.join("side-effect").exists());
        let requests = scope::invocations(&fixture);
        assert_eq!(requests.len(), 1);
        assert_eq!(requests[0]["label"], "observe");
        assert_eq!(requests[0]["event"]["tool"]["result"], report["expected"]);
        scope::drained(&service);
        scope::assert_unopened(&fixture, "tool.before");
        scope::audit(
            &fixture,
            "tool.after",
            &[("observe", false), ("compress", true)],
            "completed",
        );
        service.released(&fixture);
    }
}

#[test]
fn unmatched_events_stay_closed_and_native_permissions_keep_precedence() {
    for (event_mismatch, native_denial) in [(false, false), (true, false), (false, true)] {
        let fixture = Fixture::new();
        let mut document = scoped_setup(&fixture);
        for event in ["tool.before", "tool.after"] {
            for id in ["first", "middle", "last"] {
                scope::step(
                    &fixture,
                    &mut document,
                    event,
                    id,
                    &[if event_mismatch {
                        "native:pi:test"
                    } else {
                        "bash"
                    }],
                    "native-error",
                );
            }
            if event_mismatch {
                document["spec"]["events"][event]["match"] = json!({"tools":["bash"]});
            }
        }
        let service = Service::start(&fixture, &document);
        let mut command = launch(&fixture);
        if native_denial {
            command.env("PI_NATIVE_DENY", "1");
        }
        assert_eq!(fixture.successful(command)["denied"], native_denial);
        assert_eq!(fixture.root.join("side-effect").exists(), !native_denial);
        assert!(scope::invocations(&fixture).is_empty());
        scope::drained(&service);
        scope::assert_unopened(&fixture, "tool.before");
        scope::assert_unopened(&fixture, "tool.after");
        service.released(&fixture);
    }
}

#[test]
fn shadow_match_opens_event_without_replacing_result() {
    let f = Fixture::new();
    let report = scope::mixed_shadow(
        &f,
        &mut scoped_setup(&f),
        launch(&f),
        "native:pi:test",
        "bash",
    );
    assert_eq!(report["denied"], false);
    assert_eq!(report["result"], report["expected"]);
}

#[test]
fn oversized_shadow_failure_only_denies_a_matching_guard() {
    for (guard, allowed) in [("bash", true), ("native:pi:test", false)] {
        let f = Fixture::new();
        assert_eq!(
            scope::oversized_before(
                &f,
                &mut scoped_setup(&f),
                launch(&f),
                "native:pi:test",
                guard
            ),
            allowed
        );
    }
}

#[test]
fn resident_shadow_overflow_drains_and_keeps_the_next_guard() {
    let f = Fixture::new();
    let mut document = setup(&f);
    let assets = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/pi");
    fs::copy(assets.join("shadow-worker.mjs"), f.root.join("app.mjs")).unwrap();
    fs::copy(
        assets.join("submission-sdk.mjs"),
        f.root
            .join("node_modules/@earendil-works/pi-coding-agent/dist/index.js"),
    )
    .unwrap();
    document["spec"]["events"] = json!({});
    scope::step(
        &f,
        &mut document,
        "tool.before",
        "candidate",
        &["native:pi:test"],
        "observe",
    );
    document["spec"]["events"]["tool.before"]["steps"][0]["mode"] = json!("shadow");
    scope::step(&f, &mut document, "tool.before", "guard", &["bash"], "deny");
    let service = Service::start(&f, &document);
    let output = f.run(launch(&f));
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        output.status.success() && stderr.contains("event_size_limit"),
        "{stderr}"
    );
    assert_eq!(
        serde_json::from_slice::<Value>(&output.stdout).unwrap()["completed"],
        true
    );
    service.released(&f);
    let calls = scope::invocations(&f);
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0]["label"], "guard");
}
