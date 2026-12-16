//! PreTool wire negotiation across Provider invocations and backend upgrades.

use super::Fixture;
use aw_provider::Protocol;
use serde_json::{json, Value};
use std::{fs, time::Duration};

const NEGOTIATING_CLI: &str = r#"#!/usr/bin/python3
import json, os, pathlib, signal, sys, time
root = pathlib.Path(__file__).resolve().parent
r = json.load(sys.stdin)
assert sys.argv[1:] == ['compress'] and r['operation'] == 'pre_tool'
caps = r['input']['capabilities'].copy()
extended = caps.pop('post_tool_replacement', None)
with (root / 'calls').open('a') as calls:
    print('extended' if extended else 'baseline', file=calls)
replace = caps['replace_arguments']
assert caps == {'replace_arguments': replace, 'block_and_suggest': not replace}
assert extended in (None, 'lossless_only')
mode = (root / 'mode').read_text()
if mode == 'shared_budget': time.sleep(0.8)
if mode == 'exit1': sys.exit(1)
if mode == 'signal': os.kill(os.getpid(), signal.SIGTERM)
if mode == 'overflow': sys.stderr.write('x' * 70000); sys.exit(2)
if mode == 'exit2' or (extended and mode != 'rich'): sys.exit(2)
if mode == 'slow': time.sleep(3)
args = dict(r['input']['arguments'], command='optimized git status')
r['result'] = {'arguments':args, 'output_optimization':'rtk',
               'action':'replace_arguments' if replace else 'block_and_suggest'}
if mode == 'version': r['protocol_version'] += 1
if mode == 'operation': r['operation'] = 'post_tool'
if mode == 'attribution': r['attribution'] = {}
if mode == 'action': r['result'] = {}
del r['input']
print(json.dumps(r))
"#;

impl Fixture {
    // A native shell runs the fixture's "compress" file in the Provider's cwd.
    fn with_native_cli() -> Self {
        let f = Self::with_script(NEGOTIATING_CLI);
        let root = f.root.path();
        fs::rename(root.join("tokenless"), root.join("backend")).unwrap();
        fs::write(root.join("compress"), "exec ./backend compress\n").unwrap();
        fs::copy("/bin/sh", root.join("tokenless")).unwrap();
        f
    }

    fn run_native(&self, value: Value, data: &std::path::Path) -> Value {
        use aw_exec::{CommandSpec, Limits};
        use aw_provider::MAX_MESSAGE_BYTES;
        let root = self.root.path();
        let request = Protocol::new().unwrap().bind_invocation(value).unwrap();
        let output = aw_exec::run(
            &CommandSpec {
                program: env!("CARGO_BIN_EXE_aw-provider-tokenless").into(),
                args: vec![
                    "--cli".into(),
                    root.join("tokenless").into(),
                    "--data-dir".into(),
                    data.into(),
                ],
                cwd: root.into(),
                environment: std::env::vars_os().collect(),
            },
            &serde_json::to_vec(request.as_value()).unwrap(),
            Limits {
                input_bytes: MAX_MESSAGE_BYTES,
                stdout_bytes: MAX_MESSAGE_BYTES,
                stderr_bytes: 65536,
            },
            std::time::Instant::now() + Duration::from_secs(5),
            &std::sync::atomic::AtomicBool::new(false),
        )
        .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        serde_json::from_slice(&output.stdout).unwrap()
    }

    fn mode(&self, mode: &str) {
        fs::write(self.root.path().join("mode"), mode).unwrap();
    }

    fn take_calls(&self) -> Vec<String> {
        let path = self.root.path().join("calls");
        let calls = fs::read_to_string(&path).unwrap();
        fs::remove_file(path).unwrap();
        calls.lines().map(str::to_owned).collect()
    }
}

#[test]
fn baseline_is_confirmed_once_and_an_executable_upgrade_restores_extensions() {
    let f = Fixture::with_native_cli();
    f.mode("baseline");
    for (effect, calls) in [
        ("replace_input", vec!["extended", "baseline"]),
        ("block", vec!["baseline"]),
        ("replace_input", vec!["baseline"]),
    ] {
        let mut request = f.request("qoder");
        request["allowed_effects"] = json!([effect]);
        assert_eq!(
            f.run_native(request, f.root.path())["effects"][0]["type"],
            effect
        );
        assert_eq!(f.take_calls(), calls);
    }
    let mut view = Vec::new();
    let query = json!({"protocol":aw_provider::view::VERSION,"operation":"query",
        "request_id":"q","provider_id":"tokenless","config_revision":"a".repeat(64),
        "budget_ms":500,"view":"metrics.summary","parameters":{"limit":200}});
    aw_provider_tokenless::view::run(
        &mut query.to_string().as_bytes(),
        &mut view,
        &f.root.path().join("tokenless"),
        f.root.path(),
        &std::sync::atomic::AtomicBool::new(false),
    )
    .unwrap();
    let view: Value = serde_json::from_slice(&view).unwrap();
    assert_eq!(view["status"], "no_data");
    assert_eq!(view["code"], "store_absent");
    assert!(!f.root.path().join("stash.db").exists());
    assert!(!f.root.path().join("stats.db").exists());

    let cli = f.root.path().join("tokenless");
    let replacement = f.root.path().join("replacement");
    fs::copy("/bin/sh", &replacement).unwrap();
    fs::rename(replacement, &cli).unwrap();
    assert_eq!(
        f.run_native(f.request("qoder"), f.root.path())["effects"][0]["type"],
        "block"
    );
    assert_eq!(f.take_calls(), ["extended", "baseline"]);

    let old = f.root.path().join("old");
    fs::rename(&cli, &old).unwrap();
    std::os::unix::fs::symlink(&old, &cli).unwrap();
    assert_eq!(
        f.run_native(f.request("qoder"), f.root.path())["effects"][0]["type"],
        "block"
    );
    assert_eq!(f.take_calls(), ["baseline"]);

    let upgraded = f.root.path().join("upgraded");
    fs::copy("/bin/sh", &upgraded).unwrap();
    fs::remove_file(&cli).unwrap();
    std::os::unix::fs::symlink(upgraded, cli).unwrap();
    f.mode("rich");
    assert_eq!(
        f.run_native(f.request("qoder"), f.root.path())["effects"][0]["type"],
        "block"
    );
    assert_eq!(f.take_calls(), ["extended"]);
}

#[test]
fn unchanged_launcher_negotiates_with_the_upgraded_backend() {
    let f = Fixture::with_script(
        r#"#!/bin/sh
exec "$(dirname "$0")/backend" "$@"
"#,
    );
    let selected = f.root.path().join("backend");
    let data = f.root.path().join("data");
    fs::create_dir(&data).unwrap();
    for (mode, calls) in [
        ("baseline", vec!["extended", "baseline"]),
        ("rich", vec!["extended"]),
    ] {
        let backend = Fixture::with_script(NEGOTIATING_CLI);
        backend.mode(mode);
        std::os::unix::fs::symlink(backend.root.path().join("tokenless"), &selected).unwrap();
        assert_eq!(
            f.run_with(f.request("qoder"), &data, Duration::from_secs(1))["effects"][0]["type"],
            "block"
        );
        assert_eq!(backend.take_calls(), calls);
        fs::remove_file(&selected).unwrap();
    }
    assert_eq!(fs::read_dir(data).unwrap().count(), 0);
}

#[test]
fn only_schema_rejection_retries_and_only_a_valid_fallback_is_remembered() {
    let f = Fixture::with_native_cli();
    for (mode, code, calls) in [
        ("exit1", "cli_failed", vec!["extended"]),
        ("signal", "cli_failed", vec!["extended"]),
        ("overflow", "cli_output_limit", vec!["extended"]),
        ("exit2", "cli_failed", vec!["extended", "baseline"]),
        ("version", "cli_failed", vec!["extended", "baseline"]),
        ("operation", "cli_failed", vec!["extended", "baseline"]),
        ("attribution", "cli_failed", vec!["extended", "baseline"]),
        ("action", "cli_failed", vec!["extended", "baseline"]),
        ("slow", "deadline_exceeded", vec!["extended", "baseline"]),
    ] {
        f.mode(mode);
        assert_eq!(
            f.run_native(f.request("qoder"), f.root.path())["error_code"],
            code,
            "{mode}"
        );
        assert_eq!(f.take_calls(), calls, "{mode}");
    }
    f.mode("rich");
    assert_eq!(
        f.run_native(f.request("qoder"), f.root.path())["effects"][0]["type"],
        "block"
    );
    assert_eq!(f.take_calls(), ["extended"]);
}

#[test]
fn both_profiles_share_one_budget_and_a_missing_cache_directory_is_optional() {
    let f = Fixture::with_script(NEGOTIATING_CLI);
    let missing = f.root.path().join("missing");
    let mut request = f.request("qoder");
    request["budget_ms"] = json!(1400);
    f.mode("shared_budget");
    let invoke = |timeout| f.run_with(request.clone(), &missing, timeout);
    assert_eq!(invoke(Duration::ZERO)["error_code"], "deadline_exceeded");
    assert!(!f.root.path().join("calls").exists());
    assert_eq!(
        invoke(Duration::from_secs(3))["error_code"],
        "deadline_exceeded"
    );
    assert_eq!(f.take_calls(), ["extended", "baseline"]);

    let f = Fixture::with_native_cli();
    let missing = f.root.path().join("missing");
    f.mode("baseline");
    for _ in 0..2 {
        assert_eq!(
            f.run_native(request.clone(), &missing)["effects"][0]["type"],
            "block"
        );
        assert_eq!(f.take_calls(), ["extended", "baseline"]);
        assert!(!missing.exists());
    }
}
