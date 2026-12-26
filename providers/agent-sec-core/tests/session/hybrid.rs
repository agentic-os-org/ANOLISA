//! One worker, two active session roots and one enforced tool policy.

use super::*;

fn invoke(req: Value, cli: &Path) -> Value {
    let bound = runtime_request(req, None);
    let reply = protocol::run(
        bound.as_value().clone(),
        cli,
        Path::new("/unused.sock"),
        Duration::from_secs(5),
    );
    assert_eq!(reply["status"], "ok", "{reply}");
    reply["effects"][0].clone()
}

#[test]
fn concurrent_sessions_check_paths_commands_and_mcp_results() {
    let dir = SessionDir::new();
    let registry = dir.path().join("registry");
    let config = json!({
        "version":1,"mode":"block","session":{"registry_path":registry},
        "session_dir":{"mode":"block"},
        "tools":{"shell":{"language":"bash","input_pointer":"/command"}},
        "pii":{"input_mode":"observe","output_mode":"mask",
            "output_exempt_tools":["mcp__files__link"],
            "output_exempt_url_hosts":["downloads.example.com"]}
    });
    let session = |id: &str, event: &str| {
        let mut req = request(&registry, event, id);
        req["config"] = config.clone();
        req["event"]["cwd"] = json!(dir.path().join(id));
        req
    };
    for id in ["a", "b"] {
        let root = dir.path().join(id);
        fs::create_dir(&root).unwrap();
        fs::write(root.join("data"), id).unwrap();
        assert_eq!(
            run(session(id, "session.start"))["effects"][0]["reason_code"],
            "session_bound"
        );
    }

    std::thread::scope(|scope| {
        for (id, other) in [("a", "b"), ("b", "a")] {
            let req = session(id, "tool.before");
            let peer = dir.path().join(other);
            scope.spawn(move || exercise(req, &peer, id));
        }
    });
    for id in ["a", "b"] {
        assert_eq!(
            run(session(id, "session.end"))["effects"][0]["reason_code"],
            "session_ended"
        );
    }
}

fn exercise(mut req: Value, peer: &Path, id: &str) {
    // Each CLI recorder belongs to one thread. Both threads share the
    // same instance, registry, policy and Provider process.
    // Both scan-code processes must receive their commands before either replies.
    let root = Path::new(req["event"]["cwd"].as_str().unwrap());
    let (verdict, effect, reason) = match id {
        "a" => ("pass", "observe", "code_pass"),
        "b" => ("deny", "block", "code_risk"),
        _ => panic!("unexpected session"),
    };
    let fixture = fixture::Directory::new(json!({
        "stdout":{"ok":true,"verdict":verdict},
        "scan_barrier":[root.join("scan-ready"),peer.join("scan-ready")],
        "pii":true,"pii_pattern":"token=[a-z0-9]+|SENSITIVE"
    }));
    let cli = fixture.cli();
    req["operation"] = json!("check_session_dir");
    req["allowed_effects"] = json!(["observe", "block"]);
    req["event"]["tool"] = json!({"name":"read","native_name":"read",
        "call_id":"read","input":{"path":"data"},"result":null});
    let local = invoke(req.clone(), &cli);
    assert_eq!(local["type"], "observe");
    assert_eq!(local["reason_code"], "session_directory_pass");
    let mut escape = req.clone();
    escape["event"]["tool"]["input"]["path"] = json!(peer.join("data"));
    assert_eq!(invoke(escape, &cli)["type"], "block");
    // A caller-supplied working directory cannot replace the bound root.
    let mut spoofed = req.clone();
    spoofed["event"]["cwd"] = json!(peer);
    assert_eq!(invoke(spoofed, &cli)["type"], "block");

    let command = format!("echo {id}");
    req["event"]["tool"] = json!({"name":"shell","native_name":"shell",
        "call_id":"shell","input":{"command":command},"result":null});
    assert_eq!(invoke(req.clone(), &cli)["type"], "observe");
    req["operation"] = json!("scan_code");
    assert_eq!(
        invoke(req.clone(), &cli),
        json!({"type":effect,"reason_code":reason})
    );
    assert_eq!(fixture.argv()[6], "scan-code");
    assert_eq!(fixture.argv()[8], command);
    assert_eq!(fixture.argv()[10], "bash");

    let mut cross = req.clone();
    cross["operation"] = json!("check_session_dir");
    cross["event"]["tool"]["input"]["command"] = json!(format!("cat {}/data", peer.display()));
    assert_eq!(invoke(cross, &cli)["type"], "block");

    let url = format!("https://downloads.example.com/{id}?token=abc");
    let text = format!("{url} SENSITIVE");
    req["operation"] = json!("scan_tool_output");
    req["allowed_effects"] = json!(["observe", "replace_result"]);
    req["event"]["name"] = json!("tool.after");
    req["event"]["tool"] = json!({"name":"mcp__files__read","native_name":"mcp__files__read",
        "call_id":"read-mcp","input":{},"result":text,
        "result_projection":{"text":text,"status":"success","content_origin":"file_content"}});
    assert_eq!(
        invoke(req.clone(), &cli),
        json!({"type":"replace_result",
        "reason_code":"pii_risk","text":format!("{url} [MASKED]")})
    );
    req["event"]["tool"]["name"] = json!("mcp__files__link");
    req["event"]["tool"]["native_name"] = json!("mcp__files__link");
    req["event"]["tool"]["call_id"] = json!("link-mcp");
    assert_eq!(
        invoke(req, &cli),
        json!({"type":"observe","reason_code":"pii_tool_exempt"})
    );
    fixture.assert_stopped();
}
