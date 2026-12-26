//! Every native callback dialect must acknowledge skipped steps without approving tools.

use super::*;
#[allow(dead_code)]
#[path = "../regression/tool_scope.rs"]
mod scope;

#[test]
fn all_native_dialects_close_skipped_callbacks_without_failure_blocks() {
    for adapter in native::agents() {
        let fixture = Fixture::new();
        let mut document = fixture.document();
        document["spec"]["agents"] = json!({"agent":{"adapter":adapter,"argv":["/bin/true"]}});
        for id in ["first", "middle", "last"] {
            scope::step(
                &fixture,
                &mut document,
                "tool.before",
                id,
                &["*"],
                "native-error",
            );
        }
        document["spec"]["events"]["tool.before"]["match"] = json!({"tools":["file_read"]});
        let service = Service::start(&fixture, &document);
        let hooks = Hooks::tool(
            &fixture,
            &service,
            &adapter,
            BTreeMap::from([("tool.before".into(), vec!["observe".into(), "block".into()])]),
            json!({"tool.before":{"budget_ms":5000,"steps":{"first":"block","middle":"block","last":"block"}}}),
        );
        let payload = native::callback(
            &adapter,
            "tool.before",
            "00000000-0000-4000-8000-000000000001",
            json!({"command":"fixture"}),
            &fixture.root,
        );
        for step in ["first", "middle", "last"] {
            let command = hooks.command(&fixture, "tool.before", step, "block");
            let output = fixture.run_input(command, Some(&serde_json::to_vec(&payload).unwrap()));
            assert!(output.status.success(), "{adapter}/{step}: {output:?}");
            assert!(!blocked(&adapter, &output), "{adapter}/{step}: {output:?}");
            assert!(output.stderr.is_empty(), "{adapter}/{step}: {output:?}");
            let stdout = String::from_utf8_lossy(&output.stdout);
            assert!(!stdout.contains("approve"), "{adapter}: {stdout}");
            assert!(!stdout.contains("updatedInput"), "{adapter}: {stdout}");
        }
        scope::drained(&service);
        assert_eq!(service.status()["bindings"], 1);
        assert!(scope::invocations(&fixture).is_empty(), "{adapter}");
        scope::audit(
            &fixture,
            "tool.before",
            &[("first", true), ("middle", true), ("last", true)],
            "completed",
        );
        hooks.release(&service);
        service.released(&fixture);
    }
}
