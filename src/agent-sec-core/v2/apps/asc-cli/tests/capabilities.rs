//! Public-surface tests for the environment-only capability view.
//!
//! These drive the same entry points `main` uses, so they cover the argv
//! contract and the rendered projections rather than the resolution internals.

use asc_cli::capabilities::{Environment, query, render_json, render_table};
use asc_cli::{Cli, Plan};

const AGENTS: [&str; 6] = ["qoder", "qwen", "codex", "cosh", "openclaw", "hermes"];
const CAPABILITIES: [&str; 5] = [
    "code-scan",
    "prompt-scan",
    "pii-check",
    "skill-ledger",
    "observability",
];

fn environment(pairs: &[(&str, &str)]) -> Environment {
    pairs
        .iter()
        .map(|(name, value)| ((*name).to_owned(), (*value).to_owned()))
        .collect()
}

#[test]
fn the_default_view_covers_every_agent_capability_pair_in_stable_order() {
    let records = query(&environment(&[]), None, None).expect("no filters");
    let payload: serde_json::Value =
        serde_json::from_str(&render_json(&records).expect("serializes")).expect("valid JSON");
    let pairs: Vec<(String, String)> = payload
        .as_array()
        .expect("array")
        .iter()
        .map(|record| {
            (
                record["agent"].as_str().expect("agent").to_owned(),
                record["capability"]
                    .as_str()
                    .expect("capability")
                    .to_owned(),
            )
        })
        .collect();
    let mut expected: Vec<(String, String)> = AGENTS
        .iter()
        .flat_map(|agent| {
            CAPABILITIES
                .iter()
                .map(move |capability| ((*agent).to_owned(), (*capability).to_owned()))
        })
        .collect();
    expected.push(("cosh".to_owned(), "sandbox".to_owned()));
    expected.push(("cosh".to_owned(), "intent-drift".to_owned()));
    expected.sort_unstable();
    assert_eq!(pairs, expected);
}

#[test]
fn every_pair_can_be_selected_individually() {
    for agent in AGENTS {
        for capability in CAPABILITIES {
            let records =
                query(&environment(&[]), Some(agent), Some(capability)).expect("valid filters");
            assert_eq!(records.len(), 1, "{agent}/{capability}");
            let rendered = render_table(&records);
            assert!(rendered.starts_with(&format!("[{agent}]")), "{rendered}");
            assert!(rendered.contains(capability), "{rendered}");
        }
    }
}

#[test]
fn sandbox_view_is_cosh_only_and_rejects_ambiguous_switches() {
    for (raw, effective, mode) in [
        ("true", serde_json::json!(true), "all-shell"),
        (" TRUE ", serde_json::json!(true), "all-shell"),
        ("1", serde_json::json!(true), "all-shell"),
        ("0", serde_json::json!(false), "dangerous"),
        ("false", serde_json::json!(false), "dangerous"),
        ("invalid", serde_json::json!("invalid"), "blocked"),
    ] {
        let env = environment(&[("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", raw)]);
        let records = query(&env, None, Some("sandbox")).expect("sandbox filter");
        let payload: serde_json::Value =
            serde_json::from_str(&render_json(&records).expect("serializes")).expect("valid JSON");
        assert_eq!(payload.as_array().expect("array").len(), 1);
        let record = &payload[0];
        assert_eq!(record["agent"], "cosh");
        assert_eq!(record["mode"], mode);
        assert_eq!(record["env"].as_object().unwrap().len(), 4);
        assert_eq!(
            record["env"]["AGENT_SEC_COSH_SANDBOX_ALL_SHELL"]["effective"],
            effective
        );
        assert_eq!(
            record["env"]["AGENT_SEC_COSH_SANDBOX_ALL_SHELL"]["default"],
            false
        );
    }
}

#[test]
fn command_permission_inputs_keep_literal_values() {
    let mode = "AGENT_SEC_COSH_SANDBOX_APPROVAL_MODE";
    let source = "AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE";
    let preset = "AGENT_SEC_COSH_SANDBOX_RUNTIME_PERMISSIONS";
    for raw in [None, Some("command"), Some(" COMMAND "), Some("")] {
        let mut env = environment(&[(preset, "/Run time/Runtime.Cedar")]);
        if let Some(value) = raw {
            env.insert(source.into(), value.into());
            env.insert(mode.into(), value.into());
        }
        let records = query(&env, Some("cosh"), Some("sandbox")).unwrap();
        let value: serde_json::Value =
            serde_json::from_str(&render_json(&records).unwrap()).unwrap();
        assert_eq!(value[0]["env"][source]["effective"], raw.unwrap_or("fixed"));
        assert_eq!(value[0]["env"][source]["default"], "fixed");
        assert_eq!(value[0]["env"][mode]["effective"], raw.unwrap_or("manual"));
        assert_eq!(value[0]["env"][mode]["default"], "manual");
        assert_eq!(
            value[0]["env"][preset]["effective"],
            "/Run time/Runtime.Cedar"
        );
        assert_eq!(value[0]["env"][preset]["default"], "");
    }
}

#[test]
fn no_output_ever_carries_a_raw_environment_value() {
    let sensitive = "invalid-token-like-value";
    let env = environment(&[
        ("PROMPT_SCANNER_MODE", sensitive),
        ("CODE_SCANNER_MODE", sensitive),
        ("PII_CHECKER_TIMEOUT", sensitive),
    ]);
    let records = query(&env, None, None).expect("no filters");
    let json = render_json(&records).expect("serializes");
    let table = render_table(&records);
    assert!(!json.contains(sensitive), "{json}");
    assert!(!json.contains("\"raw\""), "{json}");
    assert!(!table.contains(sensitive), "{table}");
    assert!(json.contains("has an invalid value"), "{json}");
}

#[test]
fn the_view_is_parsed_as_a_local_plan_regardless_of_the_socket_option() {
    for argv in [
        vec!["agent-sec-cli", "capabilities"],
        vec!["agent-sec-cli", "capabilities", "--output", "json"],
        // A socket may be inherited from the environment or passed explicitly;
        // neither turns the view into a daemon call.
        vec![
            "agent-sec-cli",
            "--socket",
            "/run/agent-sec-core/daemon.sock",
            "capabilities",
        ],
    ] {
        let cli = Cli::parse_from(argv.clone()).expect("capabilities parses");
        assert!(
            matches!(cli.plan(), Plan::Local(_)),
            "{argv:?} must render locally"
        );
    }
}

#[test]
fn unknown_filter_values_are_reported_without_echoing_control_characters() {
    let error =
        query(&environment(&[]), Some("qoder\u{1}\u{7f}"), None).expect_err("unknown agent");
    let message = error.to_string();
    assert!(message.contains("qoder\\x01\\x7f"), "{message}");
    assert!(!message.contains('\u{1}'), "{message}");
    assert!(
        message.ends_with("Allowed values: qoder, qwen, codex, cosh, openclaw, hermes"),
        "{message}"
    );
}

/// A value that is not valid UTF-8 must not break the view or reach stderr.
///
/// This has to spawn the real binary: the resolution tests inject an
/// `Environment` directly and therefore never exercise `std::env`, which is
/// exactly where the panic used to come from.
#[cfg(unix)]
#[test]
fn a_non_utf8_environment_never_aborts_the_view_or_echoes_its_value() {
    use std::ffi::OsString;
    use std::os::unix::ffi::OsStringExt as _;
    use std::process::Command;

    let hostile = OsString::from_vec(b"secret-prefix-\xff-suffix".to_vec());

    // An unrelated variable must be ignored outright.
    let output = Command::new(env!("CARGO_BIN_EXE_agent-sec-cli"))
        .args(["capabilities", "--agent", "cosh"])
        .env("UNRELATED_NON_UTF8", &hostile)
        .output()
        .expect("the capability view binary should run");
    assert!(output.status.success(), "status: {:?}", output.status);
    assert!(!output.stdout.is_empty());
    assert!(
        output.stderr.is_empty(),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );

    // A reported variable stays invalid, so the documented default wins and the
    // value itself is never printed.
    let output = Command::new(env!("CARGO_BIN_EXE_agent-sec-cli"))
        .args([
            "capabilities",
            "--agent",
            "qoder",
            "--capability",
            "code-scan",
            "--output",
            "json",
        ])
        .env("CODE_SCANNER_TIMEOUT", &hostile)
        .output()
        .expect("the capability view binary should run");
    assert!(output.status.success(), "status: {:?}", output.status);
    let rendered = String::from_utf8(output.stdout).expect("json output should be utf-8");
    assert!(
        rendered.contains("CODE_SCANNER_TIMEOUT has an invalid value; using '10'"),
        "{rendered}"
    );
    assert!(!rendered.contains("secret-prefix"), "{rendered}");
}

#[test]
fn cosh_intent_switches_match_literal_hook_values() {
    for (mode, audit, content, enabled, reported) in [
        ("", "", "1", "disabled", "-"),
        ("observe", "0", "0", "enabled", "observe"),
        ("block", "1", "1", "enabled", "block"),
        ("", "1", "1", "enabled", "-"),
        (" BLOCK ", "true", " 1", "disabled", "-"),
        ("deny", "1", "true", "enabled", "-"),
    ] {
        let env = environment(&[
            ("ASC_INTENT_DRIFT_MODE", mode),
            ("ASC_INTENT_DRIFT_AUDIT", audit),
            ("ASC_INTENT_DRIFT_INCLUDE_CONTENT", content),
        ]);
        let records = query(&env, None, Some("intent-drift")).unwrap();
        let payload: serde_json::Value =
            serde_json::from_str(&render_json(&records).unwrap()).unwrap();
        assert_eq!(records.len(), 1);
        let row = &payload[0];
        assert_eq!(row["agent"], "cosh");
        assert_eq!(row["enabled"], enabled);
        assert_eq!(row["mode"], reported);
        assert_eq!(row["timeout"], "5");
        assert_eq!(row["env"]["ASC_INTENT_DRIFT_MODE"]["effective"], reported);
        assert_eq!(
            row["env"]["ASC_INTENT_DRIFT_AUDIT"]["effective"],
            audit == "1"
        );
        assert_eq!(
            row["env"]["ASC_INTENT_DRIFT_INCLUDE_CONTENT"]["effective"],
            content == "1"
        );
    }
}
