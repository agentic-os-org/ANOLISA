use super::*;

fn prepared(profile: &Profile, mode: &str) -> Prepared {
    let mut prepared = profile.chat(
        json!({"spec":{"agents":{"hermes":{"evidence":{"mode":mode}}},
        "execution":{"default_event_budget_ms":1001},"events":{}}}),
    );
    prepared.callback_timeout = 6.0;
    prepared
}

fn action(event: &str) -> AdmittedStep {
    crate::test_support::recording_step(event, "record", "fixture", "observe")
}

#[test]
fn compact_requires_managed_chat_with_the_pinned_internal_gateway() {
    let profile = Profile::new("plugins: {}\n");
    let mut prepared = prepared(&profile, "auto");
    assert!(!prepared
        .capabilities()
        .events
        .contains_key("compact.before"));
    prepared.revision = VERIFIED_GATEWAY.into();
    assert_eq!(
        prepared.capabilities().events["compact.before"],
        ["observe"]
    );
    prepared.gateway = true;
    assert!(!prepared
        .capabilities()
        .events
        .contains_key("compact.before"));
    prepared.gateway = false;
    prepared.input.options.reloadable = true;
    assert!(!prepared
        .capabilities()
        .events
        .contains_key("compact.before"));
}

#[test]
fn strict_result_requires_the_verified_history_commit() {
    let profile = Profile::new("plugins: {}\n");
    let mut prepared = prepared(&profile, "auto");
    assert!(!prepared
        .capabilities()
        .failure_actions
        .contains_key("tool.after"));
    prepared.revision = VERIFIED_GATEWAY.into();
    for gateway in [false, true] {
        prepared.gateway = gateway;
        assert_eq!(
            prepared.capabilities().failure_actions["tool.after"],
            ["withhold_result"]
        );
    }
    let files = crate::test_support::Artifacts::create(profile.0.join("strict"));
    let mut after = action("tool.after");
    after.on_error = "withhold_result".into();
    prepared
        .configure(&LaunchContext {
            files: &files,
            binding_path: &profile.0.join("binding"),
            executable: std::path::Path::new("/usr/bin/aw"),
            steps: &[after],
        })
        .unwrap();
    let launch: Value = files.json("hermes-launch.json");
    assert_eq!(launch["final_result"], true);
}

#[test]
fn observation_only_timeout_admission_matches_registered_budget() {
    let profile = Profile::new("unknown: keep\n");
    let mut prepared = prepared(&profile, "auto");
    for (timeout, accepted) in [
        (0.0, true),
        (1.0, false),
        (5.9, false),
        (6.0, true),
        (7.0, true),
    ] {
        prepared.callback_timeout = timeout;
        let result = prepared.validate_steps(&[]);
        assert_eq!(result.is_ok(), accepted, "timeout={timeout}: {result:?}");
        if let Err(error) = result {
            assert!(error.to_string().contains("plugins.hook_callback_timeout"));
        }
    }
    prepared.callback_timeout = 6.0;
    prepared.validate_steps(&[]).unwrap();
    let files = crate::test_support::Artifacts::create(profile.0.join("launch"));
    let plan = profile.configure_chat(&mut prepared, &files);
    assert_eq!(plan.readiness.unwrap().hooks, 2);
    let launch: Value = files.json("hermes-launch.json");
    for hook in launch["hooks"].as_array().unwrap() {
        assert_eq!(hook["step"], adapter::OBSERVE_STEP);
        assert_eq!(hook["timeout"], 6);
    }
}

#[test]
fn mixed_routes_validate_the_synthesized_event_budget() {
    let profile = Profile::new("unknown: keep\n");
    for (observed, configured) in [("tool.before", "tool.after"), ("tool.after", "tool.before")] {
        let mut prepared = prepared(&profile, "auto");
        prepared.input.document["spec"]["events"][observed] = json!({"budget_ms":2001});
        let steps = [action(configured)];
        assert!(prepared.validate_steps(&steps).is_err(), "{observed}");
        prepared.callback_timeout = 7.0;
        prepared.validate_steps(&steps).unwrap();
        prepared.input.document["spec"]["events"][observed]["budget_ms"] = json!(55001);
        assert!(prepared.validate_steps(&steps).is_err(), "{observed}");
    }
}

#[test]
fn disabled_observation_leaves_only_action_timeouts_to_validate() {
    let profile = Profile::new("unknown: keep\n");
    let mut prepared = prepared(&profile, "off");
    prepared.callback_timeout = 1.0;
    prepared.validate_steps(&[]).unwrap();
    assert!(prepared.validate_steps(&[action("tool.before")]).is_err());
    prepared.callback_timeout = 6.0;
    prepared.validate_steps(&[action("tool.before")]).unwrap();
    prepared.input.document["spec"]["agents"]["hermes"]
        .as_object_mut()
        .unwrap()
        .remove("evidence");
    prepared.callback_timeout = 1.0;
    prepared.validate_steps(&[]).unwrap();
}

#[test]
fn reloadable_routes_preserve_the_full_hermes_budget() {
    let profile = Profile::new("unknown: keep\n");
    let mut prepared = prepared(&profile, "off");
    prepared.input.document = crate::test_support::minimal_document();
    prepared.input.document["spec"]["agents"] = json!({"hermes": {
        "adapter":"hermes", "argv":["hermes","chat"]}});
    prepared.input.document["spec"]["execution"]["default_event_budget_ms"] = json!(55000);
    prepared.input.options.reloadable = true;
    for (timeout, accepted) in [(0.0, true), (17.0, false), (59.9, false), (60.0, true)] {
        prepared.callback_timeout = timeout;
        let result = prepared.validate_steps(&[]);
        assert_eq!(result.is_ok(), accepted, "timeout={timeout}: {result:?}");
        if let Err(error) = result {
            assert!(error.to_string().contains("60 seconds"));
        }
    }
    prepared.callback_timeout = 60.0;
    let files = crate::test_support::Artifacts::create(profile.0.join("launch"));
    let plan = profile.configure_chat(&mut prepared, &files);
    assert_eq!(plan.readiness.unwrap().hooks, 2);
    let launch: Value = files.json("hermes-launch.json");
    for hook in launch["hooks"].as_array().unwrap() {
        assert_eq!(hook["timeout"], 59);
    }
    prepared.input.document["spec"]["execution"]["default_event_budget_ms"] = json!(55001);
    assert!(prepared.validate_steps(&[]).is_err());
}

#[test]
fn hermes_gateway_refuses_skill_check_for_each_failure_action() {
    let mut config = crate::test_support::minimal_document();
    config["spec"]["agents"]["hermes"] = json!({"adapter":"hermes","argv":["hermes","chat"]});
    config["spec"]["providers"]["security"] = json!({
        "protocol":"aw-provider/v1alpha2",
        "transport":{"type":"stdio","location":"agent","argv":["/bin/true"]},
        "timeout_ms":1000,"max_output_bytes":4096,"config":{}
    });
    let hermes = crate::adapter::catalog::HERMES;
    for failure in ["report", "block"] {
        config["spec"]["events"]["tool.before"]["steps"] = json!([{
            "id":"skill","provider":"security","operation":"check_skill",
            "match":{"tools":["native:hermes:skill_view"]},
            "effects":["observe","block"],"on_error":failure
        }]);
        let error =
            crate::reload::validate(&config, "hermes", &hermes.capabilities("0.23.1", "gateway"))
                .unwrap_err();
        assert!(
            error
                .to_string()
                .contains("does not support Skill checking"),
            "{error}"
        );
        crate::reload::validate(&config, "hermes", &hermes.capabilities("0.23.1", "chat")).unwrap();
    }
}
