//! DPROC-PID-001 uses live Linux processes, `SQLite`, Cedar and simulated Sight peers.

use super::*;
use asc_agentsight_client::{ProcProcessIdentityResolver, UreqAgentSightTransport};
use asc_daemon_core::RootManagedPrincipalPolicy;
use asc_daemon_handler::{DaemonDispatcher, JsonRejectionEncoder, QueryHandler};
use asc_daemon_service::{BoundUnixSocket, ShutdownToken, UnixService};
use asc_foundation_types::Revision;
use asc_policy_repository::{BindingStateSnapshot, Deployment};
use asc_policy_translator_agentsight::AgentSightTranslator;
use asc_policy_types::authoring::PolicySource;
use asc_policy_types::binding::{BindingInstance, BindingStatus, BindingView, PreparedBinding};
use asc_policy_types::cedar::CedarPolicySource;
use asc_policy_types::policy::{DeploymentBackend, DeploymentSelection};
use asc_policy_types::process_discovery::ProcessIdentity;
use asc_policy_types::scope::ScopeSelector;
use asc_policy_types::target::{Presence, TranslationOutcome};
use serde_json::{Value, json};
use std::process::{Command, Stdio};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, UnixListener, UnixStream};
use tokio::task::JoinHandle;

const PUBLIC_OBJECT: &str = "/data/report.csv";
const EVENT_ID: &str = "8745b87b-ecac-4c19-a698-010eb39642a8";
const OTHER_ID: &str = "a168fab6-f93d-4e62-b3ef-809658be4a40";
const WRITE_ID: &str = "90000000-0000-4000-8000-000000000001";
const OLDER_ID: &str = "d525d62c-2a3d-570b-9c25-d29c336c1d87";

fn request_frame(agent: &ProcessIdentity) -> Value {
    let now = monotonic_ns().unwrap();
    json!({"pid":agent.pid,
        "start_ns":now.saturating_sub(30_000_000_000).max(1),"end_ns":now})
}

fn installed(
    client: &AgentSightClient<UreqAgentSightTransport, ProcProcessIdentityResolver>,
    root: ProcessIdentity,
    phase: BindingStatus,
) -> (SqlitePolicyRepository, Value) {
    let mut spec: PreparedBinding = serde_json::from_str(include_str!(
        "../../../../crates/asc-policy-types/tests/fixtures/prepared-binding.json"
    ))
    .unwrap();
    spec.scope.selector = ScopeSelector::Pid { pid: root.pid };
    spec.scope.instance = BindingInstance::Process(root);
    spec.policy.template = PolicySource::Cedar(CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text:
            r#"forbid(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
            when { resource.path == "/data/report.csv" };"#
                .into(),
    });
    spec.policy.deployment = Some(DeploymentSelection {
        backend: DeploymentBackend::ActPlane,
        statement_ids: ["policy0".to_owned()].into(),
        fragments: std::collections::BTreeMap::new(),
        skipped: vec![],
    });
    let TranslationOutcome::Translated(plan) = AgentSightTranslator.translate(&spec).unwrap()
    else {
        panic!("missing process policy")
    };
    let prepared = client.prepare_apply(&plan).unwrap();
    let content: Value = serde_json::from_slice(&prepared.content).unwrap();
    let request: Vec<u8> = serde_json::from_value(content["request"].clone()).unwrap();
    let request: Value = serde_json::from_slice(&request).unwrap();
    assert_eq!(request["binding_id"], prepared.target.id);
    assert_ne!(request["binding_id"], spec.binding_id.as_str());
    let revision = spec.binding_revision;
    // A newer desired revision never reached Sight. Only the retained
    // deployment can explain a denial, even while withdrawal is pending.
    spec.binding_revision = revision.checked_next().unwrap();
    spec.policy.revision = Revision::new(2).unwrap();
    let snapshot = BindingStateSnapshot {
        binding: BindingView {
            spec,
            status: phase.into(),
        },
        status_version: 2,
        deployments: vec![Deployment {
            target: prepared.target,
            revision,
            presence: Presence::Present,
            last_confirmed: Some(Presence::Present),
        }],
    };
    (
        SqlitePolicyRepository::with_binding_states(vec![snapshot]).unwrap(),
        json!({"request":request,"state":"enforced","domain_id":9}),
    )
}

async fn list_bindings(listener: &UnixListener, binding: &Value, before_reply: impl FnOnce()) {
    let (mut stream, _) = listener.accept().await.unwrap();
    let mut line = String::new();
    BufReader::new(&mut stream)
        .read_line(&mut line)
        .await
        .unwrap();
    let req: Value = serde_json::from_str(&line).unwrap();
    assert_eq!(req["protocol_version"], 5);
    assert_eq!(req["command"], json!({"command":"list_bindings"}));
    before_reply();
    let bindings = if binding.is_null() {
        json!([])
    } else {
        json!([binding])
    };
    let reply = json!({"request_id":req["request_id"],"protocol_version":5,
        "result":{"Ok":{"response":"bindings","data":bindings}}});
    stream
        .write_all(format!("{reply}\n").as_bytes())
        .await
        .unwrap();
}

async fn violations(listener: &TcpListener, events: &Value, case: &str) {
    let (mut stream, _) = listener.accept().await.unwrap();
    let mut reader = BufReader::new(&mut stream);
    let mut line = String::new();
    reader.read_line(&mut line).await.unwrap();
    assert_eq!(line, "GET /api/enforcement/violations HTTP/1.1\r\n");
    loop {
        line.clear();
        assert!(reader.read_line(&mut line).await.unwrap() > 0);
        assert!(
            !line
                .split_once(':')
                .is_some_and(|(name, _)| name.eq_ignore_ascii_case("authorization")),
            "diagnostic GET must not send management credentials"
        );
        if line == "\r\n" {
            break;
        }
    }
    let status = match case {
        "challenge" => "401 Unauthorized\r\nWWW-Authenticate: Bearer",
        "redirect" => "302 Found\r\nLocation: /api/enforcement/violations",
        _ => "200 OK",
    };
    let payload = json!({"violations":events}).to_string();
    let response = format!(
        "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
        payload.len()
    );
    stream.write_all(response.as_bytes()).await.unwrap();
}

fn violation(binding: &Value, agent: &ProcessIdentity) -> Value {
    let now = u64::try_from(
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos(),
    )
    .unwrap();
    json!({"event_id":EVENT_ID,"binding_id":binding["request"]["binding_id"],
        "policy_id":binding["request"]["policy_id"],"policy_revision":"1",
        "pid":agent.pid, "process_start_time":agent.start_time,
        "occurred_at_ns":now,"observed_at_ns":now,
        "operation":"read","target":"report.csv","blocked":true,"killed":false,
        "rule_id":"file-protection-target-1","effect":"block",
        "reason":"structured file protection target 1 (exact_file /data/report.csv)"})
}

async fn send_query(
    path: &Path,
    binding: &Value,
    enforcer: &UnixListener,
    api: &TcpListener,
    input: &Value,
    events: &Value,
    case: &str,
) -> (Vec<Value>, usize, usize) {
    let input = json!({"method":"violations.query","params":input});
    let mut stream = UnixStream::connect(path).await.unwrap();
    stream
        .write_all(format!("{input}\n").as_bytes())
        .await
        .unwrap();
    let mut line = String::new();
    let mut polls = 0;
    let mut reads = 0;
    let mut current = binding.clone();
    loop {
        let output = if case == "late" && polls == 0 {
            json!([])
        } else {
            events.clone()
        };
        tokio::select! {
            // No read task runs concurrently with the fixture writes.
            result = stream.read_to_string(&mut line) => { result.unwrap(); break; }
            () = list_bindings(enforcer, &current, || {}) => {
                reads += 1;
                if case == "replaced" { current["domain_id"] = json!(11); }
            }
            () = violations(api, &output, case) => {
                polls += 1;
            }
        }
    }
    assert_eq!(line.lines().count(), 1);
    let response: Value = serde_json::from_str(&line).unwrap();
    assert!(!response["requestId"].as_str().unwrap().is_empty());
    if matches!(
        case,
        "challenge" | "redirect" | "ambiguous" | "replaced" | "invalid revision"
    ) {
        assert_eq!(
            response["error"]["code"], "unavailable",
            "{case}: {response}"
        );
        assert!(response.get("result").is_none());
        assert!(!line.contains("/data/"));
        return (vec![], reads, polls);
    }
    let body = &response["result"];
    assert!(response.get("error").is_none(), "{case}: {response}");
    // Only the upstream reason may contain private text or the original path.
    for mut hit in body["violations"].as_array().unwrap().iter().cloned() {
        hit.as_object_mut().unwrap().remove("reason");
        let fields = hit.to_string();
        assert!(!fields.contains("private detail") && !fields.contains("/data/"));
        assert!(!fields.contains("secret.csv"));
    }
    assert_eq!(
        body.get("truncated"),
        (case == "limited").then_some(&Value::Bool(true))
    );
    (body["violations"].as_array().unwrap().clone(), reads, polls)
}

fn mismatches(agent: &ProcessIdentity) -> Vec<(&'static str, Value)> {
    vec![
        ("process_start_time", json!(agent.start_time + 1)),
        ("operation", json!("ordinary_write")),
        ("target", json!("/other/report.csv")),
        ("blocked", json!(false)),
        ("effect", json!("notify")),
        ("killed", json!(true)),
        ("binding_id", json!(EVENT_ID)),
        ("policy_revision", json!("2")),
        ("occurred_at_ns", json!(1)),
        ("policy_id", json!(EVENT_ID)),
        ("rule_id", json!("file-protection-target-2")),
    ]
}

#[test]
fn dproc_pid_001_discards_results_when_the_pinned_process_exits() {
    let mut child = Command::new("cat").stdin(Stdio::piped()).spawn().unwrap();
    let stat = fs::File::open(format!("/proc/{}/stat", child.id())).unwrap();
    let result = pinned_lookup(&stat, || {
        assert!(child.wait().unwrap().success());
        Some(Vec::new())
    });
    assert!(result.is_none());
}

const THREAD_FIXTURE: &str = "ASC_DPROC_THREAD_FIXTURE";

#[tokio::test]
async fn dproc_pid_001_ancestor_binding_is_only_a_candidate() {
    if let Some(path) = std::env::var_os(THREAD_FIXTURE) {
        // Linux comm can end mid-codepoint after truncation to 15 bytes.
        const NAME: &[u8] = b"agent (worker)\xe6";
        fs::write("/proc/self/comm", NAME).unwrap();
        // Make the worker start in a different tick from its thread group.
        std::thread::sleep(Duration::from_millis(40));
        std::thread::spawn(move || {
            fs::write("/proc/thread-self/comm", NAME).unwrap();
            let task = fs::read_link("/proc/thread-self").unwrap();
            let tid = task.file_name().unwrap().to_str().unwrap().parse().unwrap();
            let ticks = ProcProcessIdentityResolver.process_start_time(tid).unwrap();
            fs::write(path, ticks.to_string()).unwrap();
            std::io::stdin().read_line(&mut String::new()).unwrap();
        })
        .join()
        .unwrap();
        return;
    }
    tokio::time::timeout(Duration::from_secs(12), exercise_matches())
        .await
        .unwrap();
}

async fn threaded_child(directory: &Path) -> (std::process::Child, u64) {
    let ready = directory.join("thread-start");
    let mut sibling = Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            "file_diagnostic::tests::dproc_pid_001_ancestor_binding_is_only_a_candidate",
        ])
        .env(THREAD_FIXTURE, &ready)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .spawn()
        .unwrap();
    loop {
        if let Some(ticks) = fs::read_to_string(&ready)
            .ok()
            .and_then(|s| s.parse::<u64>().ok())
        {
            return (sibling, ticks);
        }
        assert!(sibling.try_wait().unwrap().is_none());
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

struct Fixture {
    path: PathBuf,
    enforcer: UnixListener,
    api: TcpListener,
    binding: Value,
    client: Arc<AgentSightClient<UreqAgentSightTransport, ProcProcessIdentityResolver>>,
    stop: ShutdownToken,
    server: JoinHandle<()>,
}

async fn diagnostic_fixture(tmp: &Path, phase: BindingStatus) -> Fixture {
    let socket = tmp.join("sight.sock");
    let enforcer = UnixListener::bind(&socket).unwrap();
    let path = tmp.join("daemon.sock");
    let api = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}/api", api.local_addr().unwrap());
    let client = Arc::new(AgentSightClient::new_local_diagnostics(&base).unwrap());
    let root = client.current_process(std::process::id()).unwrap();
    let (db, binding) = installed(&client, root, phase);
    let lookup = client.clone();
    let (stop, server) = run_daemon(&path, true, move |query, deadline| {
        lookup_process(&db, &lookup, &socket, &query, Some(PUBLIC_OBJECT), deadline)
    });
    Fixture {
        path,
        enforcer,
        api,
        binding,
        client,
        stop,
        server,
    }
}

#[tokio::test]
async fn dproc_pid_001_withdrawal_still_requires_a_live_deployment() {
    for phase in [
        BindingStatus::PendingDelete,
        BindingStatus::Deleting,
        BindingStatus::DeleteFailed,
    ] {
        let tmp = tempfile::tempdir().unwrap();
        let Fixture {
            path,
            enforcer,
            api,
            binding,
            client,
            stop,
            server,
        } = diagnostic_fixture(tmp.path(), phase).await;
        let root = client.current_process(std::process::id()).unwrap();
        let events = json!([violation(&binding, &root)]);
        let request = json!({"pid":root.pid});
        let query = async |active: &Value| {
            send_query(
                &path, active, &enforcer, &api, &request, &events, "withdraw",
            )
            .await
        };
        assert_eq!(query(&binding).await.0.len(), 1, "{phase:?}");
        let mut detaching = binding.clone();
        detaching["state"] = json!("detaching");
        assert_eq!(query(&detaching).await, (vec![], 1, 0));
        assert_eq!(query(&Value::Null).await, (vec![], 1, 0));
        stop.request();
        server.await.unwrap();
    }
}

#[tokio::test]
async fn dproc_pid_001_rechecks_exits_before_truncating() {
    let tmp = tempfile::tempdir().unwrap();
    let Fixture {
        path,
        enforcer,
        api,
        binding,
        client,
        stop,
        server,
    } = diagnostic_fixture(tmp.path(), BindingStatus::ApplyFailed).await;
    let root = client.current_process(std::process::id()).unwrap();
    for (count, exiting) in [(2_u64, 0), (4, 3), (4, 1), (5, 1)] {
        let mut child = Command::new("cat").stdin(Stdio::piped()).spawn().unwrap();
        let worker = client.current_process(child.id()).unwrap();
        let latest = violation(&binding, &root)["occurred_at_ns"]
            .as_u64()
            .unwrap();
        let mut events = Vec::new();
        for index in 0..count {
            let mut event = violation(&binding, if index == exiting { &worker } else { &root });
            event["event_id"] = json!(uuid::Uuid::new_v4());
            event["occurred_at_ns"] = json!(latest - index);
            event["reason"] = json!(index.to_string());
            events.push(event);
        }
        // Events sort newest first. Retire exactly one child after initial selection.
        tokio::time::sleep(Duration::from_millis(5)).await;
        let input = json!({"method":"violations.query", "params":request_frame(&root)});
        let mut stream = UnixStream::connect(&path).await.unwrap();
        stream
            .write_all(format!("{input}\n").as_bytes())
            .await
            .unwrap();
        let run = async {
            list_bindings(&enforcer, &binding, || {}).await;
            violations(&api, &json!(events), "effective").await;
            list_bindings(&enforcer, &binding, || {
                assert!(child.wait().unwrap().success());
            })
            .await;
            let mut line = String::new();
            stream.read_to_string(&mut line).await.unwrap();
            serde_json::from_str::<Value>(&line).unwrap()["result"].take()
        };
        let reply = tokio::time::timeout(Duration::from_secs(2), run)
            .await
            .unwrap();
        let reasons: Vec<_> = reply["violations"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v["reason"].clone())
            .collect();
        let expected: Vec<_> = (0..count)
            .filter(|i| *i != exiting)
            .take(3)
            .map(|i| json!(i.to_string()))
            .collect();
        assert_eq!(reasons, expected);
        assert_eq!(
            reply.get("truncated"),
            (count == 5).then_some(&Value::Bool(true))
        );
    }
    stop.request();
    server.await.unwrap();
}

async fn exercise_matches() {
    let tmp = tempfile::tempdir().unwrap();
    let Fixture {
        path,
        enforcer,
        api,
        binding,
        client,
        stop,
        server,
    } = diagnostic_fixture(tmp.path(), BindingStatus::ApplyFailed).await;
    // Two live workers inherit the same root Binding. Keep their pipes open
    // until we explicitly retire them, so the resolver can inspect /proc.
    let mut child = Command::new("cat").stdin(Stdio::piped()).spawn().unwrap();
    let (mut sibling, thread_start) = threaded_child(tmp.path()).await;
    let root = client.current_process(std::process::id()).unwrap();
    let agent = client.current_process(child.id()).unwrap();
    let other = client.current_process(sibling.id()).unwrap();
    assert!(thread_start > other.start_time);
    assert_eq!(
        &client.process_lineage(&agent).unwrap()[..2],
        &[agent.clone(), root.clone()]
    );
    let event = violation(&binding, &agent);
    // Keep both ends of the occurrence interval clear of sampling skew.
    tokio::time::sleep(Duration::from_millis(5)).await;
    let input = request_frame(&agent);
    let minimal = json!({"pid":agent.pid});
    verify(&path, &binding, &enforcer, &api, &event, &agent).await;
    let probe = async |active: &Value, query: &Value, source: &Value| {
        send_query(
            &path,
            active,
            &enforcer,
            &api,
            query,
            &json!([source]),
            "effective",
        )
        .await
    };
    assert_eq!(
        probe(&binding, &request_frame(&root), &event).await.0.len(),
        1
    );
    let mut threaded = violation(&binding, &other);
    threaded["process_start_time"] = json!(thread_start);
    for subject in [&other, &root] {
        assert_eq!(
            probe(&binding, &request_frame(subject), &threaded)
                .await
                .0
                .len(),
            1
        );
    }
    assert!(probe(&binding, &minimal, &threaded).await.0.is_empty());
    threaded["process_start_time"] = json!(other.start_time - 1);
    assert!(
        probe(&binding, &request_frame(&root), &threaded)
            .await
            .0
            .is_empty()
    );
    // A replacement has taken over. Events still retained for the old
    // deployment must stay hidden even when the requested PID is unchanged.
    let mut replacement = binding.clone();
    replacement["request"]["binding_id"] = json!(OTHER_ID);
    replacement["request"]["policy_revision"] = json!("2");
    assert_eq!(probe(&replacement, &minimal, &event).await, (vec![], 1, 0));
    assert!(
        probe(&binding, &minimal, &violation(&binding, &other))
            .await
            .0
            .is_empty()
    );
    assert!(child.wait().unwrap().success());
    assert!(sibling.wait().unwrap().success());
    // Even a lookup on the surviving root cannot prove membership of
    // an event process which has already exited.
    assert!(
        probe(&binding, &request_frame(&root), &event)
            .await
            .0
            .is_empty()
    );
    for query in [input, minimal] {
        assert_eq!(probe(&binding, &query, &event).await, (vec![], 0, 0));
    }
    stop.request();
    server.await.unwrap();
    assert!(!path.exists());
}

async fn verify(
    path: &Path,
    binding: &Value,
    enforcer: &UnixListener,
    api: &TcpListener,
    event: &Value,
    agent: &ProcessIdentity,
) {
    let run = async |input: Value, events: Value, case: &str| {
        send_query(path, binding, enforcer, api, &input, &events, case).await
    };
    let input = request_frame(agent);
    let (hits, reads, polls) = run(input.clone(), json!([event]), "late").await;
    assert_eq!((hits.len(), reads, polls), (1, 2, 2));
    assert_eq!(hits[0]["binding_id"], binding["request"]["binding_id"]);
    assert_eq!(hits[0]["policy_revision"], 1);
    assert_eq!(hits[0]["resource"]["name"], "report.csv");
    assert_eq!(hits[0]["reason"], event["reason"]);
    for case in ["challenge", "redirect"] {
        // A matching response body cannot justify retrying or returning a hit.
        assert_eq!(
            run(input.clone(), json!([event]), case).await,
            (vec![], 1, 1)
        );
    }
    for reason in [
        None,
        Some(Value::Null),
        Some(json!("")),
        Some(json!("private detail\n拒绝读取 /data/secret.csv")),
    ] {
        let mut source = event.clone();
        if let Some(value) = reason {
            source["reason"] = value;
        } else {
            source.as_object_mut().unwrap().remove("reason");
        }
        let mut expected = hits.clone();
        expected[0]["reason"] = source["reason"].clone();
        assert_eq!(
            run(input.clone(), json!([source]), "reason").await.0,
            expected
        );
    }
    let minimal = json!({"pid":agent.pid});
    let mut invalid = binding.clone();
    invalid["request"]["policy_revision"] = json!("bad");
    assert_eq!(
        send_query(
            path,
            &invalid,
            enforcer,
            api,
            &minimal,
            &json!([event]),
            "invalid revision"
        )
        .await,
        (vec![], 1, 0)
    );
    assert_eq!(run(minimal.clone(), json!([event]), "recent").await.0, hits);
    let mut alias = event.clone();
    alias["target"] = json!("alias.csv");
    let mut expected = hits.clone();
    expected[0]["resource"] = Value::Null;
    assert_eq!(
        run(minimal.clone(), json!([alias]), "alias").await.0,
        expected
    );
    alias["rule_id"] = json!("file-protection-target-2");
    assert!(
        run(minimal.clone(), json!([alias]), "wrong rule")
            .await
            .0
            .is_empty()
    );
    let mut recent = input.clone();
    recent["start_ns"] = recent["end_ns"].clone();
    assert!(run(recent, json!([event]), "too old").await.0.is_empty());
    verify_candidates(path, binding, enforcer, api, &minimal, event).await;
    for (k, v) in mismatches(agent) {
        let mut other_event = event.clone();
        other_event[k] = v;
        assert!(
            run(input.clone(), json!([other_event]), "mismatch")
                .await
                .0
                .is_empty(),
            "{k}"
        );
    }
    assert!(
        run(input.clone(), json!([event, event]), "ambiguous")
            .await
            .0
            .is_empty()
    );
    assert!(
        run(input.clone(), json!([event]), "replaced")
            .await
            .0
            .is_empty()
    );
}

async fn verify_candidates(
    path: &Path,
    binding: &Value,
    enforcer: &UnixListener,
    api: &TcpListener,
    minimal: &Value,
    event: &Value,
) {
    // The live policy protects two files. Neither can disclose a public resource.
    let mut active = binding.clone();
    let targets = active["request"]["file_protection_policy"]["targets"]
        .as_array_mut()
        .unwrap();
    let mut second = targets[0].clone();
    second["path"] = json!("/data/secret.csv");
    second["protections"] = json!({"ordinary_write":true,"delete":true});
    targets.push(second);
    let mut write = event.clone();
    write["event_id"] = json!(WRITE_ID);
    write["occurred_at_ns"] = json!(event["occurred_at_ns"].as_u64().unwrap() + 1);
    write["operation"] = json!("ordinary_write");
    write["target"] = json!("secret.csv");
    write["rule_id"] = json!("file-protection-target-2");
    write["reason"] = json!("structured file protection target 2 (exact_file /data/secret.csv)");
    let mut delete = write.clone();
    delete["event_id"] = json!(OTHER_ID);
    delete["operation"] = json!("unlink");
    delete["occurred_at_ns"] = json!(event["occurred_at_ns"].as_u64().unwrap() + 2);
    let mut wrong = write.clone();
    wrong["rule_id"] = json!("file-protection-target-1");
    let page = json!([event, wrong, write, delete]);
    let query = async |input: Value, case| {
        send_query(path, &active, enforcer, api, &input, &page, case)
            .await
            .0
    };
    let all = query(minimal.clone(), "multiple").await;
    assert_eq!(
        all.iter()
            .map(|hit| hit["operation"].as_str().unwrap())
            .collect::<Vec<_>>(),
        ["delete", "write", "read"]
    );
    assert!(all.iter().all(|hit| hit["resource"].is_null()));
    assert_eq!(all[0]["reason"], delete["reason"]);
    assert_eq!(all[1]["reason"], write["reason"]);
    assert_eq!(all[2]["reason"], event["reason"]);
    let mut alias_write = write.clone();
    alias_write["target"] = json!("alias.csv");
    let mut alias_delete = delete.clone();
    alias_delete["target"] = json!("alias.csv");
    let aliases = json!([alias_write, alias_delete]);
    assert_eq!(
        send_query(path, &active, enforcer, api, minimal, &aliases, "alias")
            .await
            .0,
        [all[1].clone()]
    );
    let mut full = page.clone();
    let mut older = event.clone();
    older["event_id"] = json!(OLDER_ID);
    older["occurred_at_ns"] = json!(event["occurred_at_ns"].as_u64().unwrap() - 1);
    full.as_array_mut().unwrap().push(older);
    assert_eq!(
        send_query(path, &active, enforcer, api, minimal, &full, "limited")
            .await
            .0,
        all
    );
    assert_eq!(query(minimal.clone(), "repeat").await, all);
    assert!(query(minimal.clone(), "replaced").await.is_empty());
    // A rule index cannot identify a target if the raw order differs from Sight's.
    let mut unordered = active.clone();
    unordered["request"]["file_protection_policy"]["targets"]
        .as_array_mut()
        .unwrap()
        .reverse();
    alias_write["rule_id"] = json!("file-protection-target-1");
    assert!(
        send_query(
            path,
            &unordered,
            enforcer,
            api,
            minimal,
            &json!([alias_write]),
            "unordered"
        )
        .await
        .0
        .is_empty()
    );
}

#[test]
fn dproc_pid_001_accepts_only_a_verified_host_clock() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let clock = || monotonic_ns_from(root);
    assert!(clock().is_none());
    for parent in ["self/ns", "thread-self/ns"] {
        fs::create_dir_all(root.join(parent)).unwrap();
    }
    // No time namespace support. A partial view must not get the same fallback.
    assert!(clock().is_some());
    let offsets = root.join("self/timens_offsets");
    fs::write(&offsets, "monotonic 0 0\n").unwrap();
    assert!(clock().is_none());
    let time = root.join("self/ns/time");
    fs::write(&time, "").unwrap();
    assert!(clock().is_none());
    for name in [
        "thread-self/ns/time",
        "self/ns/time_for_children",
        "thread-self/ns/time_for_children",
    ] {
        fs::hard_link(&time, root.join(name)).unwrap();
    }
    assert!(clock().is_some());
    fs::write(&offsets, "monotonic 0 1\n").unwrap();
    assert!(clock().is_none());
    fs::remove_file(&offsets).unwrap();
    assert!(clock().is_none());
    fs::create_dir(&offsets).unwrap();
    assert!(clock().is_none());
    fs::remove_dir(&offsets).unwrap();
    fs::write(&offsets, "monotonic 0 0\n").unwrap();
    fs::remove_file(&time).unwrap();
    fs::write(&time, "").unwrap();
    assert!(clock().is_none());
}

#[test]
fn dproc_pid_001_accepts_only_pid_and_an_optional_complete_interval() {
    let now = 20_000_000_000;
    let parse = |request: &Value| ViolationQuery::parse(request.clone(), now);
    let input = json!({"pid":30});
    let defaults = parse(&input).unwrap();
    assert_eq!(defaults.window, 15_000_000_000..=now);
    assert_eq!(ViolationQuery::LIMIT, 3);
    assert_eq!(defaults.pid, 30);
    assert!(parse(&json!(["violations.query", 30])).is_none());
    assert!(parse(&json!(["violations.query", 30, 100, now])).is_none());
    assert!(parse(&json!({})).is_none());
    assert!(parse(&json!({"target":{"kind":"linux_process","pid":30}})).is_none());
    for (key, bad) in [
        ("method", json!("policy.list")),
        ("pid", json!(0)),
        ("pid", json!(2_147_483_648_u32)),
        ("pid", Value::Null),
        ("target", json!({"kind":"configured"})),
        ("target", Value::Null),
        ("start_ticks", json!(300)),
        ("pid_namespace", json!("pid:[42]")),
        ("boot_id", json!(OTHER_ID)),
        ("start_ns", json!(1)),
        ("end_ns", json!(now)),
        ("start_ns", Value::Null),
        ("last_ms", json!(1000)),
        ("limit", json!(3)),
        ("file_path", json!(PUBLIC_OBJECT)),
    ] {
        let mut invalid = input.clone();
        invalid[key] = bad;
        assert!(parse(&invalid).is_none(), "{invalid}");
    }
}

#[test]
fn dproc_pid_001_does_not_clip_the_start_of_long_calls() {
    let input = json!({"pid":30,"start_ns":1,"end_ns":30_000_000_000_u64});
    let parse = |now| ViolationQuery::parse(input.clone(), now);
    assert_eq!(parse(31_000_000_000).unwrap().window, 1..=30_000_000_000);
    assert!(parse(41_000_000_000).is_none());
    assert!(parse(29_000_000_000).is_none());
    for (start, end) in [(0, 5), (10, 9)] {
        let invalid = json!({"pid":30,"start_ns":start,"end_ns":end});
        assert!(ViolationQuery::parse(invalid, 12).is_none());
    }
}

fn run_daemon(
    path: &Path,
    authorized: bool,
    lookup: impl Fn(ViolationQuery, Instant) -> Option<Vec<FileDenial>> + Send + Sync + 'static,
) -> (ShutdownToken, JoinHandle<()>) {
    let uid = rustix::process::geteuid().as_raw();
    let policy = RootManagedPrincipalPolicy::with_admin_uids([uid])
        .with_diagnostic_uids(authorized.then_some(uid).into_iter().collect());
    let dispatcher = DaemonDispatcher::new(
        asc_pap::PapService::new(Arc::new(SqlitePolicyRepository::temporary().unwrap())),
        Arc::new(policy),
        asc_daemon::scan_application(
            asc_action_runtime::testing::discarding_finalizer(),
            Arc::new(asc_capability_pii_scan::PiiRuleSet::builtin().unwrap()),
        ),
    )
    .with_queries(QueryHandler::default().with_violation_queries(bounded_lookup(lookup)));
    let service = UnixService::new(
        BoundUnixSocket::bind(path, 0o666).unwrap(),
        asc_daemon::default_service_config(),
        Arc::new(dispatcher),
        Arc::new(JsonRejectionEncoder),
    )
    .unwrap();
    let stop = ShutdownToken::new();
    let token = stop.clone();
    let server = tokio::spawn(async move {
        service.serve(token).await.unwrap();
    });
    (stop, server)
}

async fn rpc(path: &Path, frame: &str) -> Value {
    let mut stream = UnixStream::connect(path).await.unwrap();
    stream
        .write_all(format!("{frame}\n").as_bytes())
        .await
        .unwrap();
    let mut result = String::new();
    stream.read_to_string(&mut result).await.unwrap();
    serde_json::from_str(&result).unwrap()
}

#[tokio::test]
async fn dproc_pid_001_only_explicit_grants_reach_the_v2_lookup() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("daemon.sock");
    let query =
        json!({"method":"violations.query","params":{"pid":std::process::id()}}).to_string();
    let (stop, server) = run_daemon(&path, false, |_, _| panic!("unexpected query"));
    assert_eq!(
        rpc(&path, &query).await["error"]["code"],
        "permission_denied"
    );
    stop.request();
    server.await.unwrap();
    let (stop, server) = run_daemon(&path, true, |_, _| Some(vec![]));
    for frame in [
        "{",
        r#"["violations.query",{"pid":30}]"#,
        r#"{"method":"violations.query","pid":30}"#,
        r#"{"method":"violations.query","params":{"pid":30,"pid":31}}"#,
        &format!("{query}{}", " ".repeat(513 - query.len())),
    ] {
        assert_eq!(
            rpc(&path, frame).await["error"]["code"],
            "invalid_request",
            "{frame}"
        );
    }
    for params in [
        json!({"target":{"kind":"configured"}}),
        json!({"pid":30,"uid":0}),
    ] {
        let frame = json!({"method":"violations.query","params":params}).to_string();
        assert_eq!(
            rpc(&path, &frame).await["error"]["code"],
            "invalid_argument"
        );
    }
    let legacy = json!({"method":"violations.query","caller":"agentsight","params":{"pid":30}});
    assert_eq!(
        rpc(&path, &legacy.to_string()).await["error"]["code"],
        "unknown_method"
    );
    assert_eq!(rpc(&path, &query).await["result"], json!({"violations":[]}));
    stop.request();
    server.await.unwrap();
    assert!(!path.exists());
}

#[tokio::test]
async fn dproc_pid_001_times_out_stalled_lookup_and_resumes() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("daemon.sock");
    let (release, blocked) = std::sync::mpsc::channel::<()>();
    let blocked = Mutex::new(Some(blocked));
    let (stop, server) = run_daemon(&path, true, move |_, _| {
        if let Some(first) = blocked.lock().unwrap().take() {
            let _ = first.recv_timeout(Duration::from_secs(3));
        }
        Some(vec![])
    });
    let query =
        json!({"method":"violations.query","params":{"pid":std::process::id()}}).to_string();
    let reply = tokio::time::timeout(Duration::from_secs(2), rpc(&path, &query))
        .await
        .unwrap();
    assert_eq!(reply["error"]["code"], "deadline_exceeded", "{reply}");
    // The timed-out job still holds the only lookup slot. Health remains usable.
    assert_eq!(
        rpc(&path, &query).await["error"]["code"],
        "resource_exhausted"
    );
    assert!(
        rpc(&path, r#"{"method":"daemon.health"}"#)
            .await
            .get("result")
            .is_some()
    );
    release.send(()).unwrap();
    tokio::time::timeout(Duration::from_secs(1), async {
        loop {
            let reply = rpc(&path, &query).await;
            if reply["error"]["code"] != "resource_exhausted" {
                assert_eq!(reply["result"], json!({"violations":[]}));
                break;
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .unwrap();
    stop.request();
    server.await.unwrap();
}
