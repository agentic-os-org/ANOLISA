use super::*;
use aw_config::{Deployment, ShortPolicy};
use serde_json::{json, Value};
use std::collections::BTreeSet;

const POLICY: &[u8] = include_bytes!("../../../../../tests/fixtures/aw.v1alpha2.yaml");

fn deployment(adapters: &[&str], target_tools: bool) -> Deployment {
    let agents = adapters
        .iter()
        .map(|adapter| {
            let target = if adapters.len() == 1 {
                "app".to_owned()
            } else {
                (*adapter).to_owned()
            };
            (target, json!({"adapter":adapter,"argv":["/agent"]}))
        })
        .collect::<serde_json::Map<_, _>>();
    let mut binding = json!({
        "apiVersion":"aw-deployment/v1alpha1",
        "configuration":{
            "apiVersion":"aw/v1alpha1",
            "kind":"AWConfiguration",
            "metadata":{"name":"catalog-acceptance"},
            "spec":{
                "daemon":{"startup":"on_demand","endpoint":"auto","state_dir":"/state"},
                "execution":{"guarantee":"native_hook","default_event_budget_ms":5000},
                "audit":{"enabled":true,"payload":"metadata_only"},
                "agents":agents,
                "providers":{
                    "sec-core":{
                        "protocol":"aw-provider/v1alpha2",
                        "transport":{"type":"stdio","location":"agent","argv":["/security"]},
                        "timeout_ms":2000,"max_output_bytes":4096,"config":{}
                    },
                    "tokenless":{
                        "protocol":"aw-provider/v1alpha2",
                        "transport":{"type":"stdio","location":"agent","argv":["/tokenless"]},
                        "timeout_ms":2000,"max_output_bytes":1048576,"config":{}
                    }
                },
                "events":{}
            }
        },
        "capabilities":{
            "sec-core":serde_json::from_str::<Value>(include_str!("../../../../../../../providers/agent-sec-core/capabilities.json")).unwrap(),
            "tokenless":serde_json::from_str::<Value>(include_str!("../../../../../../../providers/tokenless/capabilities.json")).unwrap()
        }
    });
    if target_tools {
        binding["targets"] = adapters
            .iter()
            .map(|adapter| {
                let target = if adapters.len() == 1 { "app" } else { adapter };
                (
                    target.to_owned(),
                    json!({"shell_tools":[{
                        "native_name":"application_shell",
                        "provider_name":"application_shell",
                        "input_pointer":"/meta/command"
                    }]}),
                )
            })
            .collect::<serde_json::Map<_, _>>()
            .into();
    }
    Deployment::parse(&serde_json::to_vec(&binding).unwrap()).unwrap()
}

fn expanded(adapters: &[&str], target_tools: bool) -> aw_config::ExpandedPolicy {
    ShortPolicy::parse(POLICY)
        .unwrap()
        .expand(&deployment(adapters, target_tools), policies())
        .unwrap()
}

#[test]
fn one_raw_policy_expands_for_all_ten_real_adapters() {
    let mut revisions = BTreeSet::new();
    for profile in PROFILES.iter().filter(|profile| profile.name != "sdk") {
        let application_bound = profile.name == "agentscope";
        let expanded = expanded(&[profile.name], application_bound);
        let candidate = aw_core::admission::AdmissionEngine::new()
            .unwrap()
            .preflight(
                expanded.as_bytes(),
                "app",
                profile.capabilities(CATALOG_VERSION, CATALOG_ENTRYPOINT),
            )
            .unwrap_or_else(|error| panic!("{}: {error}", profile.name));
        assert_eq!(candidate.requirements().len(), 2, "{}", profile.name);
        let value = expanded.configuration().as_value();
        assert_eq!(
            expanded.source_sha256(),
            "a4a93fe4320f37dcff9062a2acaedcc461feeb205b87047f944cb9b1a7bd4c64"
        );
        assert_eq!(
            value["spec"]["events"]["tool.before"]["steps"][0]["operation"], "scan_code",
            "{}",
            profile.name
        );
        assert_eq!(
            value["spec"]["events"]["tool.after"]["steps"][0]["operation"], "post_tool",
            "{}",
            profile.name
        );
        assert!(!serde_json::to_string(value).unwrap().contains("pre_tool"));
        assert!(revisions.insert(expanded.effective_revision()));
    }
    assert_eq!(revisions.len(), 10);
}

#[test]
fn two_frameworks_keep_distinct_native_names_and_provider_keys() {
    let expanded = expanded(&["qoder", "qoder-sdk"], false);
    let value = expanded.configuration().as_value();
    assert_eq!(
        value["spec"]["events"]["tool.before"]["steps"][0]["match"],
        json!({"agents":["qoder-sdk"],"tools":["native:qoder-sdk:Bash"]})
    );
    assert_eq!(
        value["spec"]["events"]["tool.before"]["steps"][1]["match"],
        json!({"agents":["qoder"],"tools":["native:qoder:Bash"]})
    );
    assert_eq!(
        value["spec"]["providers"]["sec-core"]["config"]["tools"],
        json!({
            "Bash":{"language":"bash","input_pointer":"/command"},
            "bash":{"language":"bash","input_pointer":"/command"}
        })
    );
}

#[test]
fn generic_sdk_accepts_application_mapping_without_a_native_framework_assumption() {
    let expanded = expanded(&["sdk"], true);
    let value = expanded.configuration().as_value();
    assert_eq!(
        value["spec"]["events"]["tool.before"]["steps"][0]["match"]["tools"],
        json!(["native:sdk:application_shell"])
    );
    assert_eq!(
        value["spec"]["providers"]["sec-core"]["config"]["tools"]["application_shell"]
            ["input_pointer"],
        "/meta/command"
    );
}

#[test]
fn target_order_does_not_change_effective_bytes() {
    let first = deployment(&["qoder", "qoder-sdk"], false);
    let second = deployment(&["qoder-sdk", "qoder"], false);
    let first = ShortPolicy::parse(POLICY)
        .unwrap()
        .expand(&first, policies())
        .unwrap();
    let second = ShortPolicy::parse(POLICY)
        .unwrap()
        .expand(&second, policies())
        .unwrap();
    assert_eq!(first.as_bytes(), second.as_bytes());
    assert_eq!(first.effective_revision(), second.effective_revision());
}

#[test]
fn every_declared_result_slot_has_a_real_projection_test() {
    let regression: Value =
        serde_json::from_str(include_str!("../../../../../tests/regression-matrix.json")).unwrap();
    for mapping in policies() {
        assert!(
            regression["agents"][mapping.adapter]["events"]["tool.after"]
                .as_object()
                .unwrap()
                .contains_key("replace_result")
        );
    }
}
