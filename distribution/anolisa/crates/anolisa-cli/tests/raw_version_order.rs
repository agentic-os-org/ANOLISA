//! Raw install previews report published versions without panicking on mixed formats.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Output;

use serde_json::Value;

mod common;

const COMPONENT: &str = "fixture-component";
const MIXED_VERSIONS: &[&str] = &[
    "8.0", "2.0.0", "18.0.0", "16.0.0", "15.0", "9.0.0", "7.0.0", "35.0.0", "6.0.0", "28.0", "3.0",
    "40.0", "36.0.0", "14.0.0", "15.0.0", "33.0", "35.0", "39.0.0", "7.0", "23.0.0", "21.0.0",
];
const MIXED_DESCENDING: &str = "9.0.0, 8.0, 7.0.0, 7.0, 6.0.0, 40.0, 39.0.0, 36.0.0, 35.0.0, 35.0, 33.0, 3.0, 28.0, 23.0.0, 21.0.0, 2.0.0, 18.0.0, 16.0.0, 15.0.0, 15.0, 14.0.0";

struct RawRepository {
    root: tempfile::TempDir,
    sandbox: common::ProcessSandbox,
}

impl RawRepository {
    fn new(versions: &[&str]) -> Self {
        let root = tempfile::tempdir().expect("repository fixture");
        let repo = root.path().join("repo/v1");
        let config = root.path().join("config/anolisa");
        fs::create_dir_all(&repo).expect("repository directory");
        fs::create_dir_all(&config).expect("config directory");
        let host = anolisa_env::EnvService::detect();
        let os = host.os;
        let arch = host.arch;
        fs::write(
            config.join("repo.toml"),
            format!(
                "schema_version = 1\ndefault_backend = \"raw\"\n[backends.raw]\nbase_url = \"file://{}\"\n",
                repo.display()
            ),
        )
        .expect("repository config");
        fs::write(
            repo.join("components-v2.toml"),
            format!(
                "schema_version = 2\n[[components]]\nname = \"{COMPONENT}\"\ntargets = [{{ os = \"{os}\", arch = \"{arch}\" }}]\n[[components.backends]]\nkind = \"raw\"\npackage = \"{COMPONENT}\"\n"
            ),
        )
        .expect("component index");
        let mut index = String::from("schema_version = 2\n");
        for version in versions {
            index.push_str(&format!(
                "[[entries]]\ncomponent = \"{COMPONENT}\"\nversion = \"{version}\"\nchannel = \"stable\"\nartifact_type = \"tar_gz\"\nbackend = \"raw\"\nos = \"{os}\"\narch = \"{arch}\"\ninstall_modes = [\"user\", \"system\"]\n"
            ));
        }
        fs::write(repo.join("index-v2.toml"), index).expect("distribution index");
        Self {
            root,
            sandbox: common::ProcessSandbox::new(),
        }
    }

    fn run(&self, json: bool, version: Option<&str>) -> Output {
        let root = self.root.path();
        let prefix = root.join("system");
        let mut arguments = vec![
            "--no-color",
            "--install-mode",
            "user",
            "--prefix",
            prefix.to_str().expect("prefix"),
            "--dry-run",
        ];
        if json {
            arguments.push("--json");
        }
        arguments.extend(["install", COMPONENT, "--backend", "raw", "--no-deps"]);
        if let Some(version) = version {
            arguments.extend(["--version", version]);
        }
        let cache = root.join("cache");
        let before = snapshot(root, &cache);
        let output = self.sandbox.run_with_path_env(
            &arguments,
            &[
                ("HOME", &root.join("home")),
                ("XDG_DATA_HOME", &root.join("data")),
                ("XDG_CONFIG_HOME", &root.join("config")),
                ("XDG_STATE_HOME", &root.join("state")),
                ("XDG_CACHE_HOME", &root.join("cache")),
                ("XDG_RUNTIME_DIR", &root.join("runtime")),
            ],
        );
        assert_eq!(
            snapshot(root, &cache),
            before,
            "preview must not install or run hooks"
        );
        assert!(
            snapshot(&cache, Path::new(""))
                .iter()
                .all(|(path, _)| { !path.to_string_lossy().contains(".tar.gz") }),
            "preview must not download an artifact"
        );
        output
    }
}

fn snapshot(root: &Path, cache: &Path) -> Vec<(PathBuf, Option<Vec<u8>>)> {
    let mut result = Vec::new();
    for each in fs::read_dir(root).expect("fixture directory") {
        let path = each.expect("fixture entry").path();
        // Repository metadata downloads are the preview's only permitted writes.
        if path == cache {
            continue;
        }
        if path.is_dir() {
            result.push((path.clone(), None));
            result.extend(snapshot(&path, cache));
        } else {
            result.push((path.clone(), Some(fs::read(path).expect("fixture bytes"))));
        }
    }
    result.sort();
    result
}

fn json_response(output: &Output, code: i32, command: &str) -> Value {
    assert_eq!(output.status.code(), Some(code), "output: {output:?}");
    let response: Value = serde_json::from_slice(&output.stdout).expect("JSON envelope");
    assert_eq!(response["schema_version"], 1);
    assert_eq!(response["command"], command);
    response
}

fn assert_missing_version(reason: &str, versions: &str) {
    assert!(reason.contains("version '99.0.0'"), "{reason}");
    assert!(
        reason.contains("is not published in the raw repository"),
        "{reason}"
    );
    assert!(reason.contains("nothing was changed"), "{reason}");
    assert!(
        reason.ends_with(&format!("installable versions: {versions}")),
        "{reason}"
    );
}

#[test]
fn mixed_versions_missing_pin_returns_json_refusal_in_lexical_order() {
    let fixture = RawRepository::new(MIXED_VERSIONS);
    let output = fixture.run(true, Some("99.0.0"));
    let response = json_response(&output, 2, "install fixture-component");
    assert!(output.stderr.is_empty());
    assert_eq!(response["ok"], false);
    assert!(response.get("data").is_none());
    assert_eq!(response["error"]["code"], "INVALID_ARGUMENT");
    assert_missing_version(
        response["error"]["reason"].as_str().expect("reason"),
        MIXED_DESCENDING,
    );
}

#[test]
fn mixed_versions_missing_pin_returns_human_refusal_without_panicking() {
    let fixture = RawRepository::new(MIXED_VERSIONS);
    let output = fixture.run(false, Some("99.0.0"));
    assert_eq!(output.status.code(), Some(2), "output: {output:?}");
    assert!(output.stdout.is_empty());
    let stderr = String::from_utf8(output.stderr).expect("human error");
    assert!(stderr.starts_with("error: "), "{stderr}");
    assert!(!stderr.contains("panicked"), "{stderr}");
    assert_missing_version(stderr.trim_end(), MIXED_DESCENDING);
}

#[test]
fn semver_versions_missing_pin_remains_in_numeric_order() {
    let fixture = RawRepository::new(&["2.0.0", "18.0.0", "9.0.0"]);
    let output = fixture.run(true, Some("99.0.0"));
    let response = json_response(&output, 2, "install fixture-component");
    assert!(output.stderr.is_empty());
    assert_eq!(response["ok"], false);
    assert_eq!(response["error"]["code"], "INVALID_ARGUMENT");
    assert_missing_version(
        response["error"]["reason"].as_str().expect("reason"),
        "18.0.0, 9.0.0, 2.0.0",
    );
}

#[test]
fn mixed_versions_existing_pin_remains_a_successful_preview() {
    let fixture = RawRepository::new(MIXED_VERSIONS);
    let output = fixture.run(true, Some("2.0.0"));
    let response = json_response(&output, 0, "install");
    assert_eq!(response["ok"], true);
    assert_eq!(response["data"]["action"], "planned");
    assert_eq!(response["data"]["dry_run"], true);
    assert_eq!(response["data"]["version"], "2.0.0");
    assert_eq!(response["data"]["requested_version"], "2.0.0");
    assert_eq!(response["data"]["resolved_version"], "2.0.0");
}

#[test]
fn mixed_versions_default_remains_the_lexical_maximum() {
    let fixture = RawRepository::new(MIXED_VERSIONS);
    let output = fixture.run(true, None);
    let response = json_response(&output, 0, "install");
    assert_eq!(response["ok"], true);
    assert_eq!(response["data"]["action"], "planned");
    assert_eq!(response["data"]["dry_run"], true);
    assert_eq!(response["data"]["version"], "9.0.0");
}
