//! Public doctor hints must address the state root that was diagnosed.

use std::collections::BTreeMap;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use anolisa_core::domain::{
    Installation, InstallationScope, LifecycleStatus, OwnedArtifact, ProviderBinding,
};
use anolisa_core::state_store::StateStore;
use anolisa_core::transaction::Transaction;
use anolisa_core::{FileOwner, ObjectKind, OwnedFile, OwnedFileKind};
use anolisa_platform::fs_layout::FsLayout;
use serde_json::Value;

mod common;

const COMPONENT: &str = "fixturetool";

struct DoctorFixture {
    tmp: tempfile::TempDir,
    user: FsLayout,
    system: FsLayout,
}

impl DoctorFixture {
    fn new() -> Self {
        let tmp = tempfile::tempdir().expect("tempdir");
        let root = tmp.path();
        let user = FsLayout::user_with_overrides(
            root.join("home"),
            Some(root.join("data")),
            Some(root.join("config")),
            Some(root.join("state")),
            Some(root.join("cache")),
            Some(root.join("runtime")),
        );
        let system = FsLayout::system(Some(root.join("custom prefix's root")));
        Self { tmp, user, system }
    }

    fn seed_component(&self, layout: &FsLayout, scope: InstallationScope) {
        let preserved_file = layout.bin_dir.join("fixturetool.data");
        std::fs::create_dir_all(&layout.bin_dir).expect("binary dir");
        std::fs::write(&preserved_file, "preserved owned bytes").expect("owned file");
        let mut store = StateStore::empty_for_layout(layout);
        store.upsert(Installation {
            kind: ObjectKind::Component,
            name: COMPONENT.to_string(),
            scope,
            binding: ProviderBinding::Owned {
                artifact: OwnedArtifact {
                    version: "1.0.0".to_string(),
                    distribution_source: None,
                    raw_package: None,
                    manifest_digest: None,
                    files: [layout.bin_dir.join(COMPONENT), preserved_file]
                        .into_iter()
                        .map(|path| OwnedFile {
                            path,
                            owner: FileOwner::Anolisa,
                            sha256: None,
                            kind: OwnedFileKind::File,
                            referent: None,
                            mode: None,
                            capabilities: Vec::new(),
                        })
                        .collect(),
                    services: Vec::new(),
                    external_modified_files: Vec::new(),
                    provisioned_packages: Vec::new(),
                },
            },
            status: LifecycleStatus::Installed,
            installed_at: "2026-11-29T00:00:00Z".to_string(),
            last_operation_id: None,
            subscription_scope: Default::default(),
            enabled_features: Vec::new(),
            health: Vec::new(),
        });
        self.save(layout, &store);
    }

    fn save(&self, layout: &FsLayout, store: &StateStore) {
        std::fs::create_dir_all(&layout.state_dir).expect("state dir");
        store
            .save(&layout.state_dir.join("installed.toml"))
            .expect("save fixture state");
    }

    fn pending_system_operation(&self) {
        Transaction::begin_with_subject(
            "update",
            Some(COMPONENT),
            self.system.state_dir.join("installed.toml"),
            &self.system.state_dir.join("journal"),
        )
        .expect("pending system journal");
    }

    fn run(&self, mode: &str, json: bool, trailing_prefix: bool, selected: bool) -> Output {
        let prefix = self.system.prefix.to_str().expect("UTF-8 fixture prefix");
        let mut args = vec!["--no-color", "--install-mode", mode];
        if json {
            args.push("--json");
        }
        if !trailing_prefix {
            args.extend(["--prefix", prefix]);
        }
        args.push("doctor");
        if selected {
            args.push(COMPONENT);
        }
        if trailing_prefix {
            args.extend(["--prefix", prefix]);
        }
        let root = self.tmp.path();
        let before = snapshot(root);
        let output = common::run_with_path_env(
            &args,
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
            snapshot(root),
            before,
            "doctor must leave files and directories unchanged, including locks and configuration"
        );
        assert_eq!(
            output.status.code(),
            Some(2),
            "damaged installation or pending recovery must fail diagnosis; stdout: {}; stderr: {}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr),
        );
        assert!(output.stderr.is_empty(), "{output:?}");
        output
    }

    fn assert_system_hint(&self, command: &str) {
        assert_eq!(
            capture_hint_argv(command),
            [
                "sudo",
                "anolisa",
                "--install-mode",
                "system",
                "repair",
                COMPONENT,
                "--prefix",
                self.system.prefix.to_str().expect("UTF-8 prefix"),
            ],
            "repair must retain the diagnosed system prefix as one literal shell argument: {command}",
        );
    }
}

fn snapshot(root: &Path) -> BTreeMap<PathBuf, Option<Vec<u8>>> {
    let mut entries = BTreeMap::new();
    for entry in std::fs::read_dir(root).expect("fixture directory") {
        let path = entry.expect("fixture entry").path();
        if path.is_dir() {
            entries.insert(path.clone(), None);
            entries.extend(snapshot(&path));
        } else {
            entries.insert(
                path.clone(),
                Some(std::fs::read(path).expect("fixture bytes")),
            );
        }
    }
    entries
}

fn json(output: &Output) -> Value {
    serde_json::from_slice(&output.stdout)
        .unwrap_or_else(|error| panic!("invalid doctor JSON: {error}; {output:?}"))
}

fn repair_hint(record: &Value) -> &str {
    let fix = record["fix_plan"]
        .as_array()
        .expect("fix plan")
        .iter()
        .find(|fix| fix["action"] == "repair_component")
        .expect("repair suggestion");
    assert_eq!(fix["automatic"], false);
    fix["command"].as_str().expect("repair command")
}

fn capture_hint_argv(hint: &str) -> Vec<String> {
    let tmp = tempfile::tempdir().expect("fake command dir");
    for (name, script) in [
        ("sudo", "#!/bin/sh\nprintf '%s\\0' sudo\nexec \"$@\"\n"),
        ("anolisa", "#!/bin/sh\nprintf '%s\\0' anolisa \"$@\"\n"),
    ] {
        let path = tmp.path().join(name);
        std::fs::write(&path, script).expect("fake command");
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755))
            .expect("executable fake command");
    }
    // Only fixture executables are on PATH: no real sudo or repair can run.
    let output = Command::new("/bin/sh")
        .args(["-c", hint])
        .env_clear()
        .env("PATH", tmp.path())
        .output()
        .expect("parse hint with a shell");
    assert!(output.status.success(), "{output:?}");
    assert!(output.stderr.is_empty(), "{output:?}");
    output
        .stdout
        .split(|byte| *byte == 0)
        .filter(|arg| !arg.is_empty())
        .map(|arg| String::from_utf8(arg.to_vec()).expect("UTF-8 argv"))
        .collect()
}

#[test]
fn system_doctor_json_and_human_hints_keep_the_selected_prefix() {
    let fixture = DoctorFixture::new();
    fixture.seed_component(&fixture.system, InstallationScope::System);
    for trailing_prefix in [false, true] {
        let payload = json(&fixture.run("system", true, trailing_prefix, true));
        let component = &payload["data"]["components"][0];
        assert_eq!(component["scope"], "system");
        assert_eq!(
            component["state_path"].as_str(),
            fixture.system.state_dir.join("installed.toml").to_str()
        );
        let hint = repair_hint(component);
        fixture.assert_system_hint(hint);

        let human = fixture.run("system", false, trailing_prefix, true);
        let stdout = String::from_utf8(human.stdout).expect("human output");
        assert!(stdout.contains("scope=system"), "{stdout}");
        assert!(
            stdout.contains(hint),
            "human output lost repair hint: {stdout}"
        );
    }
}

#[test]
fn user_doctor_hints_address_each_visible_record_root() {
    let fixture = DoctorFixture::new();
    fixture.seed_component(&fixture.system, InstallationScope::System);
    let payload = json(&fixture.run("user", true, false, true));
    let component = &payload["data"]["components"][0];
    assert_eq!(component["active"], true);
    assert_eq!(component["mutable_by_current_invocation"], false);
    fixture.assert_system_hint(repair_hint(component));

    fixture.seed_component(
        &fixture.user,
        InstallationScope::User {
            uid: anolisa_platform::privilege::effective_uid(),
        },
    );
    let payload = json(&fixture.run("user", true, true, true));
    let components = payload["data"]["components"]
        .as_array()
        .expect("components");
    assert_eq!(
        components.len(),
        2,
        "explicit selection includes shadowed state"
    );
    let user = components
        .iter()
        .find(|item| item["scope"] == "user")
        .expect("user record");
    assert_eq!(user["active"], true);
    assert_eq!(user["mutable_by_current_invocation"], true);
    assert_eq!(
        capture_hint_argv(repair_hint(user)),
        ["anolisa", "--install-mode", "user", "repair", COMPONENT],
        "user repair must not inherit the visible system prefix",
    );
    let system = components
        .iter()
        .find(|item| item["scope"] == "system")
        .expect("system record");
    assert_eq!(system["active"], false);
    assert_eq!(system["shadowed_by"], "user");
    assert_eq!(system["mutable_by_current_invocation"], false);
    fixture.assert_system_hint(repair_hint(system));
}

#[test]
fn pending_component_repair_hint_keeps_its_system_prefix() {
    let fixture = DoctorFixture::new();
    fixture.seed_component(&fixture.system, InstallationScope::System);
    fixture.pending_system_operation();
    let payload = json(&fixture.run("user", true, false, true));
    let component = &payload["data"]["components"][0];
    assert!(
        component["findings"]
            .as_array()
            .expect("findings")
            .iter()
            .any(|finding| finding["code"] == "operation_pending")
    );
    fixture.assert_system_hint(repair_hint(component));
    assert!(
        payload["data"].get("recovery_roots").is_none(),
        "component owns its journal recovery hint: {payload}"
    );
}

#[test]
fn standalone_journal_repair_hint_keeps_its_system_prefix() {
    for unavailable_state in [false, true] {
        let fixture = DoctorFixture::new();
        fixture.save(
            &fixture.system,
            &StateStore::empty_for_layout(&fixture.system),
        );
        fixture.pending_system_operation();
        if unavailable_state {
            std::fs::write(
                fixture.system.state_dir.join("installed.toml"),
                "invalid = [",
            )
            .expect("unavailable system state");
        }
        let payload = json(&fixture.run("user", true, true, false));
        assert_eq!(payload["data"]["components"], serde_json::json!([]));
        let roots = payload["data"]["recovery_roots"]
            .as_array()
            .expect("recovery roots");
        assert_eq!(roots.len(), 1);
        assert_eq!(roots[0]["scope"], "system");
        fixture.assert_system_hint(repair_hint(&roots[0]));
    }
}
