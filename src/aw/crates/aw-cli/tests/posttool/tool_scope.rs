//! Supported native result callbacks retain their envelope when compression does not match.

use super::*;

#[test]
fn skipped_replacement_is_neutral_for_claude_and_qwen_callbacks() {
    for adapter in ["claude-sdk", "qwenpaw"] {
        let fixture = Fixture::new();
        let mut document = fixture.document();
        document["spec"]["agents"] = json!({"agent":{"adapter":adapter,"argv":["/bin/true"]}});
        scope::step(
            &fixture,
            &mut document,
            "tool.after",
            "observe",
            &["*"],
            "observe",
        );
        scope::step(
            &fixture,
            &mut document,
            "tool.after",
            "compress",
            &["file_read"],
            "replace",
        );
        let service = Service::start(&fixture, &document);
        let hooks = Hooks::tool(
            &fixture,
            &service,
            adapter,
            BTreeMap::from([(
                "tool.after".into(),
                vec!["observe".into(), "replace_result".into()],
            )]),
            json!({"tool.after":{"budget_ms":5000,"replacement_step":"compress","steps":{"observe":"report","compress":"report"}}}),
        );
        let mut payload = native::callback(
            adapter,
            "tool.after",
            "00000000-0000-4000-8000-000000000001",
            json!({"command":"fixture"}),
            &fixture.root,
        );
        payload["tool_response"]["fixture_metadata"] = json!({"retained":true});
        for step in ["observe", "compress"] {
            let command = hooks.command(&fixture, "tool.after", step, "report");
            let output = fixture.run_input(command, Some(&serde_json::to_vec(&payload).unwrap()));
            assert!(output.status.success(), "{adapter}/{step}: {output:?}");
            assert!(output.stderr.is_empty(), "{adapter}/{step}: {output:?}");
            if !output.stdout.is_empty() {
                assert_eq!(
                    serde_json::from_slice::<Value>(&output.stdout).unwrap(),
                    json!({}),
                    "{adapter}/{step}"
                );
            }
        }
        scope::drained(&service);
        assert_eq!(service.status()["bindings"], 1);
        let requests = scope::invocations(&fixture);
        assert_eq!(requests.len(), 1, "{adapter}: {requests:?}");
        assert_eq!(requests[0]["label"], "observe");
        assert_eq!(
            requests[0]["event"]["tool"]["result"],
            payload["tool_response"]
        );
        scope::audit(
            &fixture,
            "tool.after",
            &[("observe", false), ("compress", true)],
            "completed",
        );
        hooks.release(&service);
        service.released(&fixture);
    }
}
