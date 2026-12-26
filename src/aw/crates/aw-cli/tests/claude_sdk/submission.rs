//! Submission policy, explicit closure and recovery through the real CLI/service.

use super::*;

#[test]
fn submission_client_checks_and_cleanup_contracts() {
    let fixture = Fixture::new();
    let command = contract(&fixture, "submission_contract.py");
    let result = fixture.run(command);
    let stderr = String::from_utf8_lossy(&result.stderr);
    assert!(
        result.status.success() && stderr.contains("Ran 12 tests") && stderr.contains("\nOK\n"),
        "{stderr}"
    );
}

#[test]
fn submission_provider_faults_and_rejection_close_before_recovery() {
    for (scenario, action, expected) in [
        ("observe", "block", 0),
        ("block", "report", 2),
        ("error", "block", 2),
        ("error", "report", 0),
        ("timeout", "block", 2),
        ("timeout", "report", 0),
    ] {
        let fixture = Fixture::new();
        let mut document = python_worker(&fixture);
        document["spec"]["events"] = json!({"input.submit": {
            "enabled":true,"required":true,"budget_ms":5000,
            "steps":[{"id":"check","provider":"policy","operation":"check",
                "effects":["observe","block"],"on_error":action},
                {"id":"later","provider":"policy","operation":"check",
                "effects":["observe","block"],"on_error":action}]}});
        // Preparation also uses this timeout. Allow Python startup on CI while
        // expiring the fixture's 2s invocation before the event close deadline.
        document["spec"]["providers"]["policy"]["timeout_ms"] = json!(1000);
        let service = Service::start(&fixture, &document);
        let hooks = claude_hooks(
            &fixture,
            &service,
            "0.2.88",
            BTreeMap::from([(
                "input.submit".into(),
                vec!["observe".into(), "block".into()],
            )]),
            worker_environment(&fixture),
            json!({
                "input.submit":{"budget_ms":5000,"steps":{"check":action,"later":action}}
            }),
        );
        let invoke = |payload: &Value, close: bool| {
            let mut command = hooks.command(&fixture, "input.submit", "check", action);
            if close {
                command.args(["--close-event", "true"]);
            }
            fixture.run_input(command, Some(payload.to_string().as_bytes()))
        };
        let mut payload = json!({"hook_event_name":"AWInputSubmit","cwd":fixture.root,
            "session_id":"session","aw_turn_id":"first","input_text":"fresh user text",
            "scenario":scenario});
        let output = invoke(&payload, false);
        assert_eq!(
            output.status.code(),
            Some(expected),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(invoke(&payload, true).status.success());
        // Explicit closure is idempotent, and another turn reuses this binding.
        assert!(invoke(&payload, true).status.success());
        payload["aw_turn_id"] = json!("second");
        payload["scenario"] = json!("observe");
        assert!(invoke(&payload, false).status.success());
        assert!(invoke(&payload, true).status.success());
        // Foreground normalization/identity faults must remain failures even in report mode.
        payload["session_id"] = json!("");
        assert_eq!(invoke(&payload, false).status.code(), Some(1));
        hooks.release(&service);
        service.released(&fixture);
    }
}
