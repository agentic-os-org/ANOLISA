//! Session roots, filesystem boundaries and offline decisions through AW stdio.

use super::*;

fn guard(cwd: &Path, input: Value) -> Value {
    protocol::invocation(
        "guard",
        "check_session_dir",
        json!({"version":1,"mode":"observe","session_dir":{"mode":"block"}}),
        json!({"name":"tool.before","cwd":cwd,
            "agent":{"adapter":"qwenpaw","binding_id":"app","instance_id":"app-1"},
            "session_id":"one","native":{},"tool":{"name":"read","native_name":"read",
                "call_id":"call","result":null,"input":input}}),
    )
}

fn decision(req: Value, escape: bool) {
    let effect = if escape && req["config"]["session_dir"]["mode"] == "block" {
        "block"
    } else {
        "observe"
    };
    let reason = if escape {
        "session_directory_escape"
    } else {
        "session_directory_pass"
    };
    let reply = run(req.clone());
    assert_eq!(reply["status"], "ok", "{reply}");
    assert_eq!(
        reply["effects"],
        json!([{"type":effect,"reason_code":reason}]),
        "{req}"
    );
}

#[test]
fn structured_paths_include_nested_lists_local_uris_and_new_files() {
    let dir = SessionDir::new();
    let root = dir.path();
    for key in [
        "path",
        "paths",
        "file_path",
        "filepath",
        "file",
        "files",
        "target_file",
        "target_path",
        "source",
        "source_path",
        "destination",
        "dest",
        "dest_path",
        "from",
        "to",
        "cwd",
        "workdir",
        "working_directory",
        "directory",
        "dir",
        "root",
    ] {
        decision(guard(root, json!({"items":[{key:"../sibling/new"}]})), true);
    }
    for input in [
        json!({"paths":["./safe",["subdir/../../outside"]]}),
        json!({"files":[{"path":"inside"},{"file_path":"/etc/passwd"}]}),
        json!({"source":"file:///etc/passwd"}),
        json!({"url":"FILE://localhost/etc/passwd"}),
        json!({"file":format!("file://{}/%2E%2E/outside",root.display())}),
        json!({"path":format!("{}-sibling/file",root.display())}),
        json!({"path":"/dev/null"}),
    ] {
        decision(guard(root, input), true);
    }
    decision(
        guard(
            root,
            json!({
                "source":"https://example.org/path", "url":"s3://bucket/key",
                "text":"/outside", "files":["new/../local","new/path",root.join("new file")],
                "file":format!("file://{}/new%20file",root.display())
            }),
        ),
        false,
    );
}

#[test]
fn shell_words_include_redirections_flags_and_nested_commands() {
    let dir = SessionDir::new();
    for cmd in [
        "cat ../session-b/secret.txt",
        "cp /tmp/other/a .",
        "ln -s ../session-b link && cat link/secret.txt",
        "cd .. && cat session-b/x",
        "python3 ../other_session/steal.py",
        "/bin/ls -la",
        "cat ~/secret",
        "wc -c /etc/passwd",
        "grep -c \"don't\" ../outside",
        "wc -c \"John's ../../../etc/passwd\"",
        "bash -c \"cat /etc/passwd\"",
        "/bin/sh -lc 'cat \"../a b\"'",
        "sh -lc 'cat \"../a b\"'",
        "env FOO=1 bash -O extglob -c \"cat ../outside\"",
        "zsh -c 'cat ../secret'",
        "echo hi>../out",
        "cat</tmp/file",
        "echo hi 2>>'/tmp/log file'",
        "cp --target-directory=../other file",
        "cat ./subdir/../../other",
        "cat /dev/fd/1/../../other",
        "curl https://example.org/a|cat ../file",
        "echo safe;cat ../other",
        "cat file:///etc/passwd",
    ] {
        decision(guard(dir.path(), json!({"command":cmd})), true);
    }
    for cmd in [
        "ls -la",
        "wc -c \"John's notes\"",
        "grep -c \"don't\" notes",
        "env FOO=1 command -p wc -c \"John's notes\"",
        "git diff ./src/file",
        "cat 'new dir/a b' >out",
        "cp ./in --target-directory=./new",
        "echo a 2>/dev/null",
        "cat /dev/zero >/dev/stdout 2>/dev/stderr",
        "cat /dev/fd/3",
        "curl 'https://example.org/a?x=1&y=2' >./out",
        "echo hello # /ignored",
    ] {
        decision(guard(dir.path(), json!({"cmd":cmd})), false);
    }
    for (name, input, escape) in [
        ("bash", json!("cat ../outside"), true),
        ("shell", json!({"argv":["cat","../outside"]}), true),
        ("shell", json!({"argv":["wc","-c","John's notes"]}), false),
        ("shell", json!({"argv":["wc","-c","../outside"]}), true),
        (
            "shell",
            json!({"argv":["bash","-c","cat /etc/passwd"]}),
            true,
        ),
    ] {
        let mut req = guard(dir.path(), input);
        req["event"]["tool"]["name"] = json!(name);
        decision(req, escape);
    }
    for bad in [
        "wc -c \"John's notes",
        "bash -c \"cat 'unclosed\"",
        "/bin/sh -lc \"cat 'unclosed\"",
    ] {
        let reply = run(guard(dir.path(), json!({"command":bad})));
        assert_eq!(reply["status"], "error", "{bad}: {reply}");
        assert_eq!(
            reply["error_code"], "invalid_shell_command",
            "{bad}: {reply}"
        );
    }
}

#[test]
fn existing_links_and_new_descendants_use_the_effective_directory() {
    let dir = SessionDir::new();
    let root = dir.path().join("root");
    let work = root.join("work");
    fs::create_dir_all(&work).unwrap();
    symlink(dir.path(), work.join("outside")).unwrap();
    symlink(&root, work.join("back")).unwrap();
    symlink("work", root.join("alias")).unwrap();
    symlink("../missing", root.join("dangling")).unwrap();
    for input in [
        json!({"path":"alias/outside/missing/new"}),
        json!({"path":"work/back/../outside"}),
        json!({"path":"work/outside/../file"}),
        json!({"path":"dangling/new"}),
        json!({"path":"missing/../work/outside/new"}),
        json!({"workdir":work,"path":"outside/new"}),
        json!({"workdir":"work","command":"cat outside"}),
        json!({"cwd":"alias","command":"cp outside/new ."}),
        json!({"workdir":dir.path(),"command":"ls"}),
    ] {
        decision(guard(&root, input), true);
    }
    for input in [
        json!({"path":"alias/new/file"}),
        json!({"workdir":"work","path":"../local"}),
        json!({"working_directory":"alias","command":"cat ../safe"}),
        json!({"cwd":work,"files":["back/new","./new"]}),
    ] {
        decision(guard(&root, input), false);
    }
}

#[test]
fn active_registry_wins_and_reads_do_not_publish_state() {
    let dir = SessionDir::new();
    let registry = dir.path().join("registry");
    let root = dir.path().join("root");
    fs::create_dir_all(root.join("work")).unwrap();
    let mut req = guard(dir.path(), json!({"path":"local"}));
    req["config"]["session"] = json!({"registry_path":registry,"notify_daemon":true});
    decision(req.clone(), false);
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    let mut start = request(&registry, "session.start", "one");
    start["event"]["cwd"] = json!(root);
    assert_eq!(run(start.clone())["status"], "ok");
    let before = contents(&registry);
    fs::remove_file(registry.with_added_extension("lock")).unwrap();
    decision(req.clone(), true);
    let callback = runtime_request(req.clone(), Some("scope-1"));
    decision(callback.as_value().clone(), true);
    for field in ["session_id", "instance_id"] {
        let mut other = req.clone();
        if field == "session_id" {
            other["event"]["session_id"] = json!("two");
        } else {
            other["event"]["agent"]["instance_id"] = json!("app-2");
        }
        decision(other, false);
    }
    let mut scoped = req.clone();
    scoped["event"]["cwd"] = json!(root.join("work"));
    scoped["event"]["tool"]["input"] = json!({"path":"../local"});
    decision(scoped.clone(), false);
    scoped["event"].as_object_mut().unwrap().remove("cwd");
    decision(scoped, true);
    assert!(!registry.with_added_extension("lock").exists());
    assert_eq!(contents(&registry), before);
    start["event"]["name"] = json!("session.end");
    assert_eq!(run(start)["status"], "ok");
    decision(req.clone(), false);
    fs::write(&registry, b"invalid").unwrap();
    assert_eq!(run(req.clone())["error_code"], "invalid_session_registry");
    fs::set_permissions(&registry, fs::Permissions::from_mode(0o644)).unwrap();
    assert_eq!(run(req)["error_code"], "session_registry_io");
}

#[test]
fn enforcement_needs_admission_and_errors_remain_distinct_from_escapes() {
    let dir = SessionDir::new();
    let mut req = guard(dir.path(), json!({"path":"safe"}));
    req["allowed_effects"] = json!(["observe"]);
    assert_eq!(run(req.clone())["error_code"], "block_not_admitted");
    req["config"]["mode"] = json!("block");
    req["config"]["session_dir"]["mode"] = json!("observe");
    req["event"]["tool"]["input"]["path"] = json!("../sibling");
    decision(req.clone(), true);
    for bad in [
        json!({}),
        json!({"mode":"allow"}),
        json!({"mode":"observe","unknown":true}),
    ] {
        let mut invalid = req.clone();
        invalid["config"]["session_dir"] = bad;
        assert_eq!(run(invalid)["error_code"], "invalid_config");
    }
    let mut missing = req.clone();
    missing["config"] = json!({"version":1,"mode":"block","skill":true});
    assert_eq!(run(missing)["error_code"], "session_dir_not_configured");
    req["event"].as_object_mut().unwrap().remove("cwd");
    assert_eq!(run(req.clone())["error_code"], "invalid_session_cwd");
    let file = dir.path().join("file");
    fs::write(&file, "data").unwrap();
    for file in [file, dir.path().join("missing")] {
        req["event"]["cwd"] = json!(file);
        let reply = run(req.clone());
        assert_eq!(reply["error_code"], "invalid_session_cwd");
        assert!(reply.get("effects").is_none());
    }
}
