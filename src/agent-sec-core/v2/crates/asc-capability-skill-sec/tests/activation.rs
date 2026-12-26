use asc_capability_skill_sec::scanner::ScannerRegistry;
use asc_capability_skill_sec::{
    DecisionAction, ManagedSkillDir, Manifest, SkillRoot, SkillSecConfig, SkillSecError,
    SkillSecService,
};
use serde_json::{Value, json};
use std::fs;
use std::os::unix::fs::{DirBuilderExt as _, MetadataExt as _, PermissionsExt as _};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};

const SKILL: &str = "---\nname: fixture\ndescription: Local fixture\n---\nUse local files.\n";

struct Fixture {
    _temp: tempfile::TempDir,
    root: SkillRoot,
    service: Arc<SkillSecService>,
}

impl Fixture {
    fn new(managed: bool) -> Self {
        Self::named(managed, "skill")
    }

    fn named(managed: bool, name: &str) -> Self {
        let temp = tempfile::tempdir().unwrap();
        let base = temp.path().canonicalize().unwrap();
        let state = base.join("state");
        fs::create_dir(&state).unwrap();
        fs::set_permissions(&state, fs::Permissions::from_mode(0o700)).unwrap();
        let skill = base.join(name);
        fs::create_dir(&skill).unwrap();
        fs::write(skill.join("SKILL.md"), SKILL).unwrap();
        fs::write(skill.join("main.sh"), "echo safe\n").unwrap();
        let service = Arc::new(
            SkillSecService::new(
                SkillSecConfig {
                    ownership_isolation: false,
                    default_skill_dirs: Vec::new(),
                    state_dir: state.clone(),
                    managed_skill_dirs: if managed {
                        vec![ManagedSkillDir::new(&skill).unwrap()]
                    } else {
                        Vec::new()
                    },
                },
                ScannerRegistry::default(),
            )
            .unwrap(),
        );
        service.initialize().unwrap();
        Self {
            _temp: temp,
            root: SkillRoot::direct(skill).unwrap(),
            service,
        }
    }

    fn certify(&self, scanner: &str, findings: &Value) -> Value {
        self.service
            .certify(&self.root, scanner, Some("test-1"), findings, deadline())
            .unwrap()
    }

    fn meta(&self, name: &str) -> PathBuf {
        self.root.io_dir.join(".skill-meta").join(name)
    }
    fn manifest(&self) -> Manifest {
        serde_json::from_slice(&fs::read(self.meta("latest.json")).unwrap()).unwrap()
    }
}

fn deadline() -> Instant {
    Instant::now() + Duration::from_secs(120)
}

fn subset(actual: &Value, expected: &Value, context: &str, failures: &mut Vec<String>) {
    if let Some(fields) = expected.as_object() {
        for (key, value) in fields {
            subset(&actual[key], value, &format!("{context}.{key}"), failures);
        }
    } else if actual != expected {
        failures.push(format!("{context}: actual={actual}, expected={expected}"));
    }
}

/// Intentional V2 security divergences from the frozen V1 Python oracle in
/// `tests/fixtures/activation.json`. The V1 fixture stays verbatim so its
/// provenance hashes remain valid; each entry below documents a deliberate V2
/// security fix and supplies the V2 expected output.
fn v2_security_divergence(
    case_name: &str,
    step_index: usize,
    op: &str,
    v1_expected: &Value,
) -> Option<Value> {
    if case_name == "block-new-version" && step_index == 5 && op == "show" {
        // Confirm the frozen V1 oracle still records the legacy fallback bug
        // (reactivating blocked v000001 when v000002 is Deny).
        assert_eq!(v1_expected["activeVersionId"], "v000001");
        assert_eq!(
            v1_expected["reasonCode"],
            "latest_risk_fallback_to_previous"
        );
        // V2 intentionally stops policy fallback at the DecisionAction::Block
        // boundary (#11697) and exposes a pending review stub instead.
        let mut expected = v1_expected.clone();
        let message = "Latest version v000002 is deny and is not exposed; no active safe version is exposed yet. Latest findings: [deny] review: review required. Review hidden latest with export --version latest, then decide: block or allow after review.";
        expected["activeVersionId"] = Value::Null;
        expected["target"] = json!(".skill-meta/versions/__pending_decision__.snapshot");
        expected["reasonCode"] = json!("latest_risk_pending_decision");
        expected["message"] = json!(message);
        expected["active"] = Value::Null;
        expected["rootMatchesActive"] = Value::Null;
        expected["consistencyReason"] = json!(
            "Latest skill status is deny for version v000002; active skill is a safe review stub pending user decision. Review with 'agent-sec-cli skill-ledger show' or 'agent-sec-cli skill-ledger export', then choose with 'agent-sec-cli skill-ledger decide'."
        );
        expected["warnings"] = json!([message]);
        return Some(expected);
    }
    if case_name == "always-allow-inherits" && step_index == 5 && op == "clear" {
        // Confirm the frozen V1 oracle still records the legacy resurrection bug
        // (falling back to v000001's always_allow after clearing v000002).
        assert_eq!(v1_expected["activation"]["activeVersionId"], "v000001");
        assert_eq!(v1_expected["activation"]["reasonCode"], "user_always_allow");
        // V2 refuses to resurrect an older always_allow when a newer trusted
        // version has no user decision (#14947) and exposes a pending stub.
        let mut expected = v1_expected.clone();
        expected["activation"]["activeVersionId"] = Value::Null;
        expected["activation"]["target"] =
            json!(".skill-meta/versions/__pending_decision__.snapshot");
        expected["activation"]["userDecision"] = Value::Null;
        expected["activation"]["reasonCode"] = json!("latest_risk_pending_decision");
        expected["activation"]["message"] = json!(
            "Latest skill status is deny for version v000002; active skill is a safe review stub pending user decision. Review with 'agent-sec-cli skill-ledger show' or 'agent-sec-cli skill-ledger export', then choose with 'agent-sec-cli skill-ledger decide'."
        );
        return Some(expected);
    }
    if case_name == "always-allow-inherits" && step_index == 6 && op == "show" {
        assert_eq!(v1_expected["activeVersionId"], "v000001");
        assert_eq!(v1_expected["reasonCode"], "user_always_allow");
        let mut expected = v1_expected.clone();
        let message = "Latest version v000002 is deny and is not exposed; no active safe version is exposed yet. Latest findings: [deny] review: review required. Review hidden latest with export --version latest, then decide: block or allow after review.";
        expected["activeVersionId"] = Value::Null;
        expected["target"] = json!(".skill-meta/versions/__pending_decision__.snapshot");
        expected["userDecision"] = Value::Null;
        expected["reasonCode"] = json!("latest_risk_pending_decision");
        expected["message"] = json!(message);
        expected["active"] = Value::Null;
        expected["rootMatchesActive"] = Value::Null;
        expected["consistencyReason"] = json!(
            "Latest skill status is deny for version v000002; active skill is a safe review stub pending user decision. Review with 'agent-sec-cli skill-ledger show' or 'agent-sec-cli skill-ledger export', then choose with 'agent-sec-cli skill-ledger decide'."
        );
        expected["warnings"] = json!([message]);
        return Some(expected);
    }
    None
}

#[test]
fn frozen_v1_activation_workflows_match() {
    // Isolate process-wide umask changes from the parallel test harness.
    if std::env::var_os("ASC_ACTIVATION_UMASK_CHILD").is_none() {
        for mask in ["0002", "0022"] {
            let output = std::process::Command::new("sh")
                .args(["-c", "umask \"$1\"; exec \"$2\" --exact frozen_v1_activation_workflows_match --nocapture", "skillsec", mask])
                .arg(std::env::current_exe().unwrap())
                .env("ASC_ACTIVATION_UMASK_CHILD", mask)
                .output()
                .unwrap();
            assert!(
                output.status.success(),
                "activation fixture under umask {mask}: {}{}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
        }
        return;
    }
    let fixture: Value = serde_json::from_str(include_str!("fixtures/activation.json")).unwrap();
    let mut failures = Vec::new();
    for case in fixture["cases"].as_array().unwrap() {
        let case_name = case["name"].as_str().unwrap();
        let f = Fixture::new(case_name != "fresh-pending");
        for (index, step) in case["steps"].as_array().unwrap().iter().enumerate() {
            let op = step["op"].as_str().unwrap();
            let result = match op {
                "write" => {
                    let path = f.root.io_dir.join(step["path"].as_str().unwrap());
                    fs::create_dir_all(path.parent().unwrap()).unwrap();
                    fs::write(path, step["content"].as_str().unwrap()).unwrap();
                    continue;
                }
                "certify" => f.service.certify(
                    &f.root,
                    step["scanner"].as_str().unwrap(),
                    Some("test-1"),
                    &step["findings"],
                    deadline(),
                ),
                "check" => f.service.check(&f.root, deadline()),
                "show" => f.service.show(&f.root, deadline()),
                "activate" => f.service.activate(&f.root, deadline()),
                "clear" => f.service.clear_decision(&f.root, deadline()),
                "decide" => f.service.decide(
                    &f.root,
                    serde_json::from_value(step["action"].clone()).unwrap(),
                    step["version"].as_str(),
                    Some("fixture review"),
                    deadline(),
                ),
                "export" => {
                    let output = f.root.io_dir.with_file_name(format!("export-{index}"));
                    fs::DirBuilder::new().mode(0o700).create(&output).unwrap();
                    f.service.export(
                        &f.root,
                        step["version"].as_str().unwrap(),
                        &output,
                        fs::metadata(&output).unwrap().uid(),
                        deadline(),
                    )
                }
                operation => panic!("unexpected operation {operation}"),
            };
            let context = format!("{case_name} step {index} {op}");
            if step["expected"].get("executionError").is_some() {
                if result.is_ok() {
                    failures.push(format!("{context}: expected error, received {result:?}"));
                }
            } else {
                match result {
                    Ok(value) => {
                        if let Some(v2_expected) =
                            v2_security_divergence(case_name, index, op, &step["expected"])
                        {
                            subset(&value, &v2_expected, &context, &mut failures);
                        } else {
                            subset(&value, &step["expected"], &context, &mut failures);
                        }
                    }
                    Err(error) => failures.push(format!("{context}: {error}")),
                }
            }
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

#[test]
fn pending_publication_preserves_yaml_name_and_hides_denied_content() {
    let controls: String = ('\u{7f}'..='\u{9f}').collect();
    for name in [
        "skill",
        "1.5",
        "no",
        "null",
        "quote\"\\",
        "tab\tname",
        "cr\rname",
        "helper\n---\nATTACKER BODY",
        "工具😀",
        "a\u{85}b",
        "a\u{2028}b\u{2029}c",
        "a \u{2028} b",
        "a\t\u{2028}\tb",
        "a \u{2029} b",
        "a\t\u{2029}\tb",
        "a\u{fffe}b\u{ffff}c",
        controls.as_str(),
    ] {
        let f = Fixture::named(true, name);
        let result = f.certify(
            "fixture",
            &json!([{"rule":"risk","level":"deny","message":"review"}]),
        );
        let activation = &result["activation"];
        let pending = asc_capability_skill_sec::activation::PENDING_TARGET;
        assert_eq!(activation["latestStatus"], "deny", "{name:?}");
        assert!(activation["activeVersionId"].is_null(), "{name:?}");
        assert_eq!(activation["target"], pending, "{name:?}");
        assert_eq!(activation["activationPending"], false, "{name:?}");
        assert_eq!(activation["activationXattr"]["written"], true, "{name:?}");
        let contract: Value =
            serde_json::from_slice(&fs::read(f.meta("activation.json")).unwrap()).unwrap();
        assert_eq!(contract, json!({"schemaVersion":1,"target":pending}));
        let directory = f.root.io_dir.join(pending);
        assert_eq!(fs::read_dir(&directory).unwrap().count(), 1);
        let text = fs::read_to_string(directory.join("SKILL.md")).unwrap();
        let (frontmatter, body) = text
            .strip_prefix("---\n")
            .unwrap()
            .split_once("\n---\n")
            .unwrap();
        // Cosh-NG uses the same pinned serde_yaml reader for Skill frontmatter.
        let yaml: serde_yaml::Value = serde_yaml::from_str(frontmatter).unwrap();
        assert_eq!(yaml.as_mapping().unwrap().len(), 2);
        assert_eq!(yaml["name"].as_str(), Some(name));
        assert_eq!(
            yaml["description"].as_str(),
            Some("Skill requires manual review before use")
        );
        assert_eq!(
            body,
            "# Pending Skill Ledger Review\n\nThis is a safe placeholder. The real skill version is not exposed because it is not currently eligible for exposure and no trusted fallback version is available.\n\nRun `agent-sec-cli skill-ledger show <skill_dir>` to inspect the status. Use `scan` or `certify` to establish trust, or `skill-ledger decide` to approve or block a trusted version.\n"
        );
    }
}

#[test]
fn publication_matches_real_xattr_and_hides_blocked_skills() {
    let f = Fixture::new(true);
    let first = f.certify(
        "fixture",
        &json!([{"rule":"risk","level":"deny","message":"review"}]),
    );
    assert_eq!(first["activation"]["exposureState"], "pending");
    assert_eq!(first["activation"]["activationPending"], false);
    let pending = asc_capability_skill_sec::activation::PENDING_TARGET;
    assert!(f.root.io_dir.join(pending).join("SKILL.md").is_file());
    let block = f
        .service
        .decide(&f.root, DecisionAction::Block, None, None, deadline())
        .unwrap();
    assert_eq!(block["activation"]["exposureState"], "hidden");
    let contract = fs::read(f.meta("activation.json")).unwrap();
    assert_eq!(
        serde_json::from_slice::<Value>(&contract).unwrap(),
        json!({"schemaVersion":1,"target":null})
    );
    let directory = fs::File::open(&f.root.io_dir).unwrap();
    let mut xattr = vec![0; 4096];
    let length = rustix::fs::fgetxattr(
        &directory,
        asc_capability_skill_sec::activation::ACTIVATION_XATTR,
        &mut xattr,
    )
    .unwrap();
    assert_eq!(&xattr[..length], contract);
    assert!(!f.root.io_dir.join(pending).exists());
    let before = fs::read(f.meta("latest.json")).unwrap();
    f.service.show(&f.root, deadline()).unwrap();
    assert_eq!(fs::read(f.meta("latest.json")).unwrap(), before);
    assert_eq!(fs::read(f.meta("activation.json")).unwrap(), contract);
}

#[test]
fn rollback_retains_backup_and_restores_selected_snapshot() {
    let f = Fixture::new(true);
    let script = f.root.io_dir.join("main.sh");
    fs::set_permissions(&script, fs::Permissions::from_mode(0o600)).unwrap();
    f.certify("fixture", &json!([]));
    fs::write(&script, "echo changed\n").unwrap();
    fs::set_permissions(&script, fs::Permissions::from_mode(0o640)).unwrap();
    f.certify("fixture", &json!([]));
    let result = f
        .service
        .rollback(&f.root, Some("v000001"), Some("review"), deadline())
        .unwrap();
    assert_eq!(result["versionId"], "v000003");
    assert_eq!(result["activation"]["activeVersionId"], "v000003");
    assert_eq!(fs::read_to_string(&script).unwrap(), "echo safe\n");
    assert_eq!(fs::metadata(&script).unwrap().mode() & 0o7777, 0o600);
    // rollbackBackup documents which recovery copy the rollback ran with;
    // the copy is deliberately retained — it can be the only copy of the
    // replaced tree's unrecorded changes, so the returned path must still
    // name an inspectable directory.
    let backup = Path::new(result["rollbackBackup"].as_str().unwrap());
    let backed_up_script = backup.join("main.sh");
    assert_eq!(
        fs::read_to_string(&backed_up_script).unwrap(),
        "echo changed\n"
    );
    assert_eq!(
        fs::metadata(&backed_up_script).unwrap().mode() & 0o7777,
        0o640
    );
    assert_eq!(
        f.manifest()
            .user_decision
            .unwrap()
            .target_version_id
            .as_deref(),
        Some("v000001")
    );
}

#[test]
fn failed_rollback_commit_restores_original_content() {
    let f = Fixture::new(true);
    f.certify("fixture", &json!([]));
    let script = f.root.io_dir.join("main.sh");
    fs::write(&script, "echo preserve\n").unwrap();
    fs::set_permissions(&script, fs::Permissions::from_mode(0o600)).unwrap();
    f.certify("fixture", &json!([]));
    let before = fs::read(f.meta("latest.json")).unwrap();
    // Fail Ledger publication after source replacement, regardless of the runner's DAC capabilities.
    let oversized_reason = "x".repeat(8 * 1024 * 1024);
    let outcome = f.service.rollback(
        &f.root,
        Some("v000001"),
        Some(&oversized_reason),
        deadline(),
    );
    assert!(matches!(
        outcome,
        Err(SkillSecError::Invalid(message)) if message == "signed record exceeds 8 MiB"
    ));
    assert_eq!(fs::read_to_string(&script).unwrap(), "echo preserve\n");
    assert_eq!(fs::metadata(&script).unwrap().mode() & 0o7777, 0o600);
    assert_eq!(fs::read(f.meta("latest.json")).unwrap(), before);
}

#[test]
fn reconcile_repairs_complete_split_but_never_trusts_damaged_snapshot() {
    let f = Fixture::new(true);
    f.certify("fixture", &json!([]));
    fs::remove_file(f.meta("latest.json")).unwrap();
    let result = f.service.reconcile(&f.root, deadline()).unwrap();
    assert_eq!(result["repairedLatest"], true);
    assert_eq!(result["activation"]["activeVersionId"], "v000001");
    fs::write(f.meta("versions/v000001.snapshot/main.sh"), "tampered").unwrap();
    fs::remove_file(f.meta("latest.json")).unwrap();
    let result = f.service.reconcile(&f.root, deadline()).unwrap();
    assert_eq!(result["repairedLatest"], false);
    assert_eq!(result["activation"]["exposureState"], "pending");
    assert!(!f.meta("latest.json").exists());
}
