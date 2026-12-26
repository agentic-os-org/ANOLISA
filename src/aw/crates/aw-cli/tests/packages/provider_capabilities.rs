//! Offline discovery uses only registered, intact capability declarations.

use super::support::{invoke, Fixture};
use serde_json::{json, Value};
use std::{
    fs,
    os::unix::fs::{symlink, PermissionsExt},
};

const LIST: [&str; 3] = ["list", "--installed", "--capabilities"];
const MANIFEST: &str = "share/aw/providers/example/capabilities.json";
const BUNDLED: &[u8] = include_bytes!("../../../../../../providers/tokenless/capabilities.json");

fn install(files: &[(&str, &[u8])]) -> Fixture {
    let f = Fixture::new();
    let description = f.bundle.join("package.json");
    let mut package: Value = serde_json::from_slice(&fs::read(&description).unwrap()).unwrap();
    for (name, content) in files {
        let path = f.bundle.join("payload").join(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, content).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o644)).unwrap();
        package["files"][name] = json!({"sha256":aw_package::digest(&path).unwrap(),"mode":0o644});
    }
    fs::write(description, package.to_string()).unwrap();
    let output = invoke(&f.install());
    assert!(output.status.success(), "{output:?}");
    f
}

fn report(f: &Fixture, args: &[&str]) -> Value {
    let out = invoke(f.command().args(LIST).args(args).arg("--json"));
    assert!(out.status.success() && out.stderr.is_empty(), "{out:?}");
    let report: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(report["command"], "list");
    assert_eq!(report["status"], "succeeded");
    assert_eq!(
        report["result"]["kind"],
        "installed_capability_declarations"
    );
    report["result"]["providers"].clone()
}

#[test]
fn only_public_fields_reach_either_output_format() {
    let mut manifest: Value = serde_json::from_slice(BUNDLED).unwrap();
    manifest["version"] = json!("2\n\u{1b}[2J");
    manifest["config"] = json!({"argv":["/private/program"],"env":{"PRIVATE":"secret"}});
    manifest["capabilities"]["tool_output_compression"]["config"] = json!({"key":"secret"});
    manifest["capabilities"]["tool_output_compression"]["mode_config"] =
        json!({"best_effort":{"template":"secret"}});
    let f = install(&[
        (MANIFEST, manifest.to_string().as_bytes()),
        (
            "share/site/aw/providers/tokenless/capabilities.json",
            BUNDLED,
        ),
        ("share/unrelated/capabilities.json", b"{}"),
    ]);
    let unowned = f.prefix.join("share/aw/providers/unowned");
    fs::create_dir(&unowned).unwrap();
    fs::write(unowned.join("capabilities.json"), b"{}").unwrap();
    let database = f.root.join("package-state/aw/packages/installed.json");
    let before = fs::read(&database).unwrap();
    let all = report(&f, &["--scope", "user"]);
    assert_eq!(all.as_array().unwrap().len(), 2);
    assert_eq!(all[1]["provider"], "tokenless");
    assert_eq!(all[0]["capabilities"], all[1]["capabilities"]);
    let selected = report(
        &f,
        &[
            "--provider",
            "example",
            "--prefix",
            f.prefix.to_str().unwrap(),
        ],
    );
    assert_eq!(
        selected,
        json!([{
            "provider":"example","manifest_version":manifest["version"],
            "capabilities":[{"name":"tool_output_compression","modes":["best_effort"],
                "tool_class":"all","bindings":[{"id":"compress-output","event":"tool.after",
                "operation":"post_tool","effects":["replace_result"]}]}]
        }])
    );
    assert_eq!(report(&f, &["--provider", "missing"]), json!([]));
    let quiet = invoke(f.command().args(LIST).arg("--quiet"));
    assert!(quiet.status.success() && quiet.stdout.is_empty() && quiet.stderr.is_empty());
    let conflict = invoke(
        f.command()
            .args(LIST)
            .args(["--scope", "system", "--prefix"])
            .arg(&f.prefix),
    );
    assert_eq!(conflict.status.code(), Some(1));
    let out = invoke(f.command().args(LIST).arg("--verbose"));
    assert!(out.status.success());
    let text = String::from_utf8(out.stdout).unwrap();
    assert!(text.contains("Installed Provider capability declarations"));
    assert!(text.contains("tool_output_compression  modes=best_effort  tool_class=all"));
    assert!(
        text.contains("compress-output  tool.after  operation=post_tool  effects=replace_result")
    );
    assert!(text.contains(r"2\n\u{1b}[2J"));
    for hidden in ["secret", "config", "/private", "bin/provider", "PRIVATE"] {
        assert!(!text.contains(hidden));
        assert!(!String::from_utf8_lossy(&out.stderr).contains(hidden));
    }
    assert_eq!(fs::read(database).unwrap(), before);
    assert!(!f.state.exists());
}

#[test]
fn absent_declarations_leave_state_untouched_and_filters_require_discovery() {
    let f = Fixture::new();
    assert_eq!(report(&f, &[]), json!([]));
    assert!(!f.root.join("package-state").exists());
    for args in [
        vec!["list", "--installed", "--provider", "example"],
        vec!["list", "--capabilities"],
        vec!["doctor", "--capabilities"],
    ] {
        assert!(!invoke(f.command().args(args)).status.success());
    }
    let f = install(&[]);
    assert_eq!(report(&f, &[]), json!([]));
    let syntax = invoke(f.command().args(["commands", "--json"]));
    let commands: Value = serde_json::from_slice(&syntax.stdout).unwrap();
    let list = commands["commands"]
        .as_array()
        .unwrap()
        .iter()
        .find(|entry| entry["command"] == "aw list")
        .unwrap();
    for option in ["capabilities", "provider"] {
        assert!(list["arguments"]
            .as_array()
            .unwrap()
            .iter()
            .any(|arg| arg["long"] == option));
    }
}

fn rejected(f: &Fixture) {
    for args in [vec![], vec!["--json"]] {
        let out = invoke(f.command().args(LIST).args(&args));
        assert_eq!(out.status.code(), Some(1), "{out:?}");
        assert!(!String::from_utf8_lossy(&out.stdout).contains("secret"));
        assert!(!String::from_utf8_lossy(&out.stderr).contains("secret"));
        if args.is_empty() {
            assert!(out.stdout.is_empty());
        } else {
            let value: Value = serde_json::from_slice(&out.stdout).unwrap();
            assert_eq!(value["status"], "failed");
            assert!(value.get("result").is_none());
        }
    }
}

#[test]
fn provider_names_follow_deployment_key_limits() {
    let named = |name: &str| install(&[(&MANIFEST.replace("example", name), BUNDLED)]);
    let limit = format!("0._-{}", "a".repeat(124));
    assert_eq!(report(&named(&limit), &[])[0]["provider"], limit);
    for invalid in ["_start", "-start", ".start", &format!("{limit}a")] {
        rejected(&named(invalid));
    }
}

fn version_input(encoded: &str) -> String {
    let mut manifest: Value = serde_json::from_slice(BUNDLED).unwrap();
    manifest["version"] = json!("VERSION");
    manifest.to_string().replace("VERSION", encoded)
}

fn install_manifest(input: &str) -> Fixture {
    install(&[(MANIFEST, input.as_bytes())])
}

#[test]
fn discovery_preserves_equivalent_version_encodings() {
    let p = "a".repeat(126);
    for encoded in [
        &"a".repeat(128),
        &format!("{p}\u{85}\\ud83d\\ude00"),
        &format!(r"{p}\u0085😀"),
        r"a\u007fb",
        r"a\u0080b",
        r"a\u0085b",
        r"a\u2028b",
        r"a\u2029b",
        r"a\ufeffb",
        r"\\ud83d\\ude00\uD83D\uDE00",
        "a\u{85}b",
        "a\u{2028}b",
        "a\u{2029}b",
    ] {
        let expected: String = serde_json::from_str(&format!(r#""{encoded}""#)).unwrap();
        let providers = report(&install_manifest(&version_input(encoded)), &[]);
        assert_eq!(providers[0]["manifest_version"], expected);
    }
}

#[test]
fn overlong_versions_return_no_results_for_any_encoding() {
    let p = "a".repeat(126);
    for encoded in [
        "a".repeat(129),
        format!(r"{p}a\u0085\u0085"),
        format!("{p}\u{85}\u{85}\\ud83d\\ude00"),
        format!(r"{p}\u0085\u0085\ud83d\ude00"),
        format!(r"{p}\u0085\u0085😀"),
    ] {
        rejected(&install_manifest(&version_input(&encoded)));
    }
}

#[test]
fn malformed_json_and_duplicate_keys_return_no_results() {
    let valid = version_input("1");
    for input in [
        version_input(r"\ud83d"),
        version_input(r"\ude00"),
        version_input(r#"\ud83d\ude00","version":"other"#),
        format!("\u{feff}{valid}"),
        format!("{valid} {{}}"),
        valid.replace(r#""version""#, "version"),
    ] {
        rejected(&install_manifest(&input));
    }
}

#[test]
fn private_values_obey_json_limits_before_projection() {
    let mut manifest: Value = serde_json::from_slice(BUNDLED).unwrap();
    manifest["config"] = json!({"private": "VALUE"});
    let input = |raw: &str| manifest.to_string().replace(r#""VALUE""#, raw);
    let nested = |n| format!("{}0{}", "[".repeat(n), "]".repeat(n));
    let depth = aw_config::MAX_DEPTH - 2;
    let large = "9".repeat(40);
    for value in [
        nested(depth),
        format!(
            r#"["\",{large},",{large}.0,1e40,{},{}]"#,
            i128::MIN,
            u128::MAX
        ),
    ] {
        assert_eq!(
            report(&install_manifest(&input(&value)), &[])[0]["provider"],
            "example"
        );
    }
    for value in [
        nested(depth + 1),
        r#"[{"a":1,"\u0061":2}]"#.into(),
        format!("-{large}"),
        large,
    ] {
        rejected(&install_manifest(&input(&value)));
    }
}

#[test]
fn size_limit_applies_to_the_installed_manifest_alone() {
    let mut manifest: Value = serde_json::from_slice(BUNDLED).unwrap();
    manifest["capabilities"]["unused"] =
        manifest["capabilities"]["tool_output_compression"].clone();
    manifest["capabilities"]["unused"]["config"] = json!({"pad":""});
    let padding = 4_193_703 - manifest.to_string().len();
    manifest["capabilities"]["unused"]["config"]["pad"] = json!("x".repeat(padding));
    let mut bytes = serde_json::to_vec(&manifest).unwrap();
    assert_eq!(bytes.len(), 4_193_703);
    let providers = report(&install(&[(MANIFEST, &bytes)]), &[]);
    assert_eq!(providers[0]["capabilities"][1]["name"], "unused");
    // The raw input fits, but 1e10 expands to 10000000000.0 in JSON.
    manifest["config"] = json!({"n": "NUMBER", "extra": ""});
    let compact = manifest.to_string().replace(r#""NUMBER""#, "1e10");
    let padding = "x".repeat(aw_config::MAX_DOCUMENT_BYTES - compact.len());
    let expanded = compact.replace(r#""extra":"""#, &format!(r#""extra":"{padding}""#));
    assert_eq!(expanded.len(), aw_config::MAX_DOCUMENT_BYTES);
    rejected(&install_manifest(&expanded));
    bytes.resize(4_194_305, b' ');
    rejected(&install(&[(MANIFEST, &bytes)]));
}

#[test]
fn all_capability_batches_check_schema_and_private_templates() {
    let mut manifest: Value = serde_json::from_slice(BUNDLED).unwrap();
    let capability = manifest["capabilities"]["tool_output_compression"].clone();
    for i in 0..256 {
        manifest["capabilities"][format!("entry{i}")] = capability.clone();
    }
    let last = "/capabilities/tool_output_compression";
    let mode = format!("{last}/mode_config/best_effort");
    manifest.pointer_mut(last).unwrap()["mode_config"] =
        json!({"best_effort":{"tools":[{"$shell_tools":{"at":"$input_pointer"}}]}});
    manifest["version"] = json!("a\u{85}😀");
    let f = install_manifest(&manifest.to_string().replace('😀', r"\ud83d\ude00"));
    let providers = report(&f, &[]);
    assert_eq!(providers[0]["manifest_version"], manifest["version"]);
    assert_eq!(providers[0]["capabilities"].as_array().unwrap().len(), 257);
    assert!(invoke(f.command().args(LIST).arg("--quiet"))
        .status
        .success());
    for (path, value) in [
        (format!("{last}/tool_class"), json!("unknown")),
        ("/config".into(), json!([])),
        (mode.clone(), json!(null)),
        (format!("{mode}/tools/0"), json!({"$shell_tools":[] })),
        (
            format!("{mode}/tools/0"),
            json!({"$shell_tools":{}, "secret":1}),
        ),
    ] {
        let mut invalid = manifest.clone();
        *invalid.pointer_mut(&path).unwrap() = value;
        rejected(&install(&[(MANIFEST, invalid.to_string().as_bytes())]));
    }
}

#[test]
fn invalid_or_replaced_manifests_fail_without_partial_output() {
    let mut invalid: Value = serde_json::from_slice(BUNDLED).unwrap();
    invalid["capabilities"]["tool_output_compression"]["mode_config"] = json!({"secret":{}});
    rejected(&install(&[
        ("share/aw/providers/another/capabilities.json", BUNDLED),
        (MANIFEST, invalid.to_string().as_bytes()),
    ]));
    let f = install(&[(MANIFEST, BUNDLED)]);
    let path = f.prefix.join(MANIFEST);
    fs::write(&path, [BUNDLED, b" "].concat()).unwrap();
    rejected(&f);
    fs::remove_file(&path).unwrap();
    rejected(&f);
    symlink(f.bundle.join("payload").join(MANIFEST), &path).unwrap();
    rejected(&f);
}

#[test]
fn discovery_errors_do_not_echo_malformed_inventory_keys() {
    let f = install(&[(MANIFEST, BUNDLED)]);
    let database = f.root.join("package-state/aw/packages/installed.json");
    let data = fs::read_to_string(&database)
        .unwrap()
        .replace("bin/provider", "/secret/program");
    fs::write(database, data).unwrap();
    rejected(&f);
}
