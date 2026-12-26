//! Bound retry reasons retain native denials and fail-closed security callbacks.
#![cfg(target_os = "linux")]

#[path = "launcher/hooks.rs"]
mod hooks;
#[allow(dead_code)]
#[path = "launcher/support.rs"]
mod support;
use hooks::Hooks;

use aw_service::{Binding, Capabilities, Operation};
#[path = "regression/native.rs"]
mod native;

use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs, thread,
    time::{Duration, Instant},
};
use support::{Fixture, Service};

#[path = "pretool/tool_scope.rs"]
mod tool_scope;

fn blocked(adapter: &str, output: &std::process::Output) -> bool {
    // These fixtures select every security check with on_error=block. The
    // bridge applies that action to command errors as well as explicit vetoes.
    if matches!(adapter, "pi" | "deepseek-harness" | "openclaw") && output.status.code() == Some(1)
    {
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("aw hook failed"));
        return true;
    }
    if output.status.code() == Some(2) {
        return true;
    }
    match adapter {
        "sdk" | "qoder-sdk" | "qoder" | "qwenpaw" | "agentscope" | "hermes" | "claude-sdk"
        | "codex" => output.status.code() == Some(2),
        _ => serde_json::from_slice::<Value>(&output.stdout).unwrap()["block"] == true,
    }
}

#[test]
fn retry_neutrality_cannot_undo_security_denials_or_fail_closed_errors() {
    for agent in native::agents() {
        let adapter = agent.as_str();
        let f = Fixture::new();
        let provider = f.root.join("policy.py");
        fs::write(&provider, r#"import json, sys
r = json.load(sys.stdin)
reply = {'api_version':r['api_version'],'request_id':r['request_id'],'status':'ok'}
if r['method'] == 'describe':
    reply['operations'] = [{'name':name,'events':['tool.before'],'effects':['observe','block']} for name in ['scan','pre_tool']]
elif r['method'] == 'invoke':
    command = r['event']['tool']['input']['command']
    reply['input_digest'] = r['input_digest']
    reply['effects'] = [{'type':'observe','reason_code':'scanned'}] if r['operation'] == 'scan' else []
    if r['operation'] == 'pre_tool' and command == 'original':
        reply['effects'] = [{'type':'block','reason_code':'tokenless_retry','text':'Retry with arguments: {"command":"rtk candidate"}'}]
    if r['operation'] == 'scan' and command == 'rtk candidate':
        reply['effects'] = [{'type':'block','reason_code':'security_denied'}]
    if r['operation'] == 'scan' and command == 'scan-failure':
        reply = {'api_version':r['api_version'],'request_id':r['request_id'],'status':'error','error_code':'scanner_unavailable'}
print(json.dumps(reply))
"#).unwrap();
        let mut document = f.document();
        document["spec"]["agents"] = json!({"agent":{"adapter":adapter,"argv":["/bin/true"]}});
        document["spec"]["providers"] = json!({"policy":{"protocol":"aw-provider/v1alpha2","transport":{"type":"stdio","location":"agent","argv":[f.python,provider]},"timeout_ms":2000,"max_output_bytes":4096,"config":{}}});
        document["spec"]["events"] = json!({"tool.before":{"enabled":true,"steps":[
            {"id":"security","provider":"policy","operation":"scan","effects":["observe","block"],"on_error":"block"},
            {"id":"rewrite","provider":"policy","operation":"pre_tool","effects":["block"],"on_error":"report"}]}});
        let service = Service::start(&f, &document);
        let hooks = Hooks::tool(
            &f,
            &service,
            adapter,
            BTreeMap::from([("tool.before".into(), vec!["observe".into(), "block".into()])]),
            json!({"tool.before":{"budget_ms":5000,"steps":{"security":"block","rewrite":"report"}}}),
        );
        for (attempt, command) in [
            ("first", "original"),
            ("retry", "rtk candidate"),
            ("error", "scan-failure"),
            ("allow", "allowed"),
        ] {
            // Fully visited events finish asynchronously; isolate each call's event count.
            let drained = Instant::now() + support::TIMEOUT;
            while service.status()["events"] != 0 {
                assert!(
                    Instant::now() < drained,
                    "{adapter}: previous event did not close"
                );
                thread::sleep(Duration::from_millis(5));
            }
            let input = json!({"command":command,"cwd":"preserved"});
            let call = format!(
                "00000000-0000-4000-8000-{:012}",
                match attempt {
                    "first" => 1,
                    "retry" => 2,
                    "error" => 3,
                    _ => 4,
                }
            );
            let native = native::callback(adapter, "tool.before", &call, input, &f.root);
            let mut outputs = Vec::new();
            for (step, on_error) in [("security", "block"), ("rewrite", "report")] {
                let callback = hooks.command(&f, "tool.before", step, on_error);
                outputs.push(f.run_input(callback, Some(&serde_json::to_vec(&native).unwrap())));
                // SDK chains stop at a veto; the service must close unvisited steps.
                if matches!(
                    adapter,
                    "sdk"
                        | "qoder-sdk"
                        | "pi"
                        | "deepseek-harness"
                        | "codex"
                        | "claude-sdk"
                        | "agentscope"
                        | "qwenpaw"
                        | "openclaw"
                ) && blocked(adapter, outputs.last().unwrap())
                {
                    break;
                }
            }
            if outputs.len() == 1 {
                assert_eq!(
                    service.status()["events"],
                    0,
                    "{adapter}/{attempt}: denied event must close before the next tool call"
                );
            }
            assert_eq!(
                outputs.iter().any(|out| blocked(adapter, out)),
                attempt != "allow",
                "{adapter}/{attempt}"
            );
            assert_eq!(
                blocked(adapter, &outputs[0]),
                matches!(attempt, "retry" | "error"),
                "{adapter}/{attempt}: {:?}",
                outputs[0]
            );
            assert_eq!(
                String::from_utf8_lossy(&outputs[0].stderr).contains("aw hook failed"),
                attempt == "error",
                "{adapter}/{attempt}: {:?}",
                outputs[0]
            );
            if outputs.len() == 2 {
                assert_eq!(blocked(adapter, &outputs[1]), attempt == "first");
            }
            if attempt == "first" {
                assert_eq!(outputs.len(), 2, "{adapter}: {outputs:?}");
                let all = format!(
                    "{}{}",
                    String::from_utf8_lossy(&outputs[1].stdout),
                    String::from_utf8_lossy(&outputs[1].stderr)
                );
                assert!(all.contains("Retry with arguments"), "{adapter}: {all}");
                assert!(!all.contains("updatedInput"));
                assert!(!all.contains("approve"));
            }
        }
        for text in f.journals() {
            assert!(!text.contains("Retry with arguments"));
            assert!(!text.contains("rtk candidate"));
        }
        hooks.release(&service);
        service.released(&f);
    }
}

#[path = "pretool/input_rewrite.rs"]
mod input_rewrite;
