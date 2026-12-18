//! OpenClaw tool output can be a plain string or a mirrored exec result.

use super::*;
use aw_adapter::projection::{project, reply};

fn exec_request(result: Value) -> Value {
    let native = json!({"hook":"after_tool_call","event":{"toolName":"exec",
        "params":{"command":"cat out"},"result":result}});
    let mut req = request(true);
    req["event"]["agent"]["adapter"] = json!("openclaw");
    req["event"]["tool"] = json!({"name":"exec","native_name":"exec","call_id":"call",
        "input":native["event"]["params"],"result":result,
        "result_projection":project("openclaw", &native).unwrap()});
    req["event"]["native"] = native;
    req
}

#[test]
fn plain_string_result_is_withheld_as_a_whole() {
    let d = support::Directory::new(json!({"pii":true}));
    let response = run(exec_request(json!("中文SENSITIVE中文")), &d);
    assert_eq!(
        response["effects"],
        json!([{"type":"replace_result","reason_code":"pii_risk","text":WITHHELD}])
    );
}

#[test]
fn exec_replaces_both_copies_and_checks_retained_fields() {
    let text = "中文SENSITIVE中文";
    let result = json!({"content":[{"type":"text","text":text}],
        "details":{"status":"completed","exitCode":0,"aggregated":text,"cwd":"/work"}});
    let mut req = exec_request(result);
    let d = support::Directory::new(json!({"pii":true}));
    for (mode, expected) in [("replace_result", WITHHELD), ("mask", "中文[MASKED]中文")] {
        req["config"]["pii"]["output_mode"] = json!(mode);
        let response = run(req.clone(), &d);
        let effect = &response["effects"][0];
        assert_eq!(effect["type"], "replace_result", "{response}");
        let output = reply(
            "openclaw",
            &req["event"]["native"],
            effect["text"].as_str().unwrap(),
        )
        .unwrap();
        let decoded: Value = serde_json::from_slice(&output.stdout).unwrap();
        let replaced = &decoded["aw_replacement"];
        assert_eq!(replaced["content"][0]["text"], expected);
        assert_eq!(replaced["details"]["aggregated"], expected);
    }

    req["event"]["tool"]["result"]["details"]["cwd"] = json!(text);
    assert_eq!(run(req, &d)["error_code"], "unsupported_pii_result");
}
