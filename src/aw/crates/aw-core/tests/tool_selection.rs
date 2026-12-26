//! Exact selectors use the admitted event identity and never infer aliases.

use aw_core::admission::{preflight, AdapterCapabilities, AdmittedStep};
use serde_json::{json, Value};
use std::collections::BTreeMap;

fn selected(
    event_tools: Option<Value>,
    step_tools: Option<Value>,
    adapter: &str,
) -> Option<AdmittedStep> {
    let validator = aw_config::Validator::new().unwrap();
    let mut value = validator
        .parse(include_bytes!("../../aw-config/examples/aw.minimal.yaml"))
        .unwrap()
        .as_value()
        .clone();
    for adapter in ["claude-sdk", "pi"] {
        value["spec"]["agents"][adapter] = json!({"adapter":adapter,"argv":["/bin/true"]});
    }
    value["spec"]["providers"]["check"] = json!({
        "transport":{"type":"stdio","location":"agent","argv":["/bin/true"]},
        "timeout_ms":1000,"max_output_bytes":32
    });
    value["spec"]["events"]["tool.before"]["steps"] = json!([
        {"id":"check","provider":"check","effects":["block"],"on_error":"block"}
    ]);
    if let Some(tools) = event_tools {
        value["spec"]["events"]["tool.before"]["match"] = json!({"tools":tools});
    }
    if let Some(tools) = step_tools {
        value["spec"]["events"]["tool.before"]["steps"][0]["match"] = json!({"tools":tools});
    }
    let config = validator
        .parse(&serde_json::to_vec(&value).unwrap())
        .unwrap();
    let caps = AdapterCapabilities {
        post_permission: false,
        failure_actions: Default::default(),
        adapter: adapter.into(),
        version: "fixture".into(),
        entrypoint: "fixture".into(),
        events: BTreeMap::from([
            ("tool.before".into(), vec!["observe".into(), "block".into()]),
            ("tool.after".into(), vec!["observe".into()]),
        ]),
    };
    preflight(&config, adapter, &caps)
        .unwrap()
        .into_iter()
        .find(|step| step.step_id == "check")
}

#[test]
fn selectors_intersect_and_match_only_exact_identity() {
    let event = json!({"agent":{"adapter":"claude-sdk"},
        "tool":{"name":"bash","native_name":"Bash"}});
    for (outer, inner, expected) in [
        (None, None, true),
        (Some(json!(["*"])), Some(json!(["bash"])), true),
        (
            Some(json!(["bash", "file_read"])),
            Some(json!(["native:claude-sdk:Bash"])),
            true,
        ),
        (Some(json!(["file_read"])), Some(json!(["bash"])), false),
        (Some(json!(["bash"])), Some(json!(["file_read"])), false),
        (None, Some(json!(["native:qoder:Bash"])), false),
        (None, Some(json!(["native:claude-sdk:bash"])), false),
        (None, Some(json!(["native:claude-sdk:Bash:extra"])), false),
    ] {
        assert_eq!(
            selected(outer, inner, "claude-sdk").is_some_and(|step| step.matches_tool(&event)),
            expected
        );
    }
    // The CLI keeps its native tool name; an SDK's canonical mapping is not inferred.
    let cli = json!({"agent":{"adapter":"qoder"},"tool":{"name":"Bash","native_name":"Bash"}});
    assert!(!selected(None, Some(json!(["bash"])), "qoder")
        .unwrap()
        .matches_tool(&cli));
    assert!(selected(None, Some(json!(["native:qoder:Bash"])), "qoder")
        .unwrap()
        .matches_tool(&cli));
    let custom = json!({"agent":{"adapter":"pi"},"tool":{"name":"x:y","native_name":"x:y"}});
    assert!(selected(None, Some(json!(["native:pi:x:y"])), "pi")
        .unwrap()
        .matches_tool(&custom));
}

#[test]
fn capability_exclusions_only_skip_the_matching_writer() {
    use aw_config::{AdapterPolicy, Deployment, ShellTool, ShortPolicy};
    use aw_core::resolver::resolve_shadow_preflight;
    let mut doc =
        aw_config::parse_value(include_bytes!("../../aw-config/examples/aw.minimal.yaml")).unwrap();
    doc["spec"]["events"] = json!({});
    doc["spec"]["providers"]["security"] = json!({
        "protocol":"aw-provider/v1alpha2","config":{},
        "transport":{"type":"stdio","location":"agent","argv":["/provider"]},
        "timeout_ms":1000,"max_output_bytes":4096
    });
    let mut bindings = json!({"apiVersion":"aw-deployment/v1alpha1","configuration":doc,
        "capabilities":{"security":{"apiVersion":"aw-provider-capabilities/v1alpha1","version":"1",
            "capabilities":{}}}});
    for (name, class, event, effect) in [
        ("session_dir_isolation", "all", "tool.before", "block"),
        ("shell_scan", "shell", "tool.before", "block"),
        ("tool_output_mask", "all", "tool.after", "replace_result"),
        ("compress", "all", "tool.after", "replace_result"),
    ] {
        bindings["capabilities"]["security"]["capabilities"][name] = json!({
            "modes":["enforce","best_effort"],"tool_class":class,
            "bindings":[{"id":"check","operation":name,"event":event,"effects":["observe",effect]}]
        });
    }
    let deployment = Deployment::parse(&serde_json::to_vec(&bindings).unwrap()).unwrap();
    let adapters = [AdapterPolicy {
        adapter: "qoder",
        shell_tools: &[ShellTool {
            native_name: "Bash",
            provider_name: "Bash",
            input_pointer: "/command",
        }],
        result_pointers: &[""],
        allow_target_tools: false,
    }];
    let expand = |policy: &Value| {
        ShortPolicy::parse(&serde_json::to_vec(policy).unwrap())
            .unwrap()
            .expand(&deployment, &adapters)
    };
    let mut short = json!({"apiVersion":"aw/v1alpha2","providers":{"security":{
        "session_dir_isolation":"enforce","shell_scan":"enforce","tool_output_mask":"enforce",
        "compress":"best_effort"
    }}});
    let baseline = expand(&short).unwrap();
    let selection =
        json!({"mode":"enforce","exclude_tools":["native:qoder:mcp_download","file_read"]});
    short["providers"]["security"]["tool_output_mask"] = selection.clone();
    let expanded = expand(&short).unwrap();
    let config = expanded.configuration();
    let events = &config.as_value()["spec"]["events"];
    assert_eq!(
        events["tool.before"],
        baseline.configuration().as_value()["spec"]["events"]["tool.before"]
    );
    assert_ne!(expanded.effective_revision(), baseline.effective_revision());
    assert!(events["tool.after"]["steps"]
        .as_array()
        .unwrap()
        .iter()
        .any(|s| s["operation"] == "tool_output_mask"
            && s["match"]["exclude_tools"] == selection["exclude_tools"]));
    let caps = AdapterCapabilities {
        post_permission: false,
        adapter: "qoder".into(),
        version: "fixture".into(),
        entrypoint: "native".into(),
        failure_actions: [("tool.after".into(), vec!["withhold_result".into()])].into(),
        events: [
            ("tool.before".into(), vec!["observe".into(), "block".into()]),
            (
                "tool.after".into(),
                vec!["observe".into(), "replace_result".into()],
            ),
        ]
        .into(),
    };
    use aw_core::admission::{admit, validate_target, AdmissionError};
    validate_target(config, "qoder").unwrap();
    for result in [
        preflight(config, "qoder", &caps),
        admit(config, "qoder", &caps, &BTreeMap::new()),
    ] {
        assert!(
            matches!(result, Err(AdmissionError::Rejected(reason)) if reason.contains("exclude_tools"))
        );
    }
    let (plan, steps) = resolve_shadow_preflight(config, "qoder", &caps).unwrap();
    let writer = plan
        .hook("tool.after")
        .unwrap()
        .steps
        .iter()
        .find(|step| step.step_id == "security.tool_output_mask.check")
        .unwrap();
    assert_eq!(writer.step_tools, ["*"]);
    assert_eq!(
        writer.exclude_tools,
        ["native:qoder:mcp_download", "file_read"]
    );
    let step = |name: &str| {
        steps
            .iter()
            .find(|s| s.step_id == format!("security.{name}.check"))
            .unwrap()
    };
    let event = |tool: &str, native: &str| json!({"agent":{"adapter":"qoder"},"tool":{"name":tool,"native_name":native}});
    let download = event("download", "mcp_download");
    let mask = step("tool_output_mask");
    assert!(!mask.matches_tool(&download));
    assert!(!mask.matches_tool(&event("file_read", "Read")));
    assert!(mask.matches_tool(&event("download", "mcp_download_more")));
    assert!(mask.matches_tool(&event("mcp_download", "other")));
    assert!(mask.matches_tool(&json!({"tool":{"name":"unknown"}})));
    assert!(step("session_dir_isolation").matches_tool(&download));
    assert!(step("compress").matches_tool(&download));
    assert!(!step("shell_scan").matches_tool(&download));
    assert!(step("shell_scan").matches_tool(&event("bash", "Bash")));
    let live = preflight(baseline.configuration(), "qoder", &caps).unwrap();
    let writers = live
        .iter()
        .filter(|step| step.event == "tool.after")
        .collect::<Vec<_>>();
    assert_eq!(aw_core::routes::result_tools(&writers), ["*"]);
    short["providers"]["security"]["shell_scan"] = selection;
    assert!(expand(&short).is_err());
}

#[test]
fn executable_guards_reject_only_exceptions_that_apply_to_their_target() {
    use aw_core::admission::{AdmissionEngine, AdmissionError};
    use aw_core::resolver::resolve_shadow_preflight;
    let mut doc =
        aw_config::parse_value(include_bytes!("../../aw-config/examples/aw.minimal.yaml")).unwrap();
    doc["spec"]["agents"]["app"] = json!({"adapter":"sdk","argv":["/app"]});
    doc["spec"]["providers"]["policy"] = json!({
        "protocol":"aw-provider/v1alpha2","config":{},
        "transport":{"type":"stdio","location":"agent","argv":["/provider"]},
        "timeout_ms":1000,"max_output_bytes":4096
    });
    let engine = AdmissionEngine::new().unwrap();
    for (event, effect, action, adapter, target, other, other_target) in [
        (
            "tool.before",
            "replace_input",
            "block",
            "qoder",
            "qoder",
            "sdk",
            "app",
        ),
        (
            "tool.after",
            "replace_result",
            "withhold_result",
            "sdk",
            "app",
            "qoder",
            "qoder",
        ),
    ] {
        let exclusion = format!("native:{adapter}:download");
        doc["spec"]["events"] = json!({event:{"enabled":true,"required":true,"steps":[{
            "id":"check","provider":"policy","operation":"check","effects":[effect],"on_error":action,
            "match":{"exclude_tools":[exclusion]}
        }]}});
        let bytes = serde_json::to_vec(&doc).unwrap();
        let config = aw_config::Validator::new().unwrap().parse(&bytes).unwrap();
        let mut caps = AdapterCapabilities {
            adapter: adapter.into(),
            version: "fixture".into(),
            entrypoint: "fixture".into(),
            post_permission: false,
            failure_actions: Default::default(),
            events: [(event.into(), vec!["observe".into(), effect.into()])].into(),
        };
        if event == "tool.after" {
            caps.failure_actions
                .insert(event.into(), vec![action.into()]);
        } else {
            caps.events.get_mut(event).unwrap().push("block".into());
        }
        let (_, steps) = resolve_shadow_preflight(&config, target, &caps).unwrap();
        assert!(!steps[0].matches_tool(&json!({"agent":{"adapter":adapter},
            "tool":{"name":"download","native_name":"download"}})));
        assert!(matches!(engine.preflight(&bytes,target,caps.clone()),
            Err(AdmissionError::Rejected(reason)) if reason.contains("exclude_tools")));
        caps.adapter = other.into();
        let live = preflight(&config, other_target, &caps).unwrap();
        assert_eq!(live[0].step_tools, ["*"]);
        assert!(live[0].matches_tool(&json!({"agent":{"adapter":other},
            "tool":{"name":"download","native_name":"download"}})));
    }
}
