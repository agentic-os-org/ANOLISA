//! An SDK Scope freezes one owner per tool phase, before the first dispatch.
use super::*;

fn fixture_command() -> (Fixture, Value) {
    with_policy(|_| {})
}

fn with_policy(edit: impl FnOnce(&mut Value)) -> (Fixture, Value) {
    let mut f = Fixture::new();
    let mut config: Value = serde_json::from_slice(&f.runtime.bytes).unwrap();
    config["spec"]["agents"]["target"] = json!({"adapter":"sdk","argv":["/bin/true"]});
    edit(&mut config["spec"]);
    f.runtime = Runtime::new(
        serde_json::to_vec(&config).unwrap(),
        &f.directory.path().join("audit"),
        Arc::new(AtomicBool::new(false)),
    )
    .unwrap();
    let mut cmd = serde_json::to_value(command(&f, "sources", Availability::Required)).unwrap();
    cmd["capabilities"] = json!({"adapter":"sdk","version":"aw-hook-source/v1","entrypoint":"application",
        "events":{"tool.before":["observe","block"],"tool.after":["observe"]}});
    let hook = json!({"mode":"observe","effects":["observe"],"failure_actions":[]});
    let source = |kind: &str, hooks: Value| {
        json!({
            "version":"aw-source-capability/v1alpha1","source_id":kind,"kind":kind,
            "adapter":"sdk","contract":"aw-hook-source/v1","entrypoint":"application","hooks":hooks
        })
    };
    cmd["tool_sources"] = json!([
        source("js", json!({"tool.before":hook,"tool.after":hook})),
        source("native", json!({"tool.before":hook}))
    ]);
    (f, cmd)
}

#[test]
fn assignments_fence_dispatch_and_cleanup_on_the_same_scope() {
    let (f, cmd) = fixture_command();
    let (_, id) = registered_task(&f, serde_json::from_value(cmd).unwrap());
    let policy = f.runtime.scope_policy(&id).unwrap();
    assert_eq!(
        policy["tool_owners"],
        json!({"tool.before":"native","tool.after":"js"})
    );
    let send = |owner: Option<&str>, close| {
        let mut payload = json!({"api_version":"aw-hook-source/v1","event":"tool.before",
            "session_id":"one","call_id":"same","name":"echo","input":{}});
        if let Some(owner) = owner {
            payload["aw_tool_source"] = json!(owner);
        }
        f.runtime.sdk_callback(
            &id,
            "tool.before",
            "observe",
            payload,
            close,
            Instant::now() + Duration::from_secs(5),
            None,
        )
    };
    for owner in [None, Some("js"), Some("unknown")] {
        code(send(owner, false), "sdk_tool_source_mismatch");
        code(send(owner, true), "sdk_tool_source_mismatch");
    }
    send(Some("native"), false).unwrap();
    send(Some("native"), true).unwrap();
}

#[test]
fn reject_ambiguous_foreign_unavailable_or_overstated_sources() {
    let (f, cmd) = fixture_command();
    for (i, (path, value)) in [
        ("/tool_sources/0/source_id", json!("native")),
        ("/tool_sources/0/kind", json!("sight")),
        ("/tool_sources/0/adapter", json!("other")),
        ("/tool_sources/0/entrypoint", json!("other")),
        (
            "/tool_sources/0/hooks/tool.after/effects",
            json!(["replace_result"]),
        ),
        (
            "/tool_sources/0/hooks/tool.before",
            json!({"mode":"control","effects":["replace_input"],"failure_actions":[]}),
        ),
        ("/availability", json!("native_fallback")),
    ]
    .into_iter()
    .enumerate()
    {
        let mut invalid = cmd.clone();
        invalid["key"]["request_id"] = json!(format!("invalid-{i}"));
        *invalid.pointer_mut(path).unwrap() = value;
        assert!(
            f.call(serde_json::from_value(invalid).unwrap()).is_err(),
            "{path}"
        );
    }
    let mut missing = cmd;
    missing["tool_sources"][0]["hooks"]
        .as_object_mut()
        .unwrap()
        .remove("tool.after");
    code(
        f.call(serde_json::from_value(missing).unwrap()),
        "sdk_tool_source_incomplete",
    );
}

#[test]
fn implicit_tool_observers_have_owners_only_when_the_route_exists() {
    for explicit in [false, true] {
        let (f, cmd) = with_policy(|spec| {
            if explicit {
                spec["execution"]["explicit_hooks"] = json!(true);
            }
            spec["events"] = json!({"tool.after":{"enabled": false, "steps":[]}});
        });
        let (_, id) = registered_task(&f, serde_json::from_value(cmd).unwrap());
        let policy = f.runtime.scope_policy(&id).unwrap();
        let expected = if explicit {
            json!({})
        } else {
            json!({"tool.before":"native","tool.after":"js"})
        };
        assert_eq!(policy["tool_owners"], expected);
    }
}

#[test]
fn missing_capability_for_an_implicit_observer_rejects_registration() {
    let (f, mut cmd) = with_policy(|spec| spec["events"] = json!({}));
    cmd["tool_sources"][0]["hooks"]
        .as_object_mut()
        .unwrap()
        .remove("tool.after");
    code(
        f.call(serde_json::from_value(cmd).unwrap()),
        "sdk_tool_source_incomplete",
    );
}

fn optional_replacement() -> Value {
    json!({"id":"compact","provider":"policy","operation":"compact",
        "effects":["replace_result"],"on_error":"report","assurance":"best_effort"})
}

#[test]
fn one_owner_must_cover_every_admitted_step_in_the_phase() {
    let (f, mut cmd) = with_policy(|spec| {
        spec["events"]["tool.after"]["steps"] = json!([
            {"id":"inspect","provider":"policy","operation":"observe",
             "effects":["observe"],"on_error":"withhold_result","assurance":"enforce"},
            optional_replacement()
        ]);
    });
    cmd["capabilities"]["failure_actions"] = json!({"tool.after":["withhold_result"]});
    cmd["tool_sources"][0]["hooks"]["tool.after"] = json!({
        "mode":"control","effects":["observe"],"failure_actions":["withhold_result"]
    });
    cmd["tool_sources"][1]["hooks"]["tool.after"] =
        json!({"mode":"observe","effects":["observe"],"failure_actions":[]});
    let (_, id) = registered_task(&f, serde_json::from_value(cmd.clone()).unwrap());
    assert_eq!(
        f.runtime.scope_policy(&id).unwrap()["tool_owners"]["tool.after"],
        "js"
    );

    // Core now admits the replacement, but only the native callback can apply it.
    cmd["key"]["request_id"] = json!("split");
    cmd["capabilities"]["events"]["tool.after"] = json!(["observe", "replace_result"]);
    cmd["tool_sources"][1]["hooks"]["tool.after"] = json!({
        "mode":"control","effects":["observe","replace_result"],"failure_actions":[]
    });
    code(
        f.call(serde_json::from_value(cmd).unwrap()),
        "sdk_tool_source_incomplete",
    );
}

#[test]
fn explicit_hooks_omit_a_phase_with_only_an_unavailable_optional_step() {
    let (f, cmd) = with_policy(|spec| {
        spec["execution"]["explicit_hooks"] = json!(true);
        spec["events"]["tool.after"] = json!({"enabled":true,"steps":[optional_replacement()]});
    });
    let (_, id) = registered_task(&f, serde_json::from_value(cmd).unwrap());
    assert_eq!(
        f.runtime.scope_policy(&id).unwrap()["tool_owners"],
        json!({"tool.before":"native"})
    );
}

#[test]
fn scope_owners_follow_the_steps_left_after_provider_discovery() {
    for inspect in [true, false] {
        let (f, mut cmd) = with_policy(|spec| {
            spec["execution"]["explicit_hooks"] = json!(true);
            spec["providers"]["optional"] = spec["providers"]["policy"].clone();
            spec["providers"]["optional"]["transport"]["argv"] = json!(["/bin/false"]);
            let mut compact = optional_replacement();
            compact["provider"] = json!("optional");
            let mut steps = vec![compact];
            if inspect {
                steps.insert(
                    0,
                    json!({"id":"inspect","provider":"policy","operation":"observe",
                    "effects":["observe"],"on_error":"report","assurance":"enforce"}),
                );
            }
            spec["events"]["tool.after"] = json!({"enabled":true,"steps":steps});
        });
        cmd["capabilities"]["events"]["tool.after"] = json!(["observe", "replace_result"]);
        cmd["tool_sources"][1]["hooks"]["tool.after"] =
            cmd["tool_sources"][0]["hooks"]["tool.after"].clone();
        cmd["tool_sources"][0]["hooks"]["tool.after"] = json!({
            "mode":"control","effects":["observe","replace_result"],"failure_actions":[]
        });
        let (_, id) = registered_task(&f, serde_json::from_value(cmd).unwrap());
        let policy = f.runtime.scope_policy(&id).unwrap();
        let mut expected = json!({"tool.before":"native"});
        if inspect {
            expected["tool.after"] = json!("native");
        }
        assert_eq!(policy["tool_owners"], expected);
    }
}
