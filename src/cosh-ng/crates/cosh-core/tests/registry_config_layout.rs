//! Auth persistence edits semantic AI tables without changing unrelated TOML.

use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::AsyncWriteExt;

const PRESERVED: &str = r#"# Preserve these unrelated settings and their comments.
[hooks] # hook header comment
enabled = false # keep this comment
description = """
[ai]
[ai.providers.not_a_table]
"""
literal = '''
[[ai.providers.also_not_a_table]]
'''
[aider] # a similar name is not the AI table
enabled = true
["ai.providers.shadow"]
value = "a quoted dot is part of this unrelated root key"
"#;

struct Fixture {
    directory: tempfile::TempDir,
    home: PathBuf,
    workspace: PathBuf,
    config: PathBuf,
}

impl Fixture {
    fn new(content: &str) -> Self {
        let directory = tempfile::tempdir().unwrap();
        let home = directory.path().join("home");
        let workspace = directory.path().join("workspace");
        std::fs::create_dir_all(home.join(".copilot-shell")).unwrap();
        std::fs::create_dir(&workspace).unwrap();
        let config = home.join(".copilot-shell/config.toml");
        std::fs::write(&config, content).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(
                home.join(".copilot-shell"),
                std::fs::Permissions::from_mode(0o700),
            )
            .unwrap();
            std::fs::set_permissions(&config, std::fs::Permissions::from_mode(0o600)).unwrap();
        }
        Self {
            directory,
            home,
            workspace,
            config,
        }
    }

    fn request(&self, action: &str, provider_id: &str, guarded: bool) -> Value {
        let request = json!({
            "type": "registry_request",
            "request_id": "layout-test",
            "domain": "auth",
            "action": action,
            "params": {"provider_id": provider_id, "guarded_writes": guarded}
        });
        let mut command = Command::new(env!("CARGO_BIN_EXE_cosh-core"));
        command
            .arg("--registry")
            .env_clear()
            .env("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
            .env("HOME", &self.home)
            .env("TMPDIR", self.directory.path())
            .env("COSH_LOG", "off")
            .env("RUST_LOG", "off")
            .env("COSH_AUDIT_DIR", self.directory.path().join("audit"))
            .current_dir(&self.workspace)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        let output = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(async {
                let mut child = tokio::process::Command::from(command)
                    .kill_on_drop(true)
                    .spawn()
                    .unwrap();
                let mut stdin = child.stdin.take().unwrap();
                tokio::time::timeout(Duration::from_secs(15), async move {
                    stdin
                        .write_all(format!("{request}\n").as_bytes())
                        .await
                        .unwrap();
                    drop(stdin);
                    child.wait_with_output().await.unwrap()
                })
                .await
                .expect("registry request exceeded its deadline")
            });
        assert!(
            output.status.success(),
            "registry exited unsuccessfully: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        let response: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(response["type"], "registry_response");
        assert_eq!(response["request_id"], "layout-test");
        response
    }

    fn text(&self) -> String {
        std::fs::read_to_string(&self.config).unwrap()
    }
}

fn expected_activation(original: &str, provider_id: &str) -> toml::Table {
    let mut document: toml::Table = toml::from_str(original).unwrap();
    let ai = document.get_mut("ai").unwrap().as_table_mut().unwrap();
    let model = ai["providers"][provider_id]["model"].clone();
    ai.insert("active_provider".into(), provider_id.into());
    ai.insert("active_model".into(), model);
    document
}

fn assert_activation(fixture: &Fixture, expected: &toml::Table, provider_id: &str, guarded: bool) {
    let response = fixture.request("activate", provider_id, guarded);
    assert_eq!(response["success"], true, "{response}");
    assert_eq!(response["data"]["active_provider"], provider_id);
    let text = fixture.text();
    let actual: toml::Table = toml::from_str(&text)
        .unwrap_or_else(|error| panic!("activation persisted invalid TOML: {error}"));
    // Canonical TOML also compares non-finite floats: NaN cannot use PartialEq.
    assert_eq!(
        toml::to_string(&actual).unwrap(),
        toml::to_string(expected).unwrap()
    );
    assert!(text.contains(PRESERVED));
}

#[test]
fn activation_replaces_equivalent_ai_table_headers() {
    for (root, provider, provider_id) in [
        ("[ai]", "[ai.providers.one]", "one"),
        ("[ ai ]", "[ ai . providers . one ]", "one"),
        ("[\"ai\"]", "[\"ai\" . providers.one]", "one"),
        ("['ai']", "['ai'.'providers'.'one']", "one"),
        (r#"["\u0061i"]"#, r#"["\u0061i".providers.one]"#, "one"),
        (
            "[ai] # AI header comment",
            "[\"ai\".providers.\"one.with.dot\"] # provider header comment",
            "one.with.dot",
        ),
    ] {
        let original = format!(
            "{root}\nactive_provider = \"{provider_id}\"\n{provider}\ntype = \"openai\"\nmodel = \"model-one\"\n{PRESERVED}"
        );
        let expected = expected_activation(&original, provider_id);
        for guarded in [false, true] {
            let fixture = Fixture::new(&original);
            for _ in 0..2 {
                assert_activation(&fixture, &expected, provider_id, guarded);
            }
        }
    }
}

#[test]
fn activation_distinguishes_ai_values_from_table_headers() {
    for extra in [
        "extra_params = [\n[\"hooks\"],\n[\"ai\"],\n[1, 2],\n]\n",
        "[ai.providers.one.extra_params]\nbanner = \"\"\"\n[hooks]\n[\"ai\"]\n\"\"\"\nliteral = '''\n[[ai.providers.unrelated]]\n'''\n",
    ] {
        let original = format!(
            "[ai.providers.one]\ntype = \"openai\"\nmodel = \"model-one\"\n{extra}{PRESERVED}"
        );
        let expected = expected_activation(&original, "one");
        for guarded in [false, true] {
            let fixture = Fixture::new(&original);
            for _ in 0..2 {
                assert_activation(&fixture, &expected, "one", guarded);
            }
        }
    }
}

#[test]
fn activation_preserves_non_ai_nested_arrays() {
    let nested = r#"[diagnostics] # unrelated array settings
nested = [
["ai"], # an array element, not a table header
[
    ["hooks"],
    ["ai.providers.shadow"],
],
]
"#;
    let original = format!(
        "{nested}[\"ai\"]\nactive_provider = \"one\"\n[\"ai\".providers.one]\ntype = \"openai\"\nmodel = \"model-one\"\n{PRESERVED}"
    );
    let expected = expected_activation(&original, "one");
    for guarded in [false, true] {
        let fixture = Fixture::new(&original);
        for _ in 0..2 {
            assert_activation(&fixture, &expected, "one", guarded);
            assert!(fixture.text().contains(nested));
        }
    }
}

#[test]
fn activation_preserves_ai_arrays_of_tables_without_duplicating_entries() {
    for arrays in [
        "[[\"ai\" . saved_profiles]]\nname = \"first\"\n[[\"ai\" . saved_profiles]]\nname = \"second\"\n",
        "[[\"ai\" . providers.one.extra_params.policies]]\nname = \"first\"\n[[\"ai\" . providers.one.extra_params.policies]]\nname = \"second\"\n",
    ] {
        let original = format!(
            "[ai]\nactive_provider = \"one\"\n[ai.providers.one]\ntype = \"openai\"\nmodel = \"model-one\"\n{arrays}{PRESERVED}"
        );
        let expected = expected_activation(&original, "one");
        for guarded in [false, true] {
            let fixture = Fixture::new(&original);
            for _ in 0..2 {
                assert_activation(&fixture, &expected, "one", guarded);
            }
        }
    }
}

#[test]
fn activation_preserves_non_ai_nan_and_its_comment() {
    let original = format!(
        "[ai.providers.one]\ntype = \"openai\"\nmodel = \"model-one\"\n{PRESERVED}\n[diagnostics]\nsample = nan # preserve this NaN setting\n"
    );
    let expected = expected_activation(&original, "one");
    for guarded in [false, true] {
        let fixture = Fixture::new(&original);
        assert_activation(&fixture, &expected, "one", guarded);
        let text = fixture.text();
        assert!(text.contains("sample = nan # preserve this NaN setting\n"));
        let saved: toml::Table = toml::from_str(&text).unwrap();
        assert!(saved["diagnostics"]["sample"].as_float().unwrap().is_nan());
    }
}

#[test]
fn unsupported_root_ai_layouts_are_updated_or_refused_without_writing() {
    for ai in [
        "ai = { active_provider = \"one\", providers = { one = { type = \"openai\", model = \"model-one\" } } }\n",
        "ai.active_provider = \"one\"\nai.providers.one.type = \"openai\"\nai.providers.one.model = \"model-one\"\n",
    ] {
        let original = format!("{ai}{PRESERVED}");
        let expected = expected_activation(&original, "one");
        for guarded in [false, true] {
            let fixture = Fixture::new(&original);
            let response = fixture.request("activate", "one", guarded);
            if response["success"] == true {
                assert_activation(&fixture, &expected, "one", guarded);
            } else {
                let error = response["error"].as_str().unwrap();
                assert!(error.contains("persist config"), "{response}");
                assert_eq!(fixture.text(), original);
            }
        }
    }
}

#[test]
fn auth_mutation_refuses_invalid_existing_toml() {
    let original = format!("[ai.providers.one]\nmodel = \"unterminated\n{PRESERVED}");
    for guarded in [false, true] {
        let fixture = Fixture::new(&original);
        // Delete reaches persistence even when startup could not load the provider.
        let response = fixture.request("delete", "one", guarded);
        assert_eq!(response["success"], false, "{response}");
        assert!(response["error"].as_str().unwrap().contains("TOML"));
        assert_eq!(fixture.text(), original);
    }
}
