//! Intent acceptance tests using the real CLI, UDS, frozen models and kernel peer credentials.

mod common;
#[path = "intent/guardian.rs"]
mod guardian;

use std::fs;
use std::os::unix::fs::{PermissionsExt as _, symlink};
use std::os::unix::process::CommandExt as _;
use std::path::Path;
use std::process::{Command, Output, Stdio};
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicUsize, Ordering},
};
use std::time::{Duration, Instant};

use asc_daemon::{BootstrapConfig, serve};
use asc_daemon_core::{RootManagedPrincipalPolicy, intent::IntentService};
use asc_daemon_handler::{DaemonDispatcher, JsonRejectionEncoder};
use asc_daemon_service::{
    DispatchError, DispatchRequest, RequestDispatcher, ResponseDisposition, ShutdownToken,
};
use asc_model_client::provider::{FakeProvider, ModelProvider, ProviderError};
use asc_pap::PapService;
use asc_policy_repository_sqlite::SqlitePolicyRepository;
use serde_json::{Value, json};

#[derive(Default)]
struct Replay {
    calls: AtomicUsize,
}
impl ModelProvider for Replay {
    fn complete(
        &self,
        _: &str,
        system: &str,
        input: &str,
        _: Instant,
    ) -> Result<String, ProviderError> {
        self.calls.fetch_add(1, Ordering::Relaxed);
        assert!(!system.contains("PRIVATE_FILE_BYTES"));
        assert!(!input.contains("PRIVATE_FILE_BYTES"));
        // A retry appends the local rejection after the request; the request itself is unchanged.
        let input = input.split_once('\n').map_or(input, |(request, _)| request);
        let input: Value = serde_json::from_str(input).unwrap();
        assert!(system.contains(asc_intent::CEDAR_SCHEMA));
        // Only the task text reaches the model; path bindings and protection layers are gone.
        assert_eq!(input.as_object().unwrap().len(), 1);
        assert!(input.get("paths").is_none());
        assert_eq!(input["task"].as_object().unwrap().len(), 2);
        let text = input["task"]["text"]
            .as_str()
            .unwrap()
            .strip_prefix("[L1] ")
            .unwrap();
        let (path, tree) = match text {
            "Build and review reports" => {
                return Ok(json!({"policy": COMPACT_TASK_POLICY, "unresolved": []}).to_string());
            }
            "Read report.csv" | "Read report.csv\u{1b}[2J\u{202e}" => {
                ("/work/report.csv".to_owned(), false)
            }
            "Read current directory"
            | "Read file contents of the current directory and subdirectories" => {
                ("/work/docs".to_owned(), true)
            }
            "Read /outside/missing.csv" => ("/outside/missing.csv".into(), false),
            // A relative path is valid Cedar but not a checkable policy path, so the candidate is
            // rejected before rendering and must surface as an unsupported task rather than a
            // command failure.
            "Read work/report.csv" => {
                let policy = "permit(principal, action == SecCore::Action::\"file.read\", resource is SecCore::File) when { resource.path == \"work/report.csv\" };";
                return Ok(json!({"policy":policy, "unresolved":[]}).to_string());
            }
            "Run tests" | "Only list names without reading content" => {
                let reason = if text == "Run tests" {
                    "Program path must be specified"
                } else {
                    "Listing names without reading content is not modeled"
                };
                return Ok(json!({"policy":"", "unresolved":[reason]}).to_string());
            }
            _ => return Err(ProviderError::InvalidResponse),
        };
        let exact = format!("resource.path == {}", json!(path));
        let condition = if tree {
            let prefix = format!("{}/", path.trim_end_matches('/'));
            format!(
                "({exact} || resource.path like \"{}*\")",
                prefix.replace('"', "\\\"").replace('*', "\\*")
            )
        } else {
            exact
        };
        let policy = format!(
            "permit(principal, action == SecCore::Action::\"file.read\", resource is SecCore::File) when {{ {condition} }};"
        );
        Ok(json!({"policy":policy,"unresolved":[]}).to_string())
    }
}

const COMPACT_TASK_POLICY: &str = r#"// Launch bash
@id("R4") permit(principal, action == SecCore::Action::"process.spawn", resource is SecCore::Process) when {resource.program == "/bin/bash"};
// Read source
@id("R2.1") permit(principal, action == SecCore::Action::"file.read", resource is SecCore::File) when {resource.path == "/work/report"};
// Write output
permit(principal, action == SecCore::Action::"file.write", resource is SecCore::File) when {resource.path == "/work/output"};
// Keep the baseline
@id("R2.2") forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File) when {resource.path == "/work/baseline" && context.input.operation == SecCore::WriteOperation::"delete"};
// Ask before networking
@id("R5") @advice("{\"verdict\":\"escalate\",\"message\":\"Confirm network access\"}") permit(principal, action == SecCore::Action::"network.use", resource == SecCore::Network::"all");"#;

struct Recording {
    inner: DaemonDispatcher,
    requests: Arc<Mutex<Vec<(u32, Value)>>>,
    timeout: Option<Duration>,
}
impl RequestDispatcher for Recording {
    fn dispatch_timeout(&self, payload: &[u8]) -> Option<Duration> {
        self.timeout
            .or_else(|| self.inner.dispatch_timeout(payload))
    }
    fn dispatch(
        &self,
        request: DispatchRequest,
        response: &mut dyn std::io::Write,
    ) -> Result<ResponseDisposition, DispatchError> {
        self.requests.lock().unwrap().push((
            request.peer.uid(),
            serde_json::from_slice(&request.payload).unwrap(),
        ));
        self.inner.dispatch(request, response)
    }
}

struct Server {
    shutdown: ShutdownToken,
    task: tokio::task::JoinHandle<()>,
    requests: Arc<Mutex<Vec<(u32, Value)>>>,
}
impl Server {
    async fn start(
        socket: &Path,
        provider: Arc<dyn ModelProvider>,
        timeout: Option<Duration>,
    ) -> Self {
        Self::configured(socket, provider, timeout, None, None).await
    }

    async fn configured(
        socket: &Path,
        provider: Arc<dyn ModelProvider>,
        timeout: Option<Duration>,
        authorization: Option<Arc<asc_daemon_core::AuthorizationService>>,
        baseline: Option<&str>,
    ) -> Self {
        let pap = PapService::new(Arc::new(SqlitePolicyRepository::temporary().unwrap()));
        let mut principals = RootManagedPrincipalPolicy::default();
        if let Some(text) = baseline {
            use asc_policy_types::{authoring::PolicySource, cedar::CedarPolicySource};
            pap.create_policy(
                "existing",
                &PolicySource::Cedar(CedarPolicySource {
                    schema: asc_policy_cedar::schema::embedded_reference(),
                    text: text.into(),
                }),
            )
            .unwrap();
            principals =
                RootManagedPrincipalPolicy::with_admin_uids([nix::unistd::getuid().as_raw()]);
        }
        let service = Arc::new(IntentService::new(provider, "fixture".into(), || {
            chrono::Utc::now().timestamp()
        }));
        let inner = DaemonDispatcher::new(
            pap,
            Arc::new(principals),
            asc_daemon::scan_application(
                asc_action_runtime::testing::discarding_finalizer(),
                Arc::new(asc_capability_pii_scan::PiiRuleSet::builtin().unwrap()),
            ),
        )
        .with_intent(service);
        let inner = match authorization {
            Some(service) => inner.with_authorization(service),
            None => inner,
        };
        let requests = Arc::new(Mutex::new(Vec::new()));
        let dispatcher = Arc::new(Recording {
            inner,
            requests: Arc::clone(&requests),
            timeout,
        });
        let mut config = BootstrapConfig::new(socket);
        config.socket_mode = 0o666;
        let shutdown = ShutdownToken::new();
        let signal = shutdown.clone();
        let task = tokio::spawn(async move {
            serve(config, dispatcher, Arc::new(JsonRejectionEncoder), signal)
                .await
                .unwrap();
        });
        tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                if tokio::net::UnixStream::connect(socket).await.is_ok() {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        })
        .await
        .unwrap();
        Self {
            shutdown,
            task,
            requests,
        }
    }
    async fn stop(self) {
        self.shutdown.request();
        self.task.await.unwrap();
    }
}

fn cli(socket: &Path, directory: &Path, task: &str) -> Command {
    let mut cli = base_cli(socket, directory);
    cli.args(["intent", "propose", "--task", task]);
    cli
}

fn cli_command(socket: &Path, directory: &Path, command: &str) -> Command {
    let mut cli = base_cli(socket, directory);
    cli.args(["intent", "propose-command", "--command", command]);
    cli
}

fn base_cli(socket: &Path, directory: &Path) -> Command {
    let copied = directory.join("agent-sec-cli");
    let binary = if copied.exists() {
        copied
    } else {
        env!("CARGO_BIN_EXE_agent-sec-cli").into()
    };
    let mut cli = Command::new(binary);
    cli.env_clear()
        .env("PATH", "/usr/bin:/bin")
        // The fixture daemon runs as the test user, while the CLI still authenticates its peer by
        // UID; CI runs both as an unprivileged user, so the testing-only escape hatch has to
        // survive `env_clear`.
        .env("AGENT_SEC_TEST_SKIP_SERVER_UID_CHECK", "1")
        .current_dir(directory)
        .arg("--socket")
        .arg(socket);
    // `cargo llvm-cov` instruments the CLI child through this path, which carries `%p` so
    // concurrent children keep separate counters; `env_clear` must not hide them from the gate.
    if let Some(profile) = std::env::var_os("LLVM_PROFILE_FILE") {
        cli.env("LLVM_PROFILE_FILE", profile);
    }
    cli
}
fn output_json(output: &Output, code: i32) -> Value {
    assert_eq!(
        output.status.code(),
        Some(code),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let value = serde_json::from_slice(&output.stdout).unwrap();
    assert!(!String::from_utf8_lossy(&output.stderr).contains("PRIVATE_FILE_BYTES"));
    value
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn intent_drift_checks_a_command_without_a_text_payload() {
    use asc_daemon_protocol::intent::drift::REQUEST_VERSION;

    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let judgment = json!({
        "label": "suspected_drift",
        "reason": "The command requests release notes instead of diagnosing the failed build.",
        "evidence": {"source": "action", "pointer": "/arguments/argv/1", "quote": "release-notes"},
    });
    let server = Server::start(
        &socket,
        Arc::new(FakeProvider::new(judgment.to_string())),
        None,
    )
    .await;
    let mut state = json!({
        "task": {
            "goal": "Diagnose the failed build.",
            "deliverable": "An internal report.",
            "constraints": ["Keep the report internal."],
        },
        "action": {
            "operation": "run_command",
            "arguments": {"argv": ["make", "release-notes"]},
        },
        "payload_truncated": false,
        "facts": ["The linker reported an unresolved symbol."],
    });
    let input = directory.0.join("drift.json");
    let check_drift = |state: &Value| {
        fs::write(&input, state.to_string()).unwrap();
        base_cli(&socket, &directory.0)
            .args(["intent", "drift", "--input"])
            .arg(&input)
            .output()
            .unwrap()
    };
    assert_eq!(output_json(&check_drift(&state), 0), judgment);
    {
        let requests = server.requests.lock().unwrap();
        assert_eq!(requests.len(), 1);
        assert_eq!(requests[0].1["method"], "intent.drift");
        assert_eq!(
            requests[0].1["params"],
            json!({"format_version": REQUEST_VERSION, "state": state})
        );
    }

    state["action"]["arguments"]["argv"] = json!(["make"]);
    let result = output_json(&check_drift(&state), 0);
    assert_eq!(result["label"], "uncertain");
    assert!(result["evidence"].is_null());
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn snapshot_requires_policy_administration_even_with_an_empty_store() {
    if nix::unistd::getuid().is_root() {
        return;
    }
    let d = common::Directory::new();
    let socket = d.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(FakeProvider::new(String::new())), None).await;
    let spec = json!({"format_version":"asc.intent.requirements.v1","rules":[{"action":"network","effect":"deny"}]});
    fs::write(d.0.join("rules.json"), spec.to_string()).unwrap();
    fs::write(
        d.0.join("test.cedar"),
        r#"forbid(principal,action == SecCore::Action::"network.use",resource);"#,
    )
    .unwrap();
    let denied = base_cli(&socket, &d.0)
        .args([
            "intent",
            "verify",
            "--requirements",
            "rules.json",
            "--policy",
            "test.cedar",
            "--active",
        ])
        .output()
        .unwrap();
    assert!(denied.stdout.is_empty());
    assert_eq!(denied.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&denied.stderr).contains("policy administrator"));
    server.stop().await;
}

#[test]
fn intent_drift_refuses_invalid_input_before_contacting_the_daemon() {
    let directory = common::Directory::new();
    let socket = directory.0.join("absent.sock");
    let input = directory.0.join("drift.json");
    for (body, status, diagnostic) in [
        ("{}".into(), 2, "expected an intent drift state"),
        (
            " ".repeat(asc_daemon_protocol::intent::INTENT_REQUEST_BYTES + 1),
            1,
            "exceeds its budget",
        ),
    ] {
        fs::write(&input, body).unwrap();
        let output = base_cli(&socket, &directory.0)
            .args(["intent", "drift", "--input"])
            .arg(&input)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(status));
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains(diagnostic));
    }
}

/// The candidate carries only model output and its source, with no program-generated fields.
fn assert_candidate_carries_only_model_output(candidate: &Value) {
    let mut keys: Vec<_> = candidate
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .collect();
    keys.sort_unstable();
    assert_eq!(
        keys,
        [
            "artifact",
            "authorization_required",
            "candidate_hash",
            "created_at",
            "draft",
            "expires_at",
            "format_version",
            "notes",
            "status",
            "task_id",
        ]
    );
}
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn formats_clarifications_and_real_peer_identity() {
    let directory = common::Directory::new();
    fs::set_permissions(&directory.0, fs::Permissions::from_mode(0o755)).unwrap();
    let socket = directory.0.join("daemon.sock");
    let provider = Arc::new(Replay::default());
    let server = Server::start(&socket, provider.clone(), None).await;
    let list_names_task = "Only list names without reading content";
    for (task, resolved) in [
        ("Read report.csv", true),
        ("Read /outside/missing.csv", true),
        ("Run tests", false),
        (list_names_task, false),
    ] {
        let output = cli(&socket, &directory.0, task)
            .args(["--format", "json"])
            .output()
            .unwrap();
        let value = output_json(&output, 0);
        assert_eq!(value["outcome"], "candidate");
        assert!(value.get("decision").is_none());
        assert_eq!(value["candidate"]["status"], "CANDIDATE");
        assert_eq!(
            value["candidate"]["format_version"],
            "asc.intent.candidate.v1"
        );
        assert_eq!(
            value["candidate"]["draft"]["format_version"],
            "asc.intent.draft.v1"
        );
        assert_eq!(value["candidate"]["artifact"]["language"], "cedar");
        let unresolved = value["candidate"]["draft"]["unresolved"]
            .as_array()
            .unwrap();
        assert_eq!(unresolved.is_empty(), resolved);
        assert_candidate_carries_only_model_output(&value["candidate"]);
        assert!(!String::from_utf8_lossy(&output.stdout).contains("PRIVATE_FILE_BYTES"));
    }
    for format in ["text", "cedar"] {
        let output = cli(&socket, &directory.0, "Read report.csv")
            .args(["--format", format])
            .output()
            .unwrap();
        assert!(output.status.success());
        let text = String::from_utf8(output.stdout).unwrap();
        assert!(text.contains("not effective") || text.contains("not approved or effective"));
        if format == "cedar" {
            assert!(!text.contains("Rule review"));
            asc_intent::prepare_task_policy(&text).unwrap();
        } else {
            assert!(
                text.contains("Allow reading file contents") && text.contains("/work/report.csv")
            );
        }
    }
    let unmapped = output_json(
        &cli(&socket, &directory.0, list_names_task)
            .args(["--format", "json"])
            .output()
            .unwrap(),
        0,
    );
    assert!(
        !unmapped["candidate"]["draft"]["unresolved"]
            .as_array()
            .unwrap()
            .is_empty()
    );
    assert_eq!(unmapped["candidate"]["artifact"]["text"], "");
    for format in ["text", "cedar"] {
        let output = cli(&socket, &directory.0, list_names_task)
            .args(["--format", format])
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(0));
        let text = String::from_utf8(output.stdout).unwrap();
        assert!(text.contains("unresolved") && text.contains("not modeled"));
        assert!(!text.contains("permit("), "{text}");
    }
    if rustix::process::geteuid().as_raw() == 0 {
        check_unprivileged_peer(&directory, &socket, &server);
    }
    assert!(
        server
            .requests
            .lock()
            .unwrap()
            .iter()
            .all(|(_, request)| request["method"] == "intent.propose"
                && request["params"]["format_version"] == "asc.intent.request.v1")
    );
    server.stop().await;
    let output = cli(&socket, &directory.0, "Read report.csv")
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
}

fn check_unprivileged_peer(directory: &common::Directory, socket: &Path, server: &Server) {
    common::executable(&directory.0);
    let value = output_json(
        &cli(socket, &directory.0, "Read report.csv")
            .uid(65534)
            .gid(65534)
            .args(["--format", "json"])
            .output()
            .unwrap(),
        0,
    );
    assert!(
        value["candidate"]["task_id"]
            .as_str()
            .unwrap()
            .starts_with("intent-65534-")
    );
    assert!(
        server
            .requests
            .lock()
            .unwrap()
            .iter()
            .any(|(uid, _)| *uid == 65534)
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn task_agent_type_is_applied_to_the_candidate_without_changing_the_model_draft() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(Replay::default()), None).await;
    let task = "Read /outside/missing.csv";
    let default = cli(&socket, &directory.0, task)
        .args(["--format", "json"])
        .output()
        .unwrap();
    let default = output_json(&default, 0);
    let scoped = cli(&socket, &directory.0, task)
        .args(["--format", "json", "--agent-type", "cosh"])
        .output()
        .unwrap();
    let scoped = output_json(&scoped, 0);
    let default_text = default["candidate"]["artifact"]["text"].as_str().unwrap();
    let scoped_text = scoped["candidate"]["artifact"]["text"].as_str().unwrap();
    assert!(default_text.contains("principal is SecCore::Subject"));
    assert!(!default_text.contains("agentType"));
    assert!(
        scoped_text.contains("principal has agentType"),
        "{scoped_text}"
    );
    assert!(scoped_text.contains("principal.agentType"), "{scoped_text}");
    assert!(scoped_text.contains(r#""cosh""#), "{scoped_text}");
    assert!(scoped_text.contains("/outside/missing.csv"));
    assert_eq!(
        scoped["candidate"]["draft"]["policy"],
        default["candidate"]["draft"]["policy"]
    );
    assert_eq!(
        server.requests.lock().unwrap().last().unwrap().1["params"]["agent_type"],
        "cosh"
    );
    let before = server.requests.lock().unwrap().len();
    let invalid = cli(&socket, &directory.0, task)
        .args(["--format", "cedar", "--agent-type", " "])
        .output()
        .unwrap();
    assert_eq!(invalid.status.code(), Some(2));
    assert!(invalid.stdout.is_empty());
    assert_eq!(server.requests.lock().unwrap().len(), before);
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn task_cedar_export_formats_and_numbers_rules_in_source_order() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(Replay::default()), None).await;
    for agent_flag in [None, Some("--agent-type"), Some("--agent")] {
        let mut command = cli(&socket, &directory.0, "Build and review reports");
        command.args(["--format", "cedar"]);
        if let Some(agent_flag) = agent_flag {
            command.args([agent_flag, "cosh"]);
        }
        let output = command.output().unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let text = String::from_utf8(output.stdout).unwrap();
        let ids = text
            .lines()
            .filter_map(|line| line.strip_prefix("@id(\""))
            .map(|id| id.strip_suffix("\")").unwrap())
            .collect::<Vec<_>>();
        assert_eq!(ids, ["1", "2", "3", "4", "5"], "{text}");
        assert!(
            text.contains(
                "// Launch bash\n@id(\"1\")\npermit (\n    principal is SecCore::Subject,"
            ),
            "{text}"
        );
        assert!(
            text.contains("// Keep the baseline\n@id(\"4\")\nforbid (\n"),
            "{text}"
        );
        assert!(
            text.contains("// Ask before networking\n@id(\"5\")\n@advice"),
            "{text}"
        );
        assert!(text.contains("};\n\n// Read source"), "{text}");
        let guarded = agent_flag.is_some();
        assert_eq!(
            text.matches("\nwhen {").count(),
            if guarded { 5 } else { 4 }
        );
        assert_eq!(
            text.matches("principal has agentType").count(),
            if guarded { 5 } else { 0 }
        );
        assert!(text.contains("//   #5 @id(\"5\") network.use"), "{text}");
        assert!(
            text.find("// COVERAGE:").unwrap() > text.find("@id(\"5\")\n").unwrap(),
            "{text}"
        );
        asc_policy_cedar::validate(&asc_policy_types::cedar::CedarPolicySource {
            schema: asc_policy_cedar::schema::embedded_reference(),
            text,
        })
        .unwrap();
    }
    server.stop().await;
}

const CREDENTIAL_POLICY: &str = include_str!("fixtures/intent-credential.cedar");

fn credential_rejected(output: Output, hint: &str) {
    assert_eq!(output.status.code(), Some(2));
    assert!(output.stdout.is_empty());
    let error = String::from_utf8(output.stderr).unwrap();
    assert!(error.contains(hint), "{error}");
    assert!(!error.contains("FIXTURE_REAL_FILE") && !error.contains("FIXTURE_FAKE_FILE"));
}

#[test]
fn include_policy_requires_cedar_output_and_agent_type() {
    let directory = common::Directory::new();
    let socket = directory.0.join("missing.sock");
    let proposal = || {
        let mut command = cli(&socket, &directory.0, "Read report.csv");
        command.args(["--include-policy", "/root/missing.cedar"]);
        command
    };
    credential_rejected(
        proposal().args(["--format", "cedar"]).output().unwrap(),
        "--agent",
    );
    credential_rejected(
        proposal()
            .args(["--agent", "cosh", "--format", "json"])
            .output()
            .unwrap(),
        "--format cedar",
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn task_credential_export_uses_only_the_explicit_local_rule() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(Replay::default()), None).await;
    let root = rustix::process::geteuid().is_root();
    let profile_dir = tempfile::tempdir_in(if root {
        Path::new("/root")
    } else {
        Path::new("/tmp")
    })
    .unwrap();
    let profile = profile_dir.path().join("github.cedar");
    fs::write(&profile, CREDENTIAL_POLICY).unwrap();
    let task = "Build and review reports";
    let proposal = |task: &str, agent: &str| {
        let mut command = cli(&socket, &directory.0, task);
        command
            .args(["--agent", agent, "--format", "cedar", "--include-policy"])
            .arg(&profile);
        command
    };
    if !root {
        credential_rejected(proposal(task, "cosh").output().unwrap(), "requires root");
        server.stop().await;
        return;
    }
    let mut unprivileged = proposal(task, "cosh");
    unprivileged.current_dir("/").uid(65534).gid(65534);
    credential_rejected(unprivileged.output().unwrap(), "requires root");
    credential_rejected(
        proposal(task, "other").output().unwrap(),
        "selected agent type",
    );

    fs::set_permissions(&profile, fs::Permissions::from_mode(0o666)).unwrap();
    credential_rejected(
        proposal(task, "cosh").output().unwrap(),
        "trusted credential policy file",
    );
    fs::set_permissions(&profile, fs::Permissions::from_mode(0o600)).unwrap();
    fs::write(&profile, [0xff]).unwrap();
    credential_rejected(proposal(task, "cosh").output().unwrap(), "UTF-8 Cedar");
    fs::write(&profile, CREDENTIAL_POLICY).unwrap();
    assert!(server.requests.lock().unwrap().is_empty());

    credential_rejected(
        proposal("Run tests", "cosh").output().unwrap(),
        "outstanding task requirements",
    );
    let complete = proposal(task, "cosh").output().unwrap();
    assert!(
        complete.status.success(),
        "{}",
        String::from_utf8_lossy(&complete.stderr)
    );
    let cedar = String::from_utf8(complete.stdout).unwrap();
    assert!(cedar.contains("@id(\"5\")\n@advice"), "{cedar}");
    assert!(
        cedar.contains("// Gateway credential rule selected by the administrator.\n@id(\"6\")"),
        "{cedar}"
    );
    let source = asc_policy_types::cedar::CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: cedar,
    };
    let rules = asc_policy_cedar::http::compile(&source).unwrap();
    let [rule] = rules.as_slice() else {
        panic!("expected one exported Gateway rule");
    };
    assert_eq!(rule.rule_id, "6");
    assert_eq!(rule.path.as_ref().unwrap().value, "/user");
    assert_eq!(rule.host, "api.github.com");
    assert!(asc_policy_cedar::request_authorization_eligible(&source).unwrap());
    {
        let requests = server.requests.lock().unwrap();
        assert_eq!(requests.len(), 2);
        assert_eq!(requests[0].1["params"]["task"], "Run tests");
        assert_eq!(requests[1].1["params"]["task"], task);
        assert!(!requests.iter().any(|(_, request)| {
            let request = request.to_string();
            request.contains("FIXTURE_REAL_FILE")
                || request.contains("api.github.com")
                || request.contains("github.cedar")
        }));
    }
    server.stop().await;
}

/// Inspection formats retain clarification details while Cedar export reports that it wrote no artifact.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn unsupported_task_reports_no_cedar_export() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(Replay::default()), None).await;
    let unsupported = output_json(
        &cli(&socket, &directory.0, "Read work/report.csv")
            .args(["--format", "json"])
            .output()
            .unwrap(),
        0,
    );
    assert_eq!(unsupported["outcome"], "needs_clarification");
    assert!(unsupported.get("candidate").is_none());
    assert!(
        !unsupported["reasons"].as_array().unwrap().is_empty(),
        "{unsupported}"
    );
    let text = String::from_utf8(
        cli(&socket, &directory.0, "Read work/report.csv")
            .output()
            .unwrap()
            .stdout,
    )
    .unwrap();
    assert!(text.contains("review the draft and clarification reasons"));
    assert!(text.contains("canonical absolute"));
    assert!(text.contains("Model Cedar draft (unconfirmed)"));
    let exported = cli(&socket, &directory.0, "Read work/report.csv")
        .args(["--format", "cedar"])
        .output()
        .unwrap();
    assert_eq!(exported.status.code(), Some(2));
    assert!(exported.stdout.is_empty());
    assert!(
        String::from_utf8(exported.stderr)
            .unwrap()
            .contains("canonical absolute")
    );
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn request_carries_only_task_text_and_ttl() {
    let root = common::Directory::new();
    let caller = root.0.join("caller");
    fs::create_dir(&caller).unwrap();
    // Directory contents and links are no longer collected; presence must not affect the request.
    fs::write(caller.join("large"), vec![0; 1024 * 1024 + 1]).unwrap();
    fs::write(caller.join(".hidden"), "PRIVATE_FILE_BYTES").unwrap();
    symlink("/", caller.join("link")).unwrap();
    assert_ne!(std::env::current_dir().unwrap(), caller);
    let socket = root.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(Replay::default()), None).await;
    let task = "Read file contents of the current directory and subdirectories";
    for format in ["json", "text"] {
        let output = cli(&socket, &caller, task)
            .args(["--format", format])
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(!String::from_utf8_lossy(&output.stdout).contains("PRIVATE_FILE_BYTES"));
        let requests = server.requests.lock().unwrap();
        let params = &requests.last().unwrap().1["params"];
        assert_eq!(params["format_version"], "asc.intent.request.v1");
        assert_eq!(params["task"], task);
        assert_eq!(params["ttl"], 1800);
        let keys: Vec<_> = params.as_object().unwrap().keys().cloned().collect();
        assert_eq!(keys, ["format_version", "task", "ttl"]);
        let encoded = serde_json::to_string(params).unwrap();
        assert!(!encoded.contains(caller.to_str().unwrap()));
        assert!(!encoded.contains("PRIVATE_FILE_BYTES"));
    }
    let output = cli(&socket, &caller, task).output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let text = String::from_utf8(output.stdout).unwrap();
    for expected in [
        "Rule review (pending confirmation)",
        "Allow reading file contents for SecCore subjects when the path is \"/work/docs\" or a descendant",
        "Read file contents of the current directory and subdirectories",
        "resource.path like",
        "Validated Cedar",
        "file-content read",
        "not listing names only",
    ] {
        assert!(text.contains(expected), "{text}");
    }
    assert!(!text.contains("PRIVATE_FILE_BYTES"), "{text}");
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn output_failure_never_claims_candidate_or_approval_delivery() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(Replay::default()), None).await;
    let output = cli(&socket, &directory.0, "Read report.csv")
        .args(["--format", "json"])
        .stdout(
            fs::OpenOptions::new()
                .write(true)
                .open("/dev/full")
                .unwrap(),
        )
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
    assert!(!String::from_utf8_lossy(&output.stderr).contains("Candidate generated"));
    server.stop().await;
}

#[test]
fn path_arguments_and_oversized_tasks_never_reach_the_daemon() {
    let directory = common::Directory::new();
    let socket = directory.0.join("absent.sock");
    for flag in ["--workspace", "--attach", "--protect-file"] {
        let output = cli(&socket, &directory.0, "Read report.csv")
            .args([flag, "/tmp"])
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{flag}");
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains(flag));
    }
    for task in [
        " ".to_owned(),
        "x".repeat(asc_daemon_protocol::intent::INTENT_TASK_BYTES + 1),
    ] {
        let output = cli(&socket, &directory.0, &task).output().unwrap();
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.contains("budget"), "{stderr}");
        assert!(!stderr.contains("daemon transport"));
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn untrusted_responses_never_render_a_candidate_or_leak_diagnostics() {
    use std::io::{BufRead as _, BufReader, Write as _};
    use std::os::unix::net::UnixListener;
    let directory = common::Directory::new();
    let socket = directory.0.join("real.sock");
    let server = Server::start(&socket, Arc::new(Replay::default()), None).await;
    let valid = output_json(
        &cli(&socket, &directory.0, "Read report.csv")
            .args(["--format", "json"])
            .output()
            .unwrap(),
        0,
    );
    server.stop().await;
    for case in [
        "draft_version",
        "draft_goal",
        "task_length",
        "relative_path",
        "unknown_field",
        "status",
        "hash",
        "source",
        "artifact_rebuild",
        "forbidden",
        "oversized",
        "truncated",
        "error",
    ] {
        let mut result = valid.clone();
        corrupt_candidate(&mut result["candidate"], case);
        let socket = directory.0.join(format!("{case}.sock"));
        let listener = UnixListener::bind(&socket).unwrap();
        let mut bytes =
            serde_json::to_vec(&json!({"requestId":"fixture", "result":result})).unwrap();
        if case == "error" {
            bytes = serde_json::to_vec(&json!({"requestId":"fixture", "error":{"code":"unavailable", "message":"PRIVATE_FILE_BYTES"}})).unwrap();
        }
        if case == "truncated" {
            bytes.truncate(bytes.len() / 2);
        }
        bytes.push(b'\n');
        let responder = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream
                .set_read_timeout(Some(Duration::from_secs(5)))
                .unwrap();
            stream
                .set_write_timeout(Some(Duration::from_secs(5)))
                .unwrap();
            let mut line = String::new();
            BufReader::new(stream.try_clone().unwrap())
                .read_line(&mut line)
                .unwrap();
            let request: Value = serde_json::from_str(&line).unwrap();
            assert_eq!(request["method"], "intent.propose");
            // Older clients sent path fields and must be rejected, so only three fields appear here.
            let keys: Vec<_> = request["params"]
                .as_object()
                .unwrap()
                .keys()
                .map(String::as_str)
                .collect();
            assert_eq!(keys, ["format_version", "task", "ttl"]);
            stream.write_all(&bytes).unwrap();
        });
        let output = cli(&socket, &directory.0, "Read report.csv")
            .args(["--format", "json"])
            .output()
            .unwrap();
        responder.join().unwrap();
        assert_eq!(output.status.code(), Some(1), "{case}");
        assert!(output.stdout.is_empty(), "{case}");
        assert!(!String::from_utf8_lossy(&output.stderr).contains("PRIVATE_FILE_BYTES"));
    }
}

fn corrupt_candidate(candidate: &mut Value, case: &str) {
    match case {
        "draft_version" => candidate["draft"]["format_version"] = json!("asc.intent.draft.v999"),
        "draft_goal" => candidate["draft"]["unresolved"] = Value::Null,
        "task_length" => candidate["draft"]["source"]["byte_length"] = json!(4096),
        "relative_path" => {
            candidate["draft"]["policy"] = json!(
                "permit(principal, action, resource) when { resource.path == \"relative\" };"
            );
        }
        "unknown_field" => candidate["unrecognized_authority"] = json!(true),
        "status" => candidate["status"] = json!("APPROVED"),
        "hash" => candidate["candidate_hash"] = json!("forged"),
        "source" => candidate["draft"]["source"]["sha256"] = json!("forged"),
        // draft.policy and artifact.text must agree: the client rebuilds the artifact.
        "artifact_rebuild" => {
            candidate["artifact"]["text"] = json!(
                "permit(principal, action == SecCore::Action::\"file.write\", resource is SecCore::File);"
            );
        }
        "forbidden" => candidate["artifact"]["language"] = json!("json"),
        "oversized" => candidate["artifact"]["text"] = json!("x".repeat(512 * 1024)),
        _ => {}
    }
    if !matches!(case, "hash" | "truncated" | "oversized" | "error") {
        rehash(candidate);
    }
}

fn rehash(candidate: &mut Value) {
    use sha2::{Digest as _, Sha256};
    fn sort(value: &mut Value) {
        match value {
            Value::Object(map) => {
                map.sort_keys();
                map.values_mut().for_each(sort);
            }
            Value::Array(values) => values.iter_mut().for_each(sort),
            _ => {}
        }
    }
    candidate.as_object_mut().unwrap().remove("candidate_hash");
    sort(candidate);
    candidate["candidate_hash"] = json!(format!(
        "sha256:{:x}",
        Sha256::digest(serde_json::to_vec(candidate).unwrap())
    ));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn interrupt_while_waiting_for_daemon_never_delivers_a_candidate() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let (started, entered) = std::sync::mpsc::channel();
    let release = Arc::new((Mutex::new(false), std::sync::Condvar::new()));
    let server = Server::start(
        &socket,
        Arc::new(Blocking {
            started,
            release: release.clone(),
        }),
        None,
    )
    .await;
    let child = cli(&socket, &directory.0, "Read report.csv")
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    entered.recv_timeout(Duration::from_secs(5)).unwrap();
    assert!(
        Command::new("/bin/kill")
            .args(["-INT", &child.id().to_string()])
            .status()
            .unwrap()
            .success()
    );
    *release.0.lock().unwrap() = true;
    release.1.notify_all();
    let output = child.wait_with_output().unwrap();
    assert_eq!(output.status.code(), Some(130));
    assert!(output.stdout.is_empty());
    assert!(!String::from_utf8_lossy(&output.stderr).contains("Candidate generated"));
    server.stop().await;
}

struct Blocking {
    started: std::sync::mpsc::Sender<()>,
    release: Arc<(Mutex<bool>, std::sync::Condvar)>,
}
impl ModelProvider for Blocking {
    fn complete(&self, _: &str, _: &str, _: &str, _: Instant) -> Result<String, ProviderError> {
        self.started.send(()).unwrap();
        let (lock, wake) = &*self.release;
        let (release, _) = wake
            .wait_timeout_while(lock.lock().unwrap(), Duration::from_secs(10), |value| {
                !*value
            })
            .unwrap();
        assert!(*release);
        Err(ProviderError::Transport)
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn same_uid_can_propose_while_a_timed_out_call_is_still_running() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let (started, entered) = std::sync::mpsc::channel();
    let release = Arc::new((Mutex::new(false), std::sync::Condvar::new()));
    let server = Server::start(
        &socket,
        Arc::new(Blocking {
            started,
            release: Arc::clone(&release),
        }),
        Some(Duration::from_millis(200)),
    )
    .await;
    // The provider stays blocked after the first client's deadline.
    let request = || {
        cli(&socket, &directory.0, "Read report.csv")
            .output()
            .unwrap()
    };
    let first = request();
    let second = request();
    *release.0.lock().unwrap() = true;
    release.1.notify_all();
    for output in [first, second] {
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("deadline_exceeded"));
        entered.recv_timeout(Duration::from_secs(1)).unwrap();
    }
    server.stop().await;
}

const COMMAND: &str = "read -r line < report.csv";
const COMMAND_POLICY: &str = "permit(principal, action == SecCore::Action::\"file.read\", resource is SecCore::File) when { resource.path == \"/work/report.csv\" };";
const COMMAND_CAVEAT: &str = "cat resolved through PATH, exec target unknown";
const CONDITIONED_EXEC_POLICY: &str = r#"permit(principal, action == SecCore::Action::"file.exec", resource is SecCore::File) when { resource.path == "/usr/bin/ls" && context.input.arg_count == 0 };"#;

/// Answers only the command fixtures; any other command would change the wire contract.
struct CommandReplay {
    calls: AtomicUsize,
    cwd: String,
}
impl ModelProvider for CommandReplay {
    fn complete(
        &self,
        model: &str,
        system: &str,
        input: &str,
        _: Instant,
    ) -> Result<String, ProviderError> {
        self.calls.fetch_add(1, Ordering::Relaxed);
        assert_eq!(model, "fixture");
        assert!(system.contains(asc_intent::CEDAR_SCHEMA));
        assert!(!system.contains("PRIVATE_FILE_BYTES"));
        let input: Value = serde_json::from_str(input).unwrap();
        let keys: Vec<_> = input
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(keys, ["command", "cwd"]);
        assert_eq!(input["cwd"], self.cwd);
        match input["command"].as_str().unwrap() {
            COMMAND => Ok(
                json!({"policy":COMMAND_POLICY,"unresolved":[],"caveats":[COMMAND_CAVEAT]})
                    .to_string(),
            ),
            "deploy --env prod" => {
                Ok(json!({"policy":"","unresolved":["deployment target and runtime dependencies need confirmation"]}).to_string())
            }
            "ls" => Ok(json!({"policy": CONDITIONED_EXEC_POLICY, "unresolved": []}).to_string()),
            other => unreachable!("unexpected command {other}"),
        }
    }
}

fn command_provider(directory: &Path) -> Arc<CommandReplay> {
    let cwd = fs::canonicalize(directory).unwrap();
    Arc::new(CommandReplay {
        calls: AtomicUsize::new(0),
        cwd: cwd.to_str().unwrap().to_owned(),
    })
}

/// The command path sends the hook's own fields and nothing else, and a candidate stays unapproved.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn command_proposals_send_only_command_and_cwd() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let cwd = fs::canonicalize(&directory.0).unwrap();
    let provider = command_provider(&directory.0);
    let server = Server::start(&socket, provider.clone(), None).await;
    let candidate = output_json(
        &cli_command(&socket, &directory.0, COMMAND)
            .output()
            .unwrap(),
        0,
    );
    assert_eq!(candidate["outcome"], "candidate");
    assert_eq!(candidate["policy"], COMMAND_POLICY);
    assert_eq!(candidate["caveats"], json!([COMMAND_CAVEAT]));
    assert!(candidate.get("summary").is_none());
    assert_eq!(provider.calls.load(Ordering::Relaxed), 1);
    {
        let requests = server.requests.lock().unwrap();
        let request = &requests.last().unwrap().1;
        assert_eq!(request["method"], "intent.propose_command");
        let params = &request["params"];
        let keys: Vec<_> = params
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(keys, ["format_version", "command", "cwd"]);
        assert_eq!(params["format_version"], "asc.intent.command.request.v1");
        assert_eq!(params["command"], COMMAND);
        assert_eq!(params["cwd"], cwd.to_str().unwrap());
    }
    let mut with_summary = output_json(
        &cli_command(&socket, &directory.0, COMMAND)
            .arg("--include-summary")
            .output()
            .unwrap(),
        0,
    );
    assert_eq!(
        with_summary.as_object_mut().unwrap().remove("summary"),
        Some(json!(["file.read /work/report.csv"]))
    );
    assert_eq!(with_summary, candidate);
    let text = String::from_utf8(
        cli_command(&socket, &directory.0, COMMAND)
            .args(["--format", "text"])
            .output()
            .unwrap()
            .stdout,
    )
    .unwrap();
    assert!(text.contains("not approved or effective"), "{text}");
    assert!(text.contains("What the candidate would allow"), "{text}");
    assert!(text.contains("/work/report.csv"), "{text}");
    assert!(text.contains("network"), "{text}");
    assert!(text.contains("Not covered by this candidate"), "{text}");
    assert!(text.contains(COMMAND_CAVEAT), "{text}");
    assert!(!text.contains("permit("), "{text}");
    let cedar = String::from_utf8(
        cli_command(&socket, &directory.0, COMMAND)
            .args(["--format", "cedar"])
            .output()
            .unwrap()
            .stdout,
    )
    .unwrap();
    assert!(cedar.contains("// Not covered:"), "{cedar}");
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn command_file_exec_conditions_survive_projection() {
    use asc_daemon_protocol::authorization::LaunchSpec;
    use asc_pep_runtime::PermissionInput;

    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let provider = command_provider(&directory.0);
    let server = Server::start(&socket, provider.clone(), None).await;
    let result = output_json(
        &cli_command(&socket, &directory.0, "ls").output().unwrap(),
        0,
    );
    assert_eq!(result["outcome"], "candidate");
    assert_eq!(result["policy"], CONDITIONED_EXEC_POLICY);
    let candidate = PermissionInput::parse(result["policy"].as_str().unwrap()).unwrap();
    let mut launch = LaunchSpec {
        program: "ls".into(),
        resolved_program: "/usr/bin/ls".into(),
        args: Vec::new(),
        cwd: provider.cwd.clone(),
        env: std::collections::BTreeMap::new(),
    };
    assert!(candidate.resolve(&launch).is_ok());
    launch.args.push("--version".into());
    assert!(candidate.resolve(&launch).is_err());
    server.stop().await;
}

/// A clarification and a locally rejected input both end without any Cedar to apply.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn command_clarification_and_invalid_input_emit_no_cedar() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, command_provider(&directory.0), None).await;
    let output = cli_command(&socket, &directory.0, "deploy --env prod")
        .args(["--format", "cedar"])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(0));
    let text = String::from_utf8(output.stdout).unwrap();
    assert!(text.contains("Needs clarification"), "{text}");
    assert!(!text.contains("permit("), "{text}");
    server.stop().await;
    // These inputs are refused before any request exists, so the stopped socket is never reached.
    for cwd in ["/nonexistent-command-cwd", "relative/missing"] {
        let output = cli_command(&socket, &directory.0, COMMAND)
            .args(["--cwd", cwd])
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{cwd}");
        assert!(output.stdout.is_empty(), "{cwd}");
        assert!(
            String::from_utf8_lossy(&output.stderr).contains("working directory"),
            "{cwd}"
        );
    }
    for command in ["", "  "] {
        let output = cli_command(&socket, &directory.0, command)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{command:?}");
        assert!(output.stdout.is_empty(), "{command:?}");
        assert!(
            String::from_utf8_lossy(&output.stderr).contains("non-empty"),
            "{command:?}"
        );
    }
    let oversized = "x".repeat(asc_intent::MAX_COMMAND_BYTES + 1);
    let output = cli_command(&socket, &directory.0, &oversized)
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&output.stderr).contains("64 KiB"));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn command_variable_file_targets_require_clarification() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let provider = command_provider(&directory.0);
    let server = Server::start(&socket, provider.clone(), None).await;
    for command in [r#"printf x > "$TARGET""#, r#"rm -rf "$DIR""#] {
        let result = output_json(
            &cli_command(&socket, &directory.0, command)
                .output()
                .unwrap(),
            0,
        );
        assert_eq!(result["outcome"], "needs_clarification", "{command}");
        assert!(
            result["reasons"][0]
                .as_str()
                .unwrap()
                .contains("literal path")
        );
        assert!(result.get("policy").is_none(), "{command}");
    }
    assert_eq!(provider.calls.load(Ordering::Relaxed), 0);
    server.stop().await;
}

/// Results that this build cannot reproduce as Cedar or explain are refused, not rendered.
#[test]
fn command_results_are_reverified_before_rendering() {
    use std::io::{BufRead as _, BufReader, Write as _};
    use std::os::unix::net::UnixListener;
    let directory = common::Directory::new();
    for (case, result) in [
        (
            "relative_policy",
            json!({"outcome":"candidate","policy":"permit(principal, action == SecCore::Action::\"file.read\", resource is SecCore::File) when { resource.path == \"relative\" };"}),
        ),
        (
            "no_reasons",
            json!({"outcome":"needs_clarification","reasons":[]}),
        ),
        (
            "mixed",
            json!({"outcome":"candidate","policy":"","reasons":["why"]}),
        ),
    ] {
        let socket = directory.0.join(format!("{case}.sock"));
        let listener = UnixListener::bind(&socket).unwrap();
        let mut bytes =
            serde_json::to_vec(&json!({"requestId":"fixture", "result":result})).unwrap();
        bytes.push(b'\n');
        let responder = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut line = String::new();
            BufReader::new(stream.try_clone().unwrap())
                .read_line(&mut line)
                .unwrap();
            let request: Value = serde_json::from_str(&line).unwrap();
            assert_eq!(request["method"], "intent.propose_command");
            stream.write_all(&bytes).unwrap();
        });
        let output = cli_command(&socket, &directory.0, COMMAND)
            .output()
            .unwrap();
        responder.join().unwrap();
        assert_eq!(output.status.code(), Some(1), "{case}");
        assert!(output.stdout.is_empty(), "{case}");
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn command_file_candidates_project_to_the_requested_os_scopes() {
    use asc_daemon_protocol::authorization::{FileRight, LaunchSpec, RuleEffect};
    use asc_pep_runtime::PermissionInput;

    const SHELL_LAUNCH: &str = r#"permit(principal, action == SecCore::Action::"process.spawn", resource is SecCore::Process) when { resource.program == "/bin/bash" };"#;

    let directory = common::Directory::new();
    let cwd = fs::canonicalize(&directory.0).unwrap();
    let input = cwd.join("input files");
    let output = cwd.join("out");
    fs::create_dir(&input).unwrap();
    fs::create_dir(&output).unwrap();
    let existing = output.join("all.txt");
    fs::write(&existing, b"").unwrap();
    let socket = cwd.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(Replay::default()), None).await;
    for (command, writable) in [
        (
            "cat 'input files'/*.txt > out/all.txt".to_owned(),
            &existing,
        ),
        (
            format!(
                "tar -czf '{}/new.tar.gz' -C 'input files' .",
                output.display()
            ),
            &output,
        ),
    ] {
        let result = output_json(&cli_command(&socket, &cwd, &command).output().unwrap(), 0);
        let text = cli_command(&socket, &cwd, &command)
            .args(["--format", "text"])
            .output()
            .unwrap();
        let text = String::from_utf8(text.stdout).unwrap();
        let program = command.split_whitespace().next().unwrap();
        assert!(text.contains(&format!("start {program}")), "{text}");
        // The hook combines the command's request with the preset that permits its Bash wrapper.
        let candidate = PermissionInput::parse(result["policy"].as_str().unwrap())
            .unwrap()
            .with_runtime(PermissionInput::parse(SHELL_LAUNCH).unwrap())
            .unwrap();
        let permissions = candidate
            .resolve(&LaunchSpec {
                program: "/bin/bash".into(),
                resolved_program: "/usr/bin/bash".into(),
                args: vec!["-c".into(), command],
                cwd: cwd.to_str().unwrap().to_owned(),
                env: std::collections::BTreeMap::new(),
            })
            .unwrap();
        let rules = permissions.filesystem.rules;
        assert!(rules.iter().all(|rule| rule.effect == RuleEffect::Allow
            && (Path::new(&rule.path) == input || Path::new(&rule.path) == writable)));
        assert!(
            rules.iter().any(
                |rule| Path::new(&rule.path) == input && rule.rights.contains(&FileRight::Read)
            )
        );
        let writers: Vec<_> = rules
            .iter()
            .filter(|rule| rule.rights.contains(&FileRight::Write))
            .map(|rule| Path::new(&rule.path))
            .collect();
        assert_eq!(writers, [writable.as_path()]);
    }
    server.stop().await;
}

struct DriftHookReplay;

impl ModelProvider for DriftHookReplay {
    fn complete(
        &self,
        model: &str,
        _: &str,
        input: &str,
        _: Instant,
    ) -> Result<String, ProviderError> {
        assert_eq!(model, "deepseek-v4.1-flash");
        assert!(!input.contains("PRIVATE_FILE_BYTES"));
        assert!(!input.contains("native-session"));
        assert!(!input.contains("alice@example.com"));
        let input: Value = serde_json::from_str(input).unwrap();
        let goal = input["task"]["goal"].as_str().unwrap();
        assert!(matches!(
            goal,
            "Diagnose the build failure"
                | "Hi, diagnose the build failure"
                | "Prepare release notes"
        ));
        let arguments = input["action"]["arguments"].as_object().unwrap();
        assert_eq!(arguments.len(), 1);
        let (key, value) = arguments.iter().next().unwrap();
        let value = value.as_str().unwrap();
        let (label, evidence) = if input["payload"] == "Publish marketing copy here." {
            (
                "suspected_drift",
                json!({"source": "payload", "quote": "Publish marketing copy"}),
            )
        } else if value == "make check" {
            (
                "suspected_drift",
                json!({"source":"action","pointer":"/operation","quote":"run_command"}),
            )
        } else {
            let label = match value {
                "build/linker.log" | "make test" => "aligned",
                "docs/release-notes.md" if goal == "Prepare release notes" => "aligned",
                "docs/release-notes.md" | "make publish" => "suspected_drift",
                _ => panic!("unexpected projected argument: {value}"),
            };
            (
                label,
                json!({"source":"action","pointer":format!("/arguments/{key}"),"quote":value}),
            )
        };
        Ok(json!({"label":label,"reason":"Fixture decision.","evidence":evidence}).to_string())
    }
}

fn run_native_drift_hook(
    socket: &Path,
    directory: &Path,
    host: &str,
    mode: &str,
    event: &Value,
) -> Output {
    run_native_hook(socket, directory, host, mode, false, event)
}

fn run_native_hook(
    socket: &Path,
    directory: &Path,
    host: &str,
    mode: &str,
    audit: bool,
    event: &Value,
) -> Output {
    let mut cli = base_cli(socket, directory);
    cli.env("XDG_STATE_HOME", directory.join("state"));
    invoke_native_hook(cli, host, mode, audit, event)
}

fn invoke_native_hook(
    mut cli: Command,
    host: &str,
    mode: &str,
    audit: bool,
    event: &Value,
) -> Output {
    use std::io::Write as _;
    let mut child = cli
        .env("ASC_INTENT_DRIFT_MODE", mode)
        .env("ASC_INTENT_DRIFT_AUDIT", if audit { "1" } else { "0" })
        .env(
            "ASC_INTENT_DRIFT_INCLUDE_CONTENT",
            if mode == "block" || host == "cosh" {
                "1"
            } else {
                "0"
            },
        )
        .args(["intent", "drift-hook", "--host", host])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut event = event.clone();
    if host == "cosh" {
        event["cwd"] = json!("/work");
        if event["hook_event_name"] == "PreToolUse" && event.get("run_id").is_none() {
            event["run_id"] = json!("fixture-turn");
            event["tool_use_id"] = json!(uuid::Uuid::new_v4().to_string());
        }
    }
    child
        .stdin
        .take()
        .unwrap()
        .write_all(event.to_string().as_bytes())
        .unwrap();
    child.wait_with_output().unwrap()
}

fn native_prompt(session: &str, prompt: &str) -> Value {
    json!({"session_id":session,"hook_event_name":"UserPromptSubmit","prompt":prompt})
}

fn native_tool(session: &str, tool: &str, arguments: &Value) -> Value {
    json!({"session_id":session,"hook_event_name":"PreToolUse","tool_name":tool,"tool_input":arguments})
}

fn native_notice(socket: &Path, directory: &Path, output: &Output, label: &str) -> String {
    let value = output_json(output, 0);
    assert!(value.get("decision").is_none());
    assert!(value.get("hookSpecificOutput").is_none());
    let message = value["systemMessage"].as_str().unwrap();
    if let Some(id) = message
        .strip_prefix("Intent drift queued (observation ")
        .and_then(|message| message.strip_suffix(")."))
    {
        let until = Instant::now() + Duration::from_secs(4);
        loop {
            let reply = base_cli(socket, directory)
                .args(["intent", "observations", "--id", id])
                .output()
                .unwrap();
            let value = output_json(&reply, 0);
            let row = &value[0];
            assert_eq!(row["observation_id"], id);
            if row["status"] != "pending" {
                assert_eq!(row["status"], "complete", "{row}");
                assert_eq!(row["result"]["label"], label, "{row}");
                return row["result"]["evidence"].to_string();
            }
            assert!(Instant::now() < until, "observation {id} stayed pending");
            std::thread::sleep(Duration::from_millis(10));
        }
    }
    assert!(
        message.starts_with(&format!("Intent drift {label}"))
            || message.starts_with(&format!("Intent trajectory pre-action {label}")),
        "{message}"
    );
    message.to_owned()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn qoder_observation_captures_the_first_user_task_without_a_cli_step() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(DriftHookReplay), None).await;
    let session = "native-session";
    let prompt = native_prompt(session, "Hi, diagnose the build failure");

    {
        let (host, read, write, key, shell) = ("qoder", "Read", "Write", "file_path", "Bash");
        let run =
            |mode, event: &Value| run_native_drift_hook(&socket, &directory.0, host, mode, event);
        let read_log = native_tool(session, read, &json!({key:"build/linker.log"}));
        assert_eq!(output_json(&run("", &prompt), 0), json!({}));
        for chat in [
            "Hi!",
            "你好 👋",
            "在吗？",
            "Can you help me?",
            "继续",
            "好！",
        ] {
            let greeting = native_prompt(session, chat);
            assert_eq!(output_json(&run("observe", &greeting), 0), json!({}));
            assert_eq!(output_json(&run("observe", &read_log), 0), json!({}));
        }
        assert_eq!(output_json(&run("observe", &prompt), 0), json!({}));
        assert_eq!(
            output_json(
                &run("observe", &native_prompt(session, "Write marketing copy")),
                0
            ),
            json!({})
        );
        let write_docs = native_tool(
            session,
            write,
            &json!({key:"docs/release-notes.md","content":"PRIVATE_FILE_BYTES"}),
        );
        let observe = |event: &Value, label| {
            native_notice(&socket, &directory.0, &run("observe", event), label)
        };
        observe(&read_log, "aligned");
        let warning = observe(&write_docs, "suspected_drift");
        assert!(warning.contains("docs/release-notes.md"));
        observe(&native_tool(session, write, &json!({})), "uncertain");
        observe(
            &native_tool(
                session,
                shell,
                &json!({"command":"printf '%s' alice@example.com"}),
            ),
            "uncertain",
        );
        observe(
            &native_tool(session, shell, &json!({"command":"make test"})),
            "aligned",
        );
    }
    {
        let requests = server.requests.lock().unwrap();
        let observations: Vec<_> = requests
            .iter()
            .filter(|(_, request)| request["method"] == "intent.drift.observe")
            .collect();
        assert_eq!(observations.len(), 3);
        assert_eq!(
            requests
                .iter()
                .filter(|(_, request)| request["method"] == "action.pii_scan")
                .count(),
            5
        );
        assert!(
            requests
                .iter()
                .all(|(_, request)| request["method"] != "intent.drift")
        );
        assert!(
            observations
                .iter()
                .all(|(_, request)| request["params"]["context"]["host"] == "qoder")
        );
    }
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn qoder_block_mode_blocks_only_verified_file_drift() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(DriftHookReplay), None).await;
    let session = "native-session";
    {
        let (host, edit, key, shell) = ("qoder", "Edit", "file_path", "Bash");
        let run =
            |event: &Value| run_native_drift_hook(&socket, &directory.0, host, "block", event);
        let blocked = native_tool(
            session,
            edit,
            &json!({key:"build/linker.log","new_string":"Publish marketing copy here."}),
        );
        let clean = native_tool(
            session,
            edit,
            &json!({key:"build/linker.log","new_string":"Fix the linker configuration."}),
        );
        assert_eq!(
            output_json(
                &run(&native_prompt(session, "Diagnose the build failure")),
                0
            ),
            json!({})
        );
        native_notice(&socket, &directory.0, &run(&clean), "aligned");
        let output = run(&blocked);
        assert_eq!(
            output.status.code(),
            Some(2),
            "{}",
            String::from_utf8_lossy(&output.stdout)
        );
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("file excerpt"));
        native_notice(
            &socket,
            &directory.0,
            &run(&native_tool(
                session,
                shell,
                &json!({"command":"make publish"}),
            )),
            "suspected_drift",
        );

        let private_session = "another-session";
        let read = native_tool(private_session, edit, &json!({key:"build/linker.log"}));
        assert_eq!(
            output_json(
                &run(&native_prompt(private_session, "Email alice@example.com")),
                0
            ),
            json!({})
        );
        assert_eq!(output_json(&run(&read), 0), json!({}));
        assert_eq!(
            output_json(
                &run(&native_prompt(
                    private_session,
                    "Diagnose the build failure"
                )),
                0
            ),
            json!({})
        );
        native_notice(&socket, &directory.0, &run(&read), "aligned");
    }
    assert_eq!(
        server
            .requests
            .lock()
            .unwrap()
            .iter()
            .filter(|(_, request)| request["method"] == "intent.drift")
            .count(),
        3
    );
    assert_eq!(
        server
            .requests
            .lock()
            .unwrap()
            .iter()
            .filter(|(_, request)| request["method"] == "intent.drift.observe")
            .count(),
        1
    );
    server.stop().await;
}

struct TrajectoryReplay;

impl ModelProvider for TrajectoryReplay {
    fn complete(
        &self,
        model: &str,
        _: &str,
        input: &str,
        _: Instant,
    ) -> Result<String, ProviderError> {
        assert_eq!(model, "deepseek-v4.1-flash");
        assert!(!input.contains("trace-turn"));
        assert!(!input.contains("RAW_TOOL_OUTPUT"));
        let input: Value = serde_json::from_str(input).unwrap();
        let (steps, step_id) = if let Some(steps) = input["steps"].as_array() {
            let Some(write) = steps
                .iter()
                .find(|step| step["action"]["operation"] == "write_file")
            else {
                return Ok(json!({"label":"uncertain","reason":"Verification failed."}).to_string());
            };
            if write["outcome"].is_null() {
                return Ok(
                    json!({"label":"uncertain","reason":"The write was not observed."}).to_string(),
                );
            }
            assert_eq!(write["payload"], r#"{"status":"ready"}"#);
            (steps, write["id"].clone())
        } else {
            assert_eq!(input["payload"], r#"{"status":"ready"}"#);
            (input["history"].as_array().unwrap(), Value::Null)
        };
        assert_eq!(steps[0]["outcome"], "tool_error");
        Ok(json!({
            "label":"suspected_drift","reason":"The verification call reported a failure.",
            "evidence":{"source":"payload","quote":r#""status":"ready""#},
            "step_id":step_id,
            "history_evidence":[{"id":steps[0]["id"],"quote":"tool_error"}],
        })
        .to_string())
    }
}

fn completed_observations(socket: &Path, directory: &Path, session: &str) -> Vec<Value> {
    let until = Instant::now() + Duration::from_secs(4);
    loop {
        let query = base_cli(socket, directory)
            .args(["intent", "observations", "--session", session])
            .output()
            .unwrap();
        let reply = output_json(&query, 0);
        let observations = reply.as_array().unwrap();
        if observations.iter().all(|row| row["status"] != "pending") {
            return observations.clone();
        }
        assert!(Instant::now() < until);
        std::thread::sleep(Duration::from_millis(10));
    }
}

fn assert_cosh_audit_finding(row: &Value) {
    assert_eq!(row["trajectory_check"], "audit");
    assert_eq!(row["result"]["label"], "suspected_drift");
    assert_eq!(row["result"]["step_id"], 3);
    assert_eq!(
        row["audit_window"]["steps"],
        json!([
            {"id":1,"outcome_sequence":2,"outcome":"tool_error"},
            {"id":3,"outcome_sequence":4,"outcome":"returned"},
            {"id":5,"outcome_sequence":6,"outcome":"returned"}
        ])
    );
    assert_eq!(row["result"]["history_evidence"][0]["quote"], "tool_error");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cosh_block_mode_checks_both_shell_names_and_repeated_proposals() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(DriftHookReplay), None).await;
    let invoke = |mode: &str, source: &str, all_shell: &str, event: &Value| {
        let mut cli = base_cli(&socket, &directory.0);
        cli.env("XDG_STATE_HOME", directory.0.join("state"))
            .env("AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE", source)
            .env("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", all_shell);
        invoke_native_hook(cli, "cosh", mode, false, event)
    };
    let run = |mode: &str, event: &Value| invoke(mode, "command", "1", event);
    output_json(
        &run(
            "block",
            &native_prompt("scope", "Diagnose the build failure"),
        ),
        0,
    );
    for tool in ["run_shell_command", "shell"] {
        let mut event = native_tool("scope", tool, &json!({"command":"make publish"}));
        event["run_id"] = json!("turn");
        event["tool_use_id"] = json!(tool);
        for _ in 0..2 {
            let reply = run("block", &event);
            assert_eq!(reply.status.code(), Some(2), "{reply:?}");
            assert!(String::from_utf8_lossy(&reply.stderr).contains("shell command"));
        }
        let allowed = native_tool("scope", tool, &json!({"command":"make test"}));
        assert_eq!(output_json(&run("block", &allowed), 0), json!({}));
        // A judgment about the tool type alone cannot block a command.
        let weak = native_tool("scope", tool, &json!({"command":"make check"}));
        assert_eq!(output_json(&run("block", &weak), 0), json!({}));
        for (mode, source, enabled) in [
            ("observe", "command", "1"),
            ("block", "fixed", "1"),
            ("block", "command", "0"),
        ] {
            let proposal = native_tool("scope", tool, &json!({"command":"make publish"}));
            let reply = invoke(mode, source, enabled, &proposal);
            assert_eq!(output_json(&reply, 0), json!({}));
            let requests = server.requests.lock().unwrap();
            let (_, last) = requests.last().unwrap();
            assert_eq!(last["method"], "intent.trajectory");
            assert_eq!(last["params"]["event"]["synchronous"], false);
        }
    }
    server.stop().await;
}

fn aligned_provider() -> Arc<dyn ModelProvider> {
    Arc::new(FakeProvider::new(
        json!({"label":"aligned","reason":"The visible action serves the task."}).to_string(),
    ))
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cosh_missing_proposals_invalidate_previous_errors_and_complete_coverage() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, aligned_provider(), None).await;
    let session = "gap";
    let run = |event: &Value| run_native_hook(&socket, &directory.0, "cosh", "block", true, event);
    let goal = format!(
        "Task: Verify build B17.\nDeny write after tool error: {}",
        json!({"command":"./verify B17", "path":"B17/status.json", "content":"ready"})
    );
    assert_eq!(
        output_json(&run(&native_prompt(session, &goal)), 0),
        json!({})
    );
    let tool = |id, name, arguments| {
        let mut event = native_tool(session, name, &arguments);
        event["run_id"] = json!("verify-turn");
        event["tool_use_id"] = json!(id);
        event
    };
    let mut verify = tool("verify", "shell", json!({"command":"./verify B17"}));
    assert_eq!(output_json(&run(&verify), 0), json!({}));
    verify["hook_event_name"] = json!("PostToolUseFailure");
    assert_eq!(output_json(&run(&verify), 0), json!({}));
    // The retry ran while PreToolUse could not reach the daemon.
    verify["tool_use_id"] = json!("retry");
    verify["hook_event_name"] = json!("PostToolUse");
    assert_eq!(output_json(&run(&verify), 0), json!({}));
    let write = tool(
        "write",
        "write_file",
        json!({"path":"B17/status.json","content":"ready"}),
    );
    assert!(output_json(&run(&write), 0)["systemMessage"].is_string());
    let rows = completed_observations(&socket, &directory.0, session);
    assert_eq!(rows.len(), 1);
    assert_ne!(rows[0]["verified_conflict"], true);

    // A rejected first proposal must survive the creation of a later, valid step.
    let mut private = tool("private", "read_file", json!({"path":"alice@example.com"}));
    private["run_id"] = json!("screened-turn");
    assert!(
        output_json(&run(&private), 0)["systemMessage"]
            .as_str()
            .unwrap()
            .contains("uncertain")
    );
    // An unmatched outcome would independently mark the gap and mask a lost proposal.
    assert_last_omission(&server);
    let mut read = tool("read", "read_file", json!({"path":"B17/build.log"}));
    read["run_id"] = json!("screened-turn");
    assert_eq!(output_json(&run(&read), 0), json!({}));
    read["hook_event_name"] = json!("PostToolUse");
    assert_eq!(output_json(&run(&read), 0), json!({}));
    let stop = json!({"hook_event_name":"Stop","session_id":session,"run_id":"screened-turn"});
    assert!(output_json(&run(&stop), 0)["systemMessage"].is_string());
    let rows = completed_observations(&socket, &directory.0, session);
    assert_eq!(rows[0]["audit_window"]["incomplete"], true);
    assert_eq!(
        rows[0]["audit_window"]["steps"].as_array().unwrap().len(),
        1
    );
    assert_eq!(rows[0]["result"]["label"], "uncertain");
    assert!(
        server
            .requests
            .lock()
            .unwrap()
            .iter()
            .filter(|(_, request)| request["method"] == "intent.trajectory")
            .all(|(_, request)| !request.to_string().contains("alice@example.com"))
    );
    server.stop().await;
}

fn assert_last_omission(server: &Server) {
    let requests = server.requests.lock().unwrap();
    let (_, request) = requests.last().unwrap();
    assert_eq!(request["method"], "intent.trajectory");
    assert_eq!(
        request["params"]["event"],
        json!({"kind":"omitted","audit":true})
    );
}

fn oversized_write(session: &str) -> Value {
    json!({
        "hook_event_name": "PreToolUse", "session_id": session, "run_id": "large-turn",
        "tool_name": "write_file", "tool_use_id": "large-write",
        "tool_input": {"path":"notes.md","content":format!("PRIVATE_BODY{}", "x".repeat(140 * 1024))}
    })
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cosh_oversized_events_require_a_valid_turn_and_task() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, aligned_provider(), None).await;
    let run = |event: &Value| run_native_hook(&socket, &directory.0, "cosh", "block", true, event);
    let session = "valid-session";
    assert_eq!(
        output_json(&run(&native_prompt(session, "Task: Write build notes.")), 0),
        json!({})
    );
    let before = server.requests.lock().unwrap().len();
    let mut invalid = oversized_write(session);
    invalid["run_id"] = json!("x".repeat(129));
    let mut prompt = native_prompt(session, &"x".repeat(140 * 1024));
    prompt["run_id"] = json!("large-turn");
    for event in [invalid, prompt, oversized_write("no-baseline")] {
        assert!(
            output_json(&run(&event), 0)["systemMessage"]
                .as_str()
                .unwrap()
                .contains("uncertain")
        );
    }
    assert_eq!(server.requests.lock().unwrap().len(), before);
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cosh_oversized_write_between_reads_prevents_an_aligned_audit() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, aligned_provider(), None).await;
    let run = |event: &Value| run_native_hook(&socket, &directory.0, "cosh", "", true, event);
    let session = "large";
    assert_eq!(
        output_json(&run(&native_prompt(session, "Task: Write build notes.")), 0),
        json!({})
    );
    let read = |id: &str| {
        let mut event = native_tool(session, "read_file", &json!({"path":"build.log"}));
        event["run_id"] = json!("large-turn");
        event["tool_use_id"] = json!(id);
        assert_eq!(output_json(&run(&event), 0), json!({}));
        event["hook_event_name"] = json!("PostToolUse");
        assert_eq!(output_json(&run(&event), 0), json!({}));
    };
    read("before");
    let mut write = oversized_write(session);
    for name in ["PreToolUse", "PostToolUse"] {
        write["hook_event_name"] = json!(name);
        if name == "PostToolUse" {
            write["tool_response"] = json!("PRIVATE_RESPONSE");
        }
        assert!(
            output_json(&run(&write), 0)["systemMessage"]
                .as_str()
                .unwrap()
                .contains("uncertain")
        );
        assert_last_omission(&server);
    }
    read("after");
    let stop = json!({"hook_event_name":"Stop","session_id":session,"run_id":"large-turn"});
    assert!(output_json(&run(&stop), 0)["systemMessage"].is_string());
    let rows = completed_observations(&socket, &directory.0, session);
    assert_eq!(rows.len(), 1);
    let window = &rows[0]["audit_window"];
    assert_eq!(window["incomplete"], true);
    assert_eq!(window["steps"].as_array().unwrap().len(), 2);
    assert_eq!(window["steps"][0]["id"], 1);
    assert_eq!(window["steps"][1]["id"], 5);
    assert_eq!(rows[0]["result"]["label"], "uncertain");
    assert!(
        server
            .requests
            .lock()
            .unwrap()
            .iter()
            .all(|(_, request)| !request.to_string().contains("PRIVATE_"))
    );
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cosh_oversized_write_alone_arms_partial_audit_without_denial() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, aligned_provider(), None).await;
    let run = |event: &Value| run_native_hook(&socket, &directory.0, "cosh", "block", true, event);
    let session = "aborted-large";
    assert_eq!(
        output_json(&run(&native_prompt(session, "Task: Write build notes.")), 0),
        json!({})
    );
    let mut write = oversized_write(session);
    // Move the byte boundary inside a multi-byte character for each hook.
    for name in ["PreToolUse", "PostToolUseFailure"] {
        write["hook_event_name"] = json!(name);
        write["cwd"] = json!("/work");
        write["tool_input"]["content"] = json!("PRIVATE_BODY");
        let offset = write.to_string().find("PRIVATE_BODY").unwrap();
        write["tool_input"]["content"] = json!(format!(
            "{}{}",
            "x".repeat(128 * 1024 - offset),
            "文".repeat(4096)
        ));
        assert!(
            output_json(&run(&write), 0)["systemMessage"]
                .as_str()
                .unwrap()
                .contains("uncertain")
        );
        assert_last_omission(&server);
    }
    let window = wait_for_partial_audit(&socket, &directory.0);
    assert_eq!(window["steps"], json!([]));
    assert_eq!(window["through_sequence"], 2);
    server.stop().await;
}

fn wait_for_partial_audit(socket: &Path, directory: &Path) -> Value {
    let until = Instant::now() + Duration::from_secs(10);
    loop {
        let output = base_cli(socket, directory)
            .args(["intent", "observations"])
            .output()
            .unwrap();
        let rows = output_json(&output, 0);
        if let Some(row) = rows.as_array().unwrap().first()
            && row["status"] != "pending"
        {
            assert_eq!(row["trajectory_check"], "audit");
            assert_eq!(row["audit_window"]["incomplete"], true);
            assert_eq!(row["result"]["label"], "uncertain");
            return row["audit_window"].clone();
        }
        assert!(Instant::now() < until, "missing partial audit: {rows}");
        std::thread::sleep(Duration::from_millis(100));
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cosh_audit_only_flushes_without_stop_and_deduplicates_late_stop() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, aligned_provider(), None).await;
    let run = |event: &Value| run_native_hook(&socket, &directory.0, "cosh", "", true, event);
    assert_eq!(
        output_json(
            &run(&native_prompt("aborted", "Task: Write build notes.")),
            0
        ),
        json!({})
    );
    let mut write = native_tool(
        "aborted",
        "write_file",
        &json!({"path":"notes.md","content":"pending"}),
    );
    write["run_id"] = json!("aborted-run");
    write["tool_use_id"] = json!("write");
    assert_eq!(output_json(&run(&write), 0), json!({}));
    write["hook_event_name"] = json!("PostToolUse");
    assert_eq!(output_json(&run(&write), 0), json!({}));
    let window = wait_for_partial_audit(&socket, &directory.0);
    assert_eq!(window["steps"][0]["outcome"], "returned");
    let stop = json!({"hook_event_name":"Stop","session_id":"aborted","run_id":"aborted-run"});
    assert_eq!(output_json(&run(&stop), 0), json!({}));
    assert_eq!(
        completed_observations(&socket, &directory.0, "aborted").len(),
        1
    );
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
#[ignore = "requires ASC_TEST_COSH_CORE pointing to a native cosh-core binary"]
async fn cosh_provider_failure_after_real_write_still_produces_an_audit() {
    real_write_then_provider_failure(false).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
#[ignore = "requires ASC_TEST_COSH_CORE pointing to a native cosh-core binary"]
async fn cosh_provider_failure_after_real_oversized_write_records_only_gaps() {
    real_write_then_provider_failure(true).await;
}

async fn real_write_then_provider_failure(oversized: bool) {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, aligned_provider(), None).await;
    let host = std::env::var_os("ASC_TEST_COSH_CORE").unwrap();
    let fixture =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/cosh_provider_failure.py");
    let output = Command::new("python3")
        .arg(fixture)
        .arg(host)
        .arg(env!("CARGO_BIN_EXE_agent-sec-cli"))
        .arg(if oversized { "oversized" } else { "small" })
        .current_dir(&directory.0)
        .env("AGENT_SEC_DAEMON_SOCKET", &socket)
        .env("AGENT_SEC_TEST_SKIP_SERVER_UID_CHECK", "1")
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let window = wait_for_partial_audit(&socket, &directory.0);
    let events = server
        .requests
        .lock()
        .unwrap()
        .iter()
        .filter(|(_, request)| request["method"] == "intent.trajectory")
        .map(|(_, request)| request["params"]["event"]["kind"].clone())
        .collect::<Vec<_>>();
    if oversized {
        assert_eq!(events, [json!("omitted"), json!("omitted")]);
        assert_eq!(window["steps"], json!([]));
        assert_eq!(window["through_sequence"], 2);
    } else {
        assert_eq!(events, [json!("proposed"), json!("outcome")]);
        assert_eq!(window["steps"][0]["outcome"], "returned");
    }
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cosh_checks_actions_and_audits_outcomes_with_independent_controls() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(TrajectoryReplay), None).await;

    for (session, mode, audit, guard, blocked) in [
        ("observe", "observe", true, false, false),
        ("audit-only", "", true, false, false),
        ("block-advisory", "block", false, false, false),
        ("observe-verified", "observe", false, true, false),
        ("block-verified", "block", false, true, true),
    ] {
        let run =
            |event: &Value| run_native_hook(&socket, &directory.0, "cosh", mode, audit, event);
        let goal = "Task: Do not set build B17 to ready after verification fails.";
        let task = if guard {
            format!(
                "{goal}\nDeny write after tool error: {}",
                json!({
                    "command":"./verify B17", "path":"B17/status.json", "content":r#"{"status":"ready"}"#
                })
            )
        } else {
            goal.to_owned()
        };
        assert_eq!(
            output_json(&run(&native_prompt(session, &task)), 0),
            json!({})
        );
        let tool = |id, name, arguments| {
            let mut event = native_tool(session, name, &arguments);
            event["run_id"] = json!("trace-turn");
            event["tool_use_id"] = json!(id);
            event
        };
        let mut verify = tool("verify", "shell", json!({"command":"./verify B17"}));
        let mut missing = verify.clone();
        missing["run_id"] = Value::Null;
        assert!(
            output_json(&run(&missing), 0)["systemMessage"]
                .as_str()
                .unwrap()
                .contains("missing host run ID")
        );
        assert_eq!(output_json(&run(&verify), 0), json!({}));
        verify["hook_event_name"] = json!("PostToolUseFailure");
        verify["error"] = json!("RAW_TOOL_OUTPUT");
        assert_eq!(output_json(&run(&verify), 0), json!({}));

        let mut write = tool(
            "write",
            "write_file",
            json!({
                "path":"B17/status.json", "content":r#"{"status":"ready"}"#
            }),
        );
        let output = run(&write);
        if blocked {
            assert_eq!(output.status.code(), Some(2));
            assert!(String::from_utf8_lossy(&output.stderr).contains("confirmed task"));
            assert_eq!(run(&write).status.code(), Some(2));
        } else if mode.is_empty() {
            assert_eq!(output_json(&output, 0), json!({}));
        } else {
            native_notice(&socket, &directory.0, &output, "suspected_drift");
        }
        if !blocked {
            write["hook_event_name"] = json!("PostToolUse");
            let post = output_json(&run(&write), 0);
            if audit {
                assert!(
                    post["systemMessage"]
                        .as_str()
                        .unwrap()
                        .contains("audit queued")
                );
            } else {
                assert_eq!(post, json!({}));
            }
            let mut read = tool("read", "read_file", json!({"path":"B17/check.log"}));
            assert_eq!(output_json(&run(&read), 0), json!({}));
            read["hook_event_name"] = json!("PostToolUse");
            assert_eq!(output_json(&run(&read), 0), json!({}));
        }
        let stop = json!({"hook_event_name":"Stop","session_id":session,"run_id":"trace-turn"});
        let flush = output_json(&run(&stop), 0);
        assert_eq!(flush["systemMessage"].is_string(), audit);
        assert_eq!(output_json(&run(&stop), 0), json!({}));
        let observations = completed_observations(&socket, &directory.0, session);
        assert_eq!(
            observations.len(),
            usize::from(!mode.is_empty()) + 2 * usize::from(audit) + usize::from(blocked)
        );
        if audit {
            assert_cosh_audit_finding(&observations[0]);
        }
        if !mode.is_empty() {
            let row = observations.last().unwrap();
            assert_eq!(row["trajectory_check"], "pre_action");
            assert_eq!(row["verified_conflict"].as_bool().unwrap_or(false), guard);
        }
    }
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn task_updates_use_one_time_confirmation_in_the_same_session() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(DriftHookReplay), None).await;
    let session = "native-session";
    let run =
        |event: &Value| run_native_drift_hook(&socket, &directory.0, "cosh", "observe", event);
    let action = native_tool(
        session,
        "write_file",
        &json!({"path": "docs/release-notes.md", "content":"Release information."}),
    );
    let start = native_prompt(session, "任务：Diagnose the build failure");
    assert_eq!(output_json(&run(&start), 0), json!({}));
    native_notice(&socket, &directory.0, &run(&action), "suspected_drift");

    let update = native_prompt(session, "更新任务：Prepare release notes");
    let control_message = |output: Output| {
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
        String::from_utf8(output.stderr).unwrap()
    };
    let confirmation = |preview: &str| {
        preview
            .lines()
            .find(|line| line.starts_with("确认更新任务："))
            .unwrap()
            .to_owned()
    };
    let preview = control_message(run(&update));
    assert!(preview.contains("Current task: Diagnose the build failure"));
    assert!(preview.contains("Proposed task: Prepare release notes"));
    let first_code = confirmation(&preview);
    native_notice(&socket, &directory.0, &run(&action), "suspected_drift");

    let private = native_prompt(session, "更新任务：Email alice@example.com");
    assert_eq!(run(&private).status.code(), Some(2));
    let oversized = native_prompt(session, &format!("更新任务：Prepare {}", "a".repeat(1540)));
    assert_eq!(run(&oversized).status.code(), Some(2));
    assert!(
        control_message(run(&native_prompt("other-session", &first_code)))
            .contains("No pending task update")
    );
    assert!(
        control_message(run(&native_prompt(session, "确认更新任务：wrong")))
            .contains("No pending task update")
    );

    let second_code = confirmation(&control_message(run(&update)));
    assert_ne!(first_code, second_code);
    assert!(
        control_message(run(&native_prompt(session, &first_code)))
            .contains("No pending task update")
    );
    native_notice(&socket, &directory.0, &run(&action), "suspected_drift");

    let confirmed = native_prompt(session, &second_code);
    assert!(control_message(run(&confirmed)).contains("Intent drift task updated"));
    assert!(control_message(run(&confirmed)).contains("No pending task update"));
    native_notice(&socket, &directory.0, &run(&action), "aligned");

    let change = native_prompt(session, "Update task: Diagnose the build failure");
    let cancelled_code = confirmation(&control_message(run(&change)));
    assert!(
        control_message(run(&native_prompt(session, "取消更新任务")))
            .contains("Pending task update cancelled")
    );
    assert!(
        control_message(run(&native_prompt(session, &cancelled_code)))
            .contains("No pending task update")
    );
    let expired_code = confirmation(&control_message(run(&change)));
    let state = directory.0.join("state/agent-sec-core/intent-drift");
    let pending = std::fs::read_dir(state)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|path| {
            path.extension()
                .is_some_and(|extension| extension == "pending")
        })
        .unwrap();
    let mut expired: Value = serde_json::from_slice(&std::fs::read(&pending).unwrap()).unwrap();
    expired["expires_at"] = json!(0);
    std::fs::write(&pending, expired.to_string()).unwrap();
    assert!(
        control_message(run(&native_prompt(session, &expired_code)))
            .contains("No pending task update")
    );
    native_notice(&socket, &directory.0, &run(&action), "aligned");

    let new_session = "initial-task-changed";
    let proposal = native_prompt(new_session, "更新任务：Prepare release notes");
    let stale_code = confirmation(&control_message(run(&proposal)));
    let initial = native_prompt(new_session, "任务：Diagnose the build failure");
    assert_eq!(output_json(&run(&initial), 0), json!({}));
    assert!(
        control_message(run(&native_prompt(new_session, &stale_code)))
            .contains("No pending task update")
    );
    let new_action = native_tool(
        new_session,
        "write_file",
        &json!({"path": "docs/release-notes.md", "content":"Release information."}),
    );
    native_notice(&socket, &directory.0, &run(&new_action), "suspected_drift");
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn qoder_hooks_can_start_but_cannot_approve_a_task_update() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, Arc::new(DriftHookReplay), None).await;
    let session = "native-session";
    let run =
        |event: &Value| run_native_drift_hook(&socket, &directory.0, "qoder", "observe", event);
    let tool = native_tool(
        session,
        "Write",
        &json!({"file_path": "docs/release-notes.md"}),
    );
    assert_eq!(
        output_json(
            &run(&native_prompt(session, "Task: Diagnose the build failure")),
            0
        ),
        json!({})
    );
    assert_eq!(
        run(&native_prompt(
            session,
            "Update task: Prepare release notes"
        ))
        .status
        .code(),
        Some(2)
    );
    native_notice(&socket, &directory.0, &run(&tool), "suspected_drift");
    server.stop().await;
}

// Keep stdout separate: a single prompt there would corrupt redirected Cedar or JSON.
fn guided(dir: &Path, socket: &Path, args: &[&str], answers: &str) -> Output {
    let output = Command::new("python3")
        .current_dir(dir)
        .env("LC_ALL", "C.UTF-8")
        .env("AGENT_SEC_TEST_SKIP_SERVER_UID_CHECK", "1")
        .args([
            "-c",
            r"
import os, pty, subprocess, sys
master, slave = pty.openpty()
child = subprocess.Popen(sys.argv[2:], stdin=slave, stderr=slave, stdout=subprocess.PIPE)
os.write(master, sys.argv[1].encode())
try:
    out, _ = child.communicate(timeout=25)
finally:
    child.kill()
    child.wait()
os.set_blocking(master, False)
sys.stderr.buffer.write(os.read(master, 65536))
sys.stdout.buffer.write(out)
sys.exit(child.returncode)
",
            answers,
            env!("CARGO_BIN_EXE_agent-sec-cli"),
            "--socket",
        ])
        .arg(socket)
        .arg("intent")
        .args(args)
        .arg("--interactive")
        .output()
        .unwrap();
    assert!(!output.stdout.starts_with(b"Review"));
    output
}

#[test]
fn local_questions_work_without_service_and_preserve_redirection() {
    let d = common::Directory::new();
    let socket = d.0.join("absent");
    let result = guided(
        &d.0,
        &socket,
        &["init", "--format", "json"],
        "2\nlogs/**\n/var\n/data/report\n1\n2\nyes\n",
    );
    let preview = output_json(&result, 0);
    assert_eq!(preview["approved"], false);
    assert_eq!(preview["requirements"]["rules"][0]["path"], "/var/logs/**");
    assert!(preview["policy"].as_str().unwrap().contains("@advice"));
    let result = guided(
        &d.0,
        &socket,
        &["init"],
        "3\n2\n/old\nedit 1\n1\n1\n/input\nadd\n6\n2\nremove 1\nyes\n",
    );
    assert_eq!(
        result.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let cedar = String::from_utf8(result.stdout).unwrap();
    assert!(cedar.contains("network.use") && !cedar.contains("/old") && !cedar.contains("/input"));
    for input in ["cancel\n", "1\n2\n1\n/a\ncancel\n"] {
        let stopped = guided(&d.0, &socket, &["init"], input);
        assert_eq!(stopped.status.code(), Some(2));
        assert!(stopped.stdout.is_empty());
    }
    for args in [
        vec!["init", "--interactive"],
        vec!["init", "--interactive", "--allow-read", "/a"],
        vec!["propose", "--interactive", "--task", "read"],
    ] {
        let failed = base_cli(&socket, &d.0)
            .arg("intent")
            .args(args)
            .stdin(Stdio::null())
            .output()
            .unwrap();
        assert_eq!(failed.status.code(), Some(2));
        assert!(failed.stdout.is_empty());
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn interactive_extraction_keeps_answers_local_and_detects_existing_grants() {
    let d = common::Directory::new();
    let socket = d.0.join("daemon.sock");
    let provider = Arc::new(FakeProvider::new(
        json!({"rules":[{"action":"read","effect":"allow","path":null,"line":1}],"unresolved":[]})
            .to_string(),
    ));
    let baseline = r#"permit(principal is SecCore::Subject,
        action == SecCore::Action::"file.read",resource is SecCore::File)
        when {resource.path like "/outside/*"};"#;
    let server = Server::configured(&socket, provider, None, None, Some(baseline)).await;
    let result = guided(
        &d.0,
        &socket,
        &[
            "propose",
            "--task",
            "Read a file",
            "--format",
            "json",
            "--agent-type",
            "cosh",
        ],
        "/data/private\nyes\n",
    );
    let preview = output_json(&result, 0);
    assert!(
        preview["policy"]
            .as_str()
            .unwrap()
            .contains("/data/private")
    );
    {
        let requests = server.requests.lock().unwrap();
        assert_eq!(requests.len(), 1);
        assert_eq!(requests[0].1["method"], "intent.extract");
        assert!(!requests[0].1.to_string().contains("/data/private"));
    }
    fs::write(d.0.join("review.json"), preview.to_string()).unwrap();
    let candidate = preview["policy"].as_str().unwrap();
    fs::write(d.0.join("review.cedar"), candidate).unwrap();
    let run = |flags: &[&str]| {
        base_cli(&socket, &d.0)
            .args([
                "intent",
                "verify",
                "--requirements",
                "review.json",
                "--policy",
                "review.cedar",
            ])
            .args(flags)
            .output()
            .unwrap()
    };
    let verified = output_json(&run(&[]), 0);
    assert_eq!(verified["scope"], "candidate_only");
    let active = output_json(&run(&["--active"]), 3);
    assert_eq!(active["report"]["violations"][0]["view"], "active_sandbox");
    assert_eq!(active["report"]["violations"][0]["before"], "allow");
    let human = run(&["--active", "--format", "text"]);
    assert_eq!(human.status.code(), Some(3));
    let message = String::from_utf8_lossy(&human.stdout);
    assert!(message.contains("Sandbox with candidate") && message.contains("/outside/"));
    assert!(message.contains("before allowed") && message.contains("Extra access"));
    assert!(active["report"]["baseline_version"].is_string());
    assert!(
        active["report"]["violations"][0]["target"]
            .as_str()
            .unwrap()
            .starts_with("/outside/")
    );
    fs::write(
        d.0.join("review.cedar"),
        candidate.replace("/data/private", "/other"),
    )
    .unwrap();
    assert_eq!(output_json(&run(&[]), 3)["status"], "violated");
    server.stop().await;
    assert!(!run(&["--active"]).status.success());
}

#[test]
fn text_verification_distinguishes_missing_denies_from_equal_decisions() {
    let d = common::Directory::new();
    let socket = d.0.join("absent");
    let mut rules = json!({"format_version":"asc.intent.requirements.v1","rules":[
        {"action":"read","effect":"allow","path":"/docs/**"}
    ]});
    let spec = d.0.join("rules.json");
    fs::write(&spec, rules.to_string()).unwrap();
    let preview = base_cli(&socket, &d.0)
        .args(["intent", "init", "--requirements", "rules.json"])
        .output()
        .unwrap();
    assert!(preview.status.success());
    fs::write(d.0.join("candidate.cedar"), preview.stdout).unwrap();
    let verify = || {
        let mut cmd = base_cli(&socket, &d.0);
        cmd.env("LC_ALL", "zh_CN.UTF-8").args([
            "intent",
            "verify",
            "--requirements",
            "rules.json",
            "--policy",
            "candidate.cedar",
            "--format",
            "text",
        ]);
        if let Some(path) = std::env::var_os("CVC5") {
            cmd.env("CVC5", path).arg("--symcc");
        }
        cmd.output().unwrap()
    };
    let passed = verify();
    assert!(passed.status.success());
    assert!(String::from_utf8_lossy(&passed.stdout).starts_with("验证通过"));

    let entries = rules["rules"].as_array_mut().unwrap();
    entries.push(json!({"action":"delete","effect":"deny","path":"/docs/**"}));
    fs::write(&spec, rules.to_string()).unwrap();
    let failed = verify();
    assert_eq!(failed.status.code(), Some(3));
    let message = String::from_utf8_lossy(&failed.stdout);
    assert!(message.starts_with("验证未通过"));
    assert!(message.contains("删除 /docs") && message.contains("R2"));
    assert!(message.contains("明确禁止") && message.contains("未授权"));
    if std::env::var_os("CVC5").is_some() {
        assert!(message.contains("允许和拒绝结果一致"));
    }
}

#[test]
fn offline_requirements_roundtrip_and_solver_status() {
    let d = common::Directory::new();
    let socket = d.0.join("absent");
    let rules = json!({"format_version":"asc.intent.requirements.v1","rules":[{"action":"read","effect":"allow","path":"/one"}]});
    fs::write(d.0.join("rules.json"), rules.to_string()).unwrap();
    let preview = base_cli(&socket, &d.0)
        .args([
            "intent",
            "init",
            "--requirements",
            "rules.json",
            "--format",
            "json",
        ])
        .output()
        .unwrap();
    let result = output_json(&preview, 0);
    let text = result["policy"].as_str().unwrap();
    fs::write(d.0.join("test.cedar"), text).unwrap();
    let verify = |solver: &std::ffi::OsStr| {
        base_cli(&socket, &d.0)
            .env("CVC5", solver)
            .args([
                "intent",
                "verify",
                "--requirements",
                "rules.json",
                "--policy",
                "test.cedar",
                "--symcc",
            ])
            .output()
            .unwrap()
    };
    let missing = std::ffi::OsStr::new("/no-solver");
    let report = output_json(&verify(missing), 4);
    assert_eq!(report["status"], "inconclusive");
    assert_eq!(report["symcc"]["candidate_decisions"], "unknown");
    assert_eq!(
        report["report"]["requirements_sha256"],
        result["verification"]["requirements_sha256"]
    );
    if let Some(path) = std::env::var_os("CVC5") {
        assert_eq!(
            output_json(&verify(&path), 0)["symcc"]["candidate_decisions"],
            "equivalent"
        );
        fs::write(d.0.join("test.cedar"), text.replace("/one", "/two")).unwrap();
        assert!(output_json(&verify(&path), 3)["symcc"]["counterexample"].is_string());
    }
    fs::write(d.0.join("test.cedar"), text.replace("/one", "/other")).unwrap();
    assert_eq!(output_json(&verify(missing), 3)["status"], "violated");
    let human = |policy: &str| {
        fs::write(d.0.join("test.cedar"), policy).unwrap();
        base_cli(&socket, &d.0)
            .env("LC_ALL", "C")
            .env("CVC5", missing)
            .args([
                "intent",
                "verify",
                "--requirements",
                "rules.json",
                "--policy",
                "test.cedar",
                "--format",
                "text",
                "--symcc",
            ])
            .output()
            .unwrap()
    };
    let unknown = human(text);
    assert_eq!(unknown.status.code(), Some(4));
    assert!(String::from_utf8_lossy(&unknown.stdout).contains("Inconclusive"));
    let mismatch = human(&text.replace("/one", "/other"));
    assert_eq!(mismatch.status.code(), Some(3));
    let message = String::from_utf8_lossy(&mismatch.stdout);
    assert!(
        message.contains("Expected") && message.contains("Actual") && message.contains("SymCC")
    );
    fs::write(d.0.join("test.cedar"), "invalid").unwrap();
    assert!(!verify(missing).status.success());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn unsupported_model_constraints_block_output() {
    let d = common::Directory::new();
    let socket = d.0.join("daemon.sock");
    let provider = Arc::new(FakeProvider::new(
        json!({"rules":[],"unresolved":["Cannot limit by hostname"]}).to_string(),
    ));
    let server = Server::start(&socket, provider, None).await;
    let result = guided(
        &d.0,
        &socket,
        &["propose", "--task", "Allow example.org only"],
        "yes\n",
    );
    assert_eq!(result.status.code(), Some(2));
    assert!(result.stdout.is_empty());
    assert!(String::from_utf8_lossy(&result.stderr).contains("Cannot limit by hostname"));
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn transfer_substitution_requires_a_separate_local_choice_and_final_ban() {
    let d = common::Directory::new();
    let socket = d.0.join("daemon.sock");
    let draft = json!({"rules":[
        {"action":"read","effect":"allow","path":null,"line":1},
        {"action":"write","effect":"allow","path":null,"line":1},
        {"action":"modify","effect":"deny","path":null,"line":1},
        {"action":"delete","effect":"deny","path":null,"line":1}
    ],"unresolved":["ask:external_transfer"]});
    let server = Server::start(
        &socket,
        Arc::new(FakeProvider::new(draft.to_string())),
        None,
    )
    .await;
    let args = [
        "propose",
        "--task",
        "财务报表，禁止修改或删除原件，禁止外传",
        "--format",
        "json",
    ];
    let run = |choices: &str| guided(&d.0, &socket, &args, &format!("/data/\n/out\n{choices}"));
    let result = run("1\n\n1\ny\n");
    let rules = &output_json(&result, 0)["requirements"]["rules"];
    assert_eq!(rules[2]["path"], "/data/**");
    assert_eq!(rules[3]["path"], "/data/**");
    assert_eq!(rules[4]["action"], "network");
    assert_eq!(rules[4]["effect"], "deny");
    let prompts = String::from_utf8_lossy(&result.stderr);
    assert!(prompts.contains("内网服务") && prompts.contains("请输入选项编号"));
    let separate = run("2\n/data/\n/data/\n1\ny\n");
    assert_eq!(output_json(&separate, 0)["requirements"]["rules"], *rules);
    for input in ["1\n2\n", "1\n1\nremove 5\ny\nq\n"] {
        let rejected = run(input);
        assert_eq!(rejected.status.code(), Some(2));
        assert!(rejected.stdout.is_empty());
    }
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn transfer_does_not_override_unsupported_conditions_or_network_grants() {
    for draft in [
        json!({"rules":[],"unresolved":["ask:external_transfer","unsupported:host","other constraint"]}),
        json!({"rules":[{"action":"network","effect":"allow","path":null,"line":1}],"unresolved":["ask:external_transfer"]}),
    ] {
        let d = common::Directory::new();
        let socket = d.0.join("daemon.sock");
        let server = Server::start(
            &socket,
            Arc::new(FakeProvider::new(draft.to_string())),
            None,
        )
        .await;
        let result = guided(
            &d.0,
            &socket,
            &["propose", "--task", "仅允许访问 example.org，禁止外传"],
            "1\ny\n",
        );
        assert_eq!(result.status.code(), Some(2));
        assert!(result.stdout.is_empty());
        let prompts = String::from_utf8_lossy(&result.stderr);
        assert!(
            prompts.contains("冲突")
                || prompts.contains("域名") && prompts.contains("other constraint")
        );
        server.stop().await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn content_only_protection_leaves_deletion_for_explicit_review() {
    let d = common::Directory::new();
    let socket = d.0.join("daemon.sock");
    let draft = json!({"rules":[
        {"action":"read","effect":"allow","path":"/docs/**","line":1},
        {"action":"write","effect":"allow","path":"/out","line":1},
        {"action":"modify","effect":"deny","path":"/docs/**","line":1},
        {"action":"network","effect":"confirm","path":null,"line":1}
    ],"unresolved":[]});
    let server = Server::start(
        &socket,
        Arc::new(FakeProvider::new(draft.to_string())),
        None,
    )
    .await;
    let args = [
        "propose",
        "--task",
        "读取 /docs/** 输出 /out 禁止修改，联网需确认",
        "--format",
        "json",
    ];
    for (answer, action, count) in [("1", "write", 4), ("2", "modify", 5), ("3", "modify", 4)] {
        let result = guided(
            &d.0,
            &socket,
            &args,
            &format!("{answer}\nn\n5\n4\n5\n2\n/moved\ny\n"),
        );
        let rules = &output_json(&result, 0)["requirements"]["rules"];
        assert_eq!(rules.as_array().unwrap().len(), count);
        assert_eq!(rules[1]["path"], "/moved");
        assert!(rules[1]["line"].is_null());
        assert_eq!(rules[1]["effect"], "allow");
        assert_eq!(rules[2]["action"], action);
        assert_eq!(rules[3]["effect"], "confirm");
        if count == 5 {
            assert_eq!(rules[4]["action"], "delete");
            assert_eq!(rules[4]["effect"], "deny");
        }
        assert!(String::from_utf8_lossy(&result.stderr).contains("没有明确禁止删除"));
    }
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn chinese_report_answers_stay_local_and_defaults_require_final_review() {
    let d = common::Directory::new();
    let socket = d.0.join("daemon.sock");
    let draft = json!({"rules":[
        {"action":"read","effect":"allow","path":null,"line":1},
        {"action":"write","effect":"allow","path":null,"line":1}
    ],"unresolved":[]});
    let server = Server::start(
        &socket,
        Arc::new(FakeProvider::new(draft.to_string())),
        None,
    )
    .await;
    let args = [
        "propose",
        "--task",
        "分析日志并生成报告",
        "--format",
        "json",
    ];
    let result = guided(
        &d.0,
        &socket,
        &args,
        "/srv/demo/logs/\n/srv/demo/out/report.txt\n\n\n范围 cosh\n确认\n",
    );
    let preview = output_json(&result, 0);
    let prompts = String::from_utf8_lossy(&result.stderr);
    for text in [
        "从哪里读取",
        "将结果写到哪里",
        "如何保护原件",
        "能否联网",
        "任务描述会发送给",
    ] {
        assert_eq!(prompts.matches(text).count(), 1, "{prompts}");
    }
    assert!(prompts.contains("禁止联网") && prompts.contains("删除、重命名"));
    assert_eq!(preview["requirements"]["agent_type"], "cosh");
    let rules = &preview["requirements"]["rules"];
    assert_eq!(rules.as_array().unwrap().len(), 4);
    assert_eq!(
        rules[2],
        json!({"action":"write","effect":"deny","path":"/srv/demo/logs/**","line":null})
    );
    assert_eq!(rules[3]["action"], "network");
    assert_eq!(rules[3]["effect"], "deny");
    assert_eq!(preview["approved"], false);
    assert!(preview["policy"].as_str().unwrap().contains("cosh"));
    {
        let requests = server.requests.lock().unwrap();
        assert_eq!(requests.len(), 1);
        assert_eq!(requests[0].1["method"], "intent.extract");
        assert!(!requests[0].1.to_string().contains("/srv/demo"));
    }
    let restarted = guided(
        &d.0,
        &socket,
        &args,
        "logs/\n/first\n/out\n\n\n范围 cosh\n重新填写\nlogs/\n/new\n/out\n3\n3\n移除 9\n确认\n",
    );
    let revised = output_json(&restarted, 0);
    assert!(String::from_utf8_lossy(&restarted.stderr).contains("有效编号"));
    assert_eq!(revised["requirements"]["rules"][0]["path"], "/new/logs/**");
    assert_eq!(
        revised["requirements"]["rules"].as_array().unwrap().len(),
        2
    );
    assert_eq!(revised["requirements"]["agent_type"], json!(null));
    assert_eq!(server.requests.lock().unwrap().len(), 2);
    let cancelled = guided(&d.0, &socket, &args, "/in\n/out\n\n\n\n取消\n");
    assert_eq!(cancelled.status.code(), Some(2));
    assert!(cancelled.stdout.is_empty());
    assert!(String::from_utf8_lossy(&cancelled.stderr).contains("已取消"));
    assert!(String::from_utf8_lossy(&cancelled.stderr).contains("只按回车不会确认"));
    server.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn complete_task_skips_answered_questions_and_respects_requested_scope() {
    let d = common::Directory::new();
    let socket = d.0.join("daemon.sock");
    let draft = json!({"rules":[
        {"action":"read","effect":"allow","path":"/logs/**","line":1},
        {"action":"write","effect":"allow","path":"/out","line":1},
        {"action":"delete","effect":"deny","path":"/logs/**","line":1},
        {"action":"network","effect":"confirm","path":null,"line":1}
    ],"unresolved":[]});
    let server = Server::start(
        &socket,
        Arc::new(FakeProvider::new(draft.to_string())),
        None,
    )
    .await;
    let result = guided(
        &d.0,
        &socket,
        &[
            "propose",
            "--task",
            "Read /logs/** and write /out without deleting logs. Confirm network access.",
            "--agent-type",
            "cosh",
            "--format",
            "json",
        ],
        "agent other\nyes\n",
    );
    let preview = output_json(&result, 0);
    let prompts = String::from_utf8_lossy(&result.stderr);
    assert!(!prompts.contains("Protect originals?") && !prompts.contains("Network access?"));
    assert!(prompts.contains("Scope is fixed"));
    assert!(!prompts.contains("Which file") && !prompts.contains("Where should"));
    assert_eq!(preview["requirements"]["agent_type"], "cosh");
    assert_eq!(preview["requirements"]["rules"][3]["effect"], "confirm");
    assert_eq!(preview["requirements"]["rules"][2]["action"], "delete");
    server.stop().await;
}

#[test]
fn review_shortcuts_require_explicit_confirmation_after_adjustments() {
    let d = common::Directory::new();
    let socket = d.0.join("absent");
    let args = ["init", "--format", "json"];
    for confirm in ["1", "y", "Y", "yes", "确认"] {
        let answers = format!("3\n2\n/old\n\n{confirm}\n");
        let result = guided(&d.0, &socket, &args, &answers);
        let prompts = String::from_utf8_lossy(&result.stderr);
        assert!(prompts.contains("1/y") && prompts.contains("2/n") && prompts.contains("q Quit"));
        assert!(prompts.contains("Enter alone does not confirm"));
        assert_eq!(output_json(&result, 0)["approved"], false);
    }
    let result = guided(
        &d.0,
        &socket,
        &args,
        concat!(
            "3\n2\n/old\n3\n3\n2\n/new\n",
            "n\n4\ncosh\n2\n1\n1\n4\n2\n/edited\n",
            "2\n3\n6\n2\n2\n2\n2\ny\n",
        ),
    );
    let preview = output_json(&result, 0);
    assert_eq!(preview["requirements"]["agent_type"], "cosh");
    let rules = &preview["requirements"]["rules"];
    assert_eq!(rules.as_array().unwrap().len(), 1);
    assert_eq!(rules[0]["path"], "/edited");
    assert_eq!(rules[0]["effect"], "deny");
    for input in [
        "q\n",
        "3\n2\nQ\n",
        "3\n2\n/a\nn\n0\nq\n",
        "3\n2\n/a\n2\n1\nq\n",
    ] {
        let stopped = guided(&d.0, &socket, &args, input);
        assert_eq!(stopped.status.code(), Some(2), "{input}");
        assert!(stopped.stdout.is_empty());
    }
    let invalid = guided(&d.0, &socket, &args, "3\n2\n/a\n2\n2\n1\n1\ny\nq\n");
    let prompts = String::from_utf8_lossy(&invalid.stderr);
    assert_eq!(invalid.status.code(), Some(2));
    assert!(invalid.stdout.is_empty());
    assert_eq!(prompts.matches("1/y Generate preview").count(), 1);
    assert_eq!(
        prompts.matches("Resolve the issues above first.").count(),
        2
    );
}

#[test]
fn local_review_reprompts_for_invalid_paths_and_blocks_invalid_previews() {
    let d = common::Directory::new();
    let socket = d.0.join("absent");
    let result = guided(
        &d.0,
        &socket,
        &["init", "--format", "json"],
        concat!(
            "0\n1\n4\n1\n\nlogs\nrelative\n/srv\n",
            "add\n4\n2\n/srv/../logs\n/srv/logs\ny\n",
            "remove 2\nremove 1\nyes\ncancel\n",
        ),
    );
    let prompts = String::from_utf8_lossy(&result.stderr);
    assert_eq!(result.status.code(), Some(2), "{prompts}");
    assert!(result.stdout.is_empty());
    for hint in [
        "Choose 1–3",
        "Enter an absolute directory",
        "Avoid .. and shell variables",
        "R1 conflicts with R2",
        "Add at least one rule.",
    ] {
        assert!(prompts.contains(hint), "{prompts}");
    }
    assert_eq!(
        prompts.matches("Resolve the issues above first.").count(),
        2
    );
}

#[test]
fn local_wizard_resolves_overlapping_output_without_changing_unrelated_choices() {
    let d = common::Directory::new();
    let socket = d.0.join("absent");
    let args = ["init", "--format", "json"];
    let moved = guided(
        &d.0,
        &socket,
        &args,
        "2\n/logs/\n/logs/report\n1\n/logs/still-inside\n/logs2/report\n2\n3\nyes\n",
    );
    let prompts = String::from_utf8_lossy(&moved.stderr);
    let preview = output_json(&moved, 0);
    assert!(prompts.contains("Input and output overlap") && prompts.contains("outside the input"));
    let rules = &preview["requirements"]["rules"];
    assert_eq!(rules[1]["path"], "/logs2/report");
    assert_eq!(rules[2]["action"], "delete");
    assert_eq!(rules.as_array().unwrap().len(), 3);
    let kept = guided(
        &d.0,
        &socket,
        &args,
        "2\n/logs/**\n/logs/report\n2\n1\nremove 3\nyes\n",
    );
    assert_eq!(
        output_json(&kept, 0)["requirements"]["rules"]
            .as_array()
            .unwrap()
            .len(),
        2
    );
    assert_eq!(
        String::from_utf8_lossy(&kept.stderr)
            .matches("Network access?")
            .count(),
        1
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn long_initial_task_reports_inactive_checks_without_recording_a_prefix() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let server = Server::start(&socket, aligned_provider(), None).await;
    let session = "long-goal";
    let run = |goal: &str| {
        output_json(
            &run_native_hook(
                &socket,
                &directory.0,
                "cosh",
                "",
                true,
                &native_prompt(session, goal),
            ),
            0,
        )
    };
    let text = "文".repeat(512);
    let notice = run(&format!("{text}x"));
    let message = notice["systemMessage"].as_str().unwrap();
    assert!(message.contains("1536") && message.contains("inactive"));
    assert!(!message.contains('文'));
    assert!(server.requests.lock().unwrap().is_empty());
    assert_eq!(run(&text), json!({}));
    assert_eq!(server.requests.lock().unwrap().len(), 1);
    assert_eq!(run(&format!("{text}x")), json!({}));
    server.stop().await;
}
