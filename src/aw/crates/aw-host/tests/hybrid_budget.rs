//! Mixed assurance steps share one deadline and one result chain per event.
#![cfg(target_os = "linux")]

#[allow(dead_code)]
#[path = "support/fixture.rs"]
mod fixture;

use aw_config::{AdapterPolicy, Deployment, ShortPolicy};
use aw_host::{Failure, FailureAction, Host, Invocation, ResultState, StepOutput};
use fixture::{capabilities, event, Fixture, TIMEOUT};
use serde_json::{json, Value};
use std::{
    sync::atomic::AtomicBool,
    thread,
    time::{Duration, Instant},
};

const REQUIRED_MS: u64 = 1500;
const OPTIONAL_MS: u64 = 3000;
const SPARE_MS: u64 = 750;
const CLEANUP_MS: u64 = aw_exec::COOPERATIVE_CHILD_CLEANUP_GRACE.as_millis() as u64;

fn policy(fixture: &Fixture, budget_ms: u64) -> Value {
    let mut doc = fixture.document();
    let spec = &mut doc["spec"];
    spec["providers"]["optional"] = spec["providers"]["policy"].clone();
    spec["providers"]["optional"]["timeout_ms"] = json!(OPTIONAL_MS);
    spec["providers"]["policy"]["timeout_ms"] = json!(REQUIRED_MS);
    let optional = json!({
        "id":"optional", "provider":"optional", "operation":"record",
        "assurance":"best_effort", "effects":["observe"], "on_error":"report"
    });
    spec["events"]["tool.before"] = json!({
        "enabled":true, "budget_ms":budget_ms, "steps":[optional, {
            "id":"guard", "provider":"policy", "operation":"check",
            "assurance":"enforce", "effects":["observe","block"], "on_error":"block"
        }]
    });
    spec["events"]["tool.after"] = json!({
        "enabled":true, "budget_ms":budget_ms, "steps":[optional, {
            "id":"mask", "provider":"policy", "operation":"replace",
            "assurance":"enforce", "effects":["replace_result"], "on_error":"withhold_result"
        }]
    });
    doc
}

fn prepare(fixture: &Fixture, doc: &Value) -> Host {
    let mut caps = capabilities();
    caps.events
        .get_mut("tool.after")
        .unwrap()
        .push("replace_result".into());
    caps.failure_actions
        .insert("tool.after".into(), vec!["withhold_result".into()]);
    Host::prepare(
        &serde_json::to_vec(doc).unwrap(),
        "target",
        caps,
        fixture.context(),
        Instant::now() + TIMEOUT,
        &AtomicBool::new(false),
    )
    .unwrap()
}

fn result_event(session: &str, scenario: &str) -> Value {
    let mut value = event("tool.after", scenario);
    value["session_id"] = json!(session);
    value["tool"]["result"] = json!(session);
    value["tool"]["result_projection"] =
        json!({"text":session,"status":"success","content_origin":"file_content"});
    value
}

fn assert_timeout(call: &Invocation) {
    assert!(call.best_effort);
    assert_eq!(call.failure_action, Some(FailureAction::Report));
    assert!(matches!(
        call.result,
        Err(Failure::Transport(aw_exec::Error::DeadlineExceeded))
    ));
}

fn assert_success(call: &Invocation) {
    assert_eq!(call.failure_action, None);
    assert!(matches!(call.result, Ok(StepOutput::Provider(_))));
}

fn request_budget(fixture: &Fixture, call: &Invocation) -> u64 {
    fixture.call(&call.record.request_id)["request"]["budget_ms"]
        .as_u64()
        .unwrap()
}

fn stalled_observer(value: Value, mandatory: &str) {
    let fixture = Fixture::new();
    let mut doc = policy(&fixture, REQUIRED_MS + CLEANUP_MS + SPARE_MS);
    let observer = &mut doc["spec"]["providers"]["optional"]["config"];
    observer["delays_ms"]["record"] = json!(5000);
    observer["ignore_sigterm"] = json!(true);
    let host = prepare(&fixture, &doc);
    let cancelled = AtomicBool::new(false);
    let event = host
        .event(value, Instant::now() + TIMEOUT, &cancelled)
        .unwrap();
    let deadline = event.deadline();
    let optional = event.invoke("optional").unwrap();
    assert_timeout(&optional);
    assert!(optional.record.provider_execution_failed);
    let required = event.invoke(mandatory).unwrap();
    assert_success(&required);
    assert!(fixture.0.join("ignoring-sigterm").exists());
    assert!(Instant::now() < deadline);
    assert_eq!(deadline, event.deadline());
    assert!(request_budget(&fixture, &optional) <= SPARE_MS);
    assert!(request_budget(&fixture, &required) <= REQUIRED_MS);
    if mandatory == "mask" {
        assert!(matches!(
            event.result_state().unwrap(),
            ResultState::Checked(Some(_))
        ));
    }
    fixture.assert_reaped();
}

#[test]
fn short_policy_runs_an_optional_command_only_with_time_for_cleanup_and_replacement() {
    for (default_ms, mask_ms, event_ms, starts) in [
        (5000, 4000, 5000, false),
        (5000, 5000, 6000, false),
        (6250, 5000, 6250, false),
        (7000, 5000, 7000, true),
    ] {
        let fixture = Fixture::new();
        let mut config = fixture.document();
        let spec = &mut config["spec"];
        spec["events"] = json!({});
        spec["execution"]["default_event_budget_ms"] = json!(default_ms);
        spec["providers"]["policy"]["timeout_ms"] = json!(mask_ms);
        let python = &spec["providers"]["policy"]["transport"]["argv"][0];
        let command = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/tests/fixtures/boolean_hook.py"
        );
        let source = json!({
            "apiVersion":"aw/v1alpha2", "providers":{},
            "hooks":{"tool.after":[
                {"id":"audit","mode":"best_effort","command":[python,"-I",command,fixture.0]},
                {"id":"mask","mode":"enforce","provider":"policy",
                 "operation":"replace","effects":["replace_result"]}
            ]}
        });
        let binding = json!({
            "apiVersion":"aw-deployment/v1alpha1", "configuration":config, "capabilities":{}
        });
        let policy = ShortPolicy::parse(&serde_json::to_vec(&source).unwrap()).unwrap();
        let deployment = Deployment::parse(&serde_json::to_vec(&binding).unwrap()).unwrap();
        let adapter = AdapterPolicy {
            adapter: "qoder",
            shell_tools: &[],
            result_pointers: &[""],
            allow_target_tools: false,
        };
        let expanded = policy.expand(&deployment, &[adapter]).unwrap();
        let doc = expanded.configuration().as_value();
        let after = &doc["spec"]["events"]["tool.after"];
        let observer = &after["steps"][0];
        assert_eq!(observer["id"], "audit");
        let provider = observer["provider"].as_str().unwrap();
        assert_eq!(doc["spec"]["providers"][provider]["timeout_ms"], 1000);
        assert_eq!(after["budget_ms"].as_u64().unwrap_or(default_ms), event_ms);

        let host = prepare(&fixture, doc);
        let cancelled = AtomicBool::new(false);
        let event = host
            .event(
                result_event("original", "replace"),
                Instant::now() + TIMEOUT,
                &cancelled,
            )
            .unwrap();
        let audit = event.invoke("audit").unwrap();
        assert_eq!(fixture.0.join("hook-event.json").exists(), starts);
        if starts {
            assert_success(&audit);
        } else {
            assert_timeout(&audit);
            assert!(audit.record.process.is_none());
            assert!(!audit.record.provider_execution_failed);
        }
        assert_success(&event.invoke("mask").unwrap());
        assert!(matches!(event.result_state().unwrap(),
            ResultState::Checked(Some(effect)) if effect["text"] == "short result"));
        fixture.assert_reaped();
    }
}

#[test]
fn stalled_before_observer_ignoring_sigterm_leaves_time_for_guard() {
    stalled_observer(event("tool.before", "observe"), "guard");
}

#[test]
fn stalled_after_observer_leaves_time_for_mask() {
    stalled_observer(result_event("after", "replace"), "mask");
}

#[test]
fn tight_caller_deadline_reserves_each_unclaimed_check_without_spawning_observer() {
    let fixture = Fixture::new();
    let mut doc = policy(&fixture, 6000);
    let steps = doc["spec"]["events"]["tool.before"]["steps"]
        .as_array_mut()
        .unwrap();
    let mut legacy = steps[1].clone();
    legacy["id"] = json!("legacy");
    legacy.as_object_mut().unwrap().remove("assurance");
    steps.push(legacy);
    let host = prepare(&fixture, &doc);
    let cancelled = AtomicBool::new(false);
    let event = host
        .event(
            event("tool.before", "observe"),
            Instant::now() + Duration::from_millis(2 * REQUIRED_MS),
            &cancelled,
        )
        .unwrap();
    let optional = event.invoke("optional").unwrap();
    assert_timeout(&optional);
    assert!(optional.record.process.is_none());
    assert!(!optional.record.provider_execution_failed);
    assert!(event.invoke("optional").is_err());
    assert_success(&event.invoke("guard").unwrap());
    assert_success(&event.invoke("legacy").unwrap());
    assert_eq!(fixture.calls("invoke").len(), 2);
}

#[test]
fn ample_budget_keeps_the_provider_timeout() {
    let fixture = Fixture::new();
    let host = prepare(
        &fixture,
        &policy(&fixture, REQUIRED_MS + OPTIONAL_MS + CLEANUP_MS + 1000),
    );
    let cancelled = AtomicBool::new(false);
    let event = host
        .event(
            event("tool.before", "observe"),
            Instant::now() + TIMEOUT,
            &cancelled,
        )
        .unwrap();
    let start = Instant::now();
    let optional = event.invoke("optional").unwrap();
    assert_success(&optional);
    let budget = request_budget(&fixture, &optional);
    assert!(budget <= OPTIONAL_MS);
    assert!(Duration::from_millis(OPTIONAL_MS - budget) <= start.elapsed());
    assert_success(&event.invoke("guard").unwrap());
}

#[test]
fn approval_wait_extends_the_budget_used_for_reservation() {
    let fixture = Fixture::new();
    let host = prepare(&fixture, &policy(&fixture, REQUIRED_MS));
    let cancelled = AtomicBool::new(false);
    let event = host
        .event(
            event("tool.before", "observe"),
            Instant::now() + TIMEOUT,
            &cancelled,
        )
        .unwrap();
    let original = event.deadline();
    let wait = Duration::from_millis(CLEANUP_MS + SPARE_MS);
    event.resume_after_approval(wait);
    let optional = event.invoke("optional").unwrap();
    assert_success(&optional);
    assert!(request_budget(&fixture, &optional) <= SPARE_MS);
    assert_success(&event.invoke("guard").unwrap());
    assert_eq!(event.deadline(), original + wait);
}

#[test]
fn no_spare_budget_reports_a_selected_observer_and_skips_a_miss() {
    let fixture = Fixture::new();
    let mut doc = policy(&fixture, REQUIRED_MS);
    let steps = doc["spec"]["events"]["tool.after"]["steps"]
        .as_array_mut()
        .unwrap();
    let mut miss = steps[0].clone();
    miss["id"] = json!("miss");
    miss["match"] = json!({"tools":["bash"]});
    steps.insert(0, miss);
    let host = prepare(&fixture, &doc);
    let cancelled = AtomicBool::new(false);
    let event = host
        .event(
            result_event("tight", "replace"),
            Instant::now() + TIMEOUT,
            &cancelled,
        )
        .unwrap();
    assert!(matches!(
        event.invoke("miss").unwrap().result,
        Ok(StepOutput::Skipped)
    ));
    let optional = event.invoke("optional").unwrap();
    assert_timeout(&optional);
    assert!(optional.record.process.is_none());
    assert_success(&event.invoke("mask").unwrap());
    assert_eq!(fixture.calls("invoke").len(), 1);
}

#[test]
fn unrelated_tools_and_shadows_do_not_reserve_time() {
    let fixture = Fixture::new();
    let mut doc = policy(&fixture, SPARE_MS);
    let steps = doc["spec"]["events"]["tool.before"]["steps"]
        .as_array_mut()
        .unwrap();
    let mut shadow = steps[1].clone();
    shadow["id"] = json!("shadow");
    shadow["mode"] = json!("shadow");
    steps.push(shadow);
    steps[1]["match"] = json!({"tools":["bash"]});
    let host = prepare(&fixture, &doc);
    let cancelled = AtomicBool::new(false);
    let mut value = event("tool.before", "observe");
    value["tool"]["name"] = json!("mcp_fetch");
    let event = host
        .event(value, Instant::now() + TIMEOUT, &cancelled)
        .unwrap();
    assert_success(&event.invoke("optional").unwrap());
    assert!(matches!(
        event.invoke("guard").unwrap().result,
        Ok(StepOutput::Skipped)
    ));
    assert_eq!(fixture.calls("invoke").len(), 1);
}

fn writer_policy(fixture: &Fixture) -> Value {
    let mut doc = policy(fixture, 5000);
    for id in ["optional", "policy"] {
        doc["spec"]["providers"][id]["timeout_ms"] = json!(5000);
        doc["spec"]["providers"][id]["config"]["scenario"] = json!("replace");
    }
    doc["spec"]["providers"]["policy"]["config"]["replacement"] = json!("masked");
    let steps = &mut doc["spec"]["events"]["tool.after"]["steps"];
    steps[0]["id"] = json!("compress");
    steps[0]["operation"] = json!("replace");
    steps[0]["effects"] = json!(["replace_result"]);
    doc
}

fn inherited_writer_policy(fixture: &Fixture, budget_ms: u64) -> Value {
    let mut doc = writer_policy(fixture);
    doc["spec"]["execution"]["default_event_budget_ms"] = json!(budget_ms);
    doc["spec"]["events"]["tool.after"]
        .as_object_mut()
        .unwrap()
        .remove("budget_ms");
    doc
}

#[test]
fn inherited_budget_reserves_the_full_shorter_writer_timeout() {
    let fixture = Fixture::new();
    let host = prepare(&fixture, &inherited_writer_policy(&fixture, 7000));
    let cancelled = AtomicBool::new(false);
    let event = host
        .event(
            result_event("shared", "replace"),
            Instant::now() + TIMEOUT,
            &cancelled,
        )
        .unwrap();
    let optional = event.invoke("compress").unwrap();
    assert_success(&optional);
    let budget = request_budget(&fixture, &optional);
    assert!(budget <= 750, "optional writer received {budget} ms");
    assert_success(&event.invoke("mask").unwrap());
}

#[test]
fn inherited_budget_reserves_the_full_shorter_writer_timeout_under_a_caller_cap() {
    let fixture = Fixture::new();
    let host = prepare(&fixture, &inherited_writer_policy(&fixture, 7000));
    let cancelled = AtomicBool::new(false);
    let event = host
        .event(
            result_event("caller", "replace"),
            Instant::now() + Duration::from_secs(6),
            &cancelled,
        )
        .unwrap();
    let optional = event.invoke("compress").unwrap();
    assert!(fixture.calls("invoke").is_empty());
    assert_timeout(&optional);
    assert!(optional.record.process.is_none());
    assert_success(&event.invoke("mask").unwrap());
}

#[test]
fn shared_default_allows_a_writer_but_protects_the_next_writer_from_a_stall() {
    let fixture = Fixture::new();
    let budget = 5000;
    let mask_timeout = 2500;
    let mut doc = inherited_writer_policy(&fixture, budget);
    doc["spec"]["providers"]["policy"]["timeout_ms"] = json!(mask_timeout);
    for stall in [false, true] {
        if stall {
            let config = &mut doc["spec"]["providers"]["optional"]["config"];
            config["ignore_sigterm"] = json!(true);
            config["delays_ms"]["replace"] = json!(budget);
        }
        let host = prepare(&fixture, &doc);
        let cancelled = AtomicBool::new(false);
        let event = host
            .event(
                result_event("shared", "replace"),
                Instant::now() + TIMEOUT,
                &cancelled,
            )
            .unwrap();
        let optional = event.invoke("compress").unwrap();
        if stall {
            assert_timeout(&optional);
            assert!(optional.record.provider_execution_failed);
            assert!(fixture.0.join("ignoring-sigterm").exists());
        } else {
            assert_success(&optional);
        }
        let start = Instant::now();
        let mask = event.invoke("mask").unwrap();
        assert_success(&mask);
        assert!(request_budget(&fixture, &optional) <= budget - mask_timeout - CLEANUP_MS);
        let remaining = request_budget(&fixture, &mask);
        assert!(remaining <= mask_timeout);
        assert!(Duration::from_millis(mask_timeout - remaining) <= start.elapsed());
        let input = &fixture.call(&mask.record.request_id)["request"]["event"]["tool"]["result"];
        assert_eq!(input, if stall { "shared" } else { "short result" });
        assert!(matches!(event.result_state().unwrap(),
            ResultState::Checked(Some(effect)) if effect["text"] == "masked"));
        fixture.assert_reaped();
    }
}

#[test]
fn tight_caller_does_not_renew_the_shared_writer_budget() {
    let fixture = Fixture::new();
    let host = prepare(&fixture, &inherited_writer_policy(&fixture, 5000));
    let cancelled = AtomicBool::new(false);
    let deadline = Instant::now() + Duration::from_secs(3);
    let event = host
        .event(result_event("caller", "replace"), deadline, &cancelled)
        .unwrap();
    let optional = event.invoke("compress").unwrap();
    assert_timeout(&optional);
    assert!(optional.record.process.is_none());
    assert_success(&event.invoke("mask").unwrap());
    assert_eq!(event.deadline(), deadline);
    assert_eq!(fixture.calls("invoke").len(), 1);
}

#[test]
fn unstarted_optional_writer_settles_once_before_mandatory_replacement() {
    for (inherited_ms, timeout_ms) in [
        (None, 5000),
        (Some(5000), 5000),
        (Some(5001), 5000),
        (Some(5000), 4999),
    ] {
        let fixture = Fixture::new();
        let mut doc = match inherited_ms {
            Some(budget) => inherited_writer_policy(&fixture, budget),
            None => writer_policy(&fixture),
        };
        doc["spec"]["providers"]["policy"]["timeout_ms"] = json!(timeout_ms);
        let host = prepare(&fixture, &doc);
        let cancelled = AtomicBool::new(false);
        let event = host
            .event(
                result_event("tight", "replace"),
                Instant::now() + TIMEOUT,
                &cancelled,
            )
            .unwrap();
        assert!(matches!(
            event.result_state().unwrap(),
            ResultState::Unchecked
        ));
        let compress = event.invoke("compress").unwrap();
        assert_timeout(&compress);
        assert!(compress.record.process.is_none());
        assert!(!compress.record.provider_execution_failed);
        assert!(event.invoke("compress").is_err());
        assert!(fixture.calls("invoke").is_empty());
        assert!(matches!(
            event.result_state().unwrap(),
            ResultState::Checked(None)
        ));

        let mask = event.invoke("mask").unwrap();
        assert_success(&mask);
        assert_eq!(
            fixture.call(&mask.record.request_id)["request"]["event"]["tool"]["result"],
            "tight"
        );
        assert!(matches!(event.result_state().unwrap(),
            ResultState::Checked(Some(effect)) if effect["text"] == "masked"));
        assert_eq!(fixture.calls("invoke").len(), 1);
    }
}

#[test]
fn concurrent_sessions_keep_masked_and_withheld_results_separate() {
    let fixture = Fixture::new();
    let mut doc = writer_policy(&fixture);
    doc["spec"]["events"]["tool.after"]["steps"]
        .as_array_mut()
        .unwrap()
        .reverse();
    let host = prepare(&fixture, &doc);
    let cancelled = AtomicBool::new(false);
    let good = host
        .event(
            result_event("first", "replace"),
            Instant::now() + TIMEOUT,
            &cancelled,
        )
        .unwrap();
    let bad = host
        .event(
            result_event("second", "nonzero"),
            Instant::now() + TIMEOUT,
            &cancelled,
        )
        .unwrap();
    let (mask, failure) = thread::scope(|scope| {
        let first = scope.spawn(|| good.invoke("mask").unwrap());
        let second = bad.invoke("mask").unwrap();
        (first.join().unwrap(), second)
    });
    assert_success(&mask);
    assert!(matches!(failure.result, Err(Failure::Exit)));
    assert_eq!(failure.failure_action, Some(FailureAction::WithholdResult));
    assert!(matches!(
        bad.invoke("compress").unwrap().result,
        Ok(StepOutput::Skipped)
    ));
    assert!(matches!(bad.result_state().unwrap(), ResultState::Withheld));

    let compress = good.invoke("compress").unwrap();
    assert_success(&compress);
    let request = &fixture.call(&compress.record.request_id)["request"]["event"];
    assert_eq!(request["session_id"], "first");
    assert_eq!(request["tool"]["result"], "masked");
    assert_eq!(request["tool"]["result_projection"]["text"], "masked");
    assert_eq!(request["native"], json!({}));
    assert!(matches!(good.result_state().unwrap(),
        ResultState::Checked(Some(effect)) if effect["text"] == "short result"));
    assert_eq!(fixture.calls("invoke").len(), 3);
}
