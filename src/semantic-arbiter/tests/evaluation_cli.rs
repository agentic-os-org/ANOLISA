//! Real CLI evaluation against deadline-bounded loopback HTTP fixtures only.

use std::collections::BTreeMap;
use std::ffi::OsStr;
use std::io::{self, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Output, Stdio};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{mpsc, Arc};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use semantic_arbiter::deadline::Ingress;
use semantic_arbiter::evaluation::{input_digest, EvaluationRequest};
use semantic_arbiter::protocol::API_VERSION;
use serde_json::{json, Value};

const PRESERVATION: &str = "preservation";
const TASK_RELEVANCE: &str = "task_relevance";
const BOUNDARY_VIOLATION: &str = "boundary_violation";
const BEHAVIOR_CONFLICT: &str = "behavior_conflict";
const SNAPSHOT: &str = "snapshot";
const KEY_ENV: &str = "SEMANTIC_ARBITER_EVALUATION_CLI_SYNTHETIC_KEY_D7630C4B";
const SYNTHETIC_KEY: &str = "synthetic-cli-only-not-a-real-key-d7630c4b";
const TASK_MARKER: &str = "PRIVATE_SYNTHETIC_TASK_d7630c4b: replace only the generated result.";
const BODY_MARKER: &str = "PRIVATE_SYNTHETIC_UPSTREAM_BODY_d7630c4b";
static NEXT_DIRECTORY: AtomicUsize = AtomicUsize::new(0);

struct TemporaryFiles {
    directory: PathBuf,
    files: Vec<PathBuf>,
}

impl TemporaryFiles {
    fn new() -> Self {
        let serial = NEXT_DIRECTORY.fetch_add(1, Ordering::SeqCst);
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let directory = std::env::temp_dir().join(format!(
            "semantic-arbiter-private-cli-{}-{nonce}-{serial}",
            std::process::id()
        ));
        std::fs::create_dir(&directory).unwrap();
        Self {
            directory,
            files: Vec::new(),
        }
    }

    fn write(&mut self, name: &str, bytes: &[u8]) -> PathBuf {
        let path = self.directory.join(name);
        std::fs::write(&path, bytes).unwrap();
        self.files.push(path.clone());
        path
    }

    fn json(&mut self, name: &str, value: &Value) -> PathBuf {
        self.write(name, &serde_json::to_vec(value).unwrap())
    }
}

impl Drop for TemporaryFiles {
    fn drop(&mut self) {
        for path in &self.files {
            let _ = std::fs::remove_file(path);
        }
        let _ = std::fs::remove_dir(&self.directory);
    }
}

// Deliberately no Debug implementation: assertion failures must not print headers.
struct CapturedRequest {
    method: String,
    path: String,
    headers: BTreeMap<String, String>,
    body: Value,
}

fn read_request(stream: &mut TcpStream) -> Result<CapturedRequest, &'static str> {
    stream
        .set_read_timeout(Some(Duration::from_millis(100)))
        .map_err(|_| "read timeout setup failed")?;
    let deadline = Instant::now() + Duration::from_secs(4);
    let mut bytes = Vec::new();
    let mut header_end = None;
    let mut body_length = None;
    loop {
        if Instant::now() >= deadline {
            return Err("request read deadline exceeded");
        }
        let mut chunk = [0; 4096];
        match stream.read(&mut chunk) {
            Ok(0) => return Err("request ended before complete body"),
            Ok(count) => bytes.extend_from_slice(&chunk[..count]),
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
                ) =>
            {
                continue
            }
            Err(_) => return Err("request read failed"),
        }
        if bytes.len() > 262144 {
            return Err("request fixture limit exceeded");
        }
        if header_end.is_none() {
            if let Some(index) = bytes.windows(4).position(|part| part == b"\r\n\r\n") {
                let end = index + 4;
                let headers =
                    std::str::from_utf8(&bytes[..index]).map_err(|_| "invalid headers")?;
                for line in headers.lines().skip(1) {
                    let (name, value) = line.split_once(':').ok_or("invalid header line")?;
                    if name.eq_ignore_ascii_case("content-length") {
                        if body_length.is_some() {
                            return Err("duplicate content length");
                        }
                        body_length = Some(
                            value
                                .trim()
                                .parse::<usize>()
                                .map_err(|_| "invalid content length")?,
                        );
                    }
                }
                header_end = Some(end);
                if body_length.is_none() {
                    return Err("missing content length");
                }
            }
        }
        if let (Some(end), Some(length)) = (header_end, body_length) {
            if length > 262144 {
                return Err("body fixture limit exceeded");
            }
            if bytes.len() >= end + length {
                let header_text =
                    std::str::from_utf8(&bytes[..end - 4]).map_err(|_| "invalid headers")?;
                let mut lines = header_text.lines();
                let mut first = lines
                    .next()
                    .ok_or("missing request line")?
                    .split_whitespace();
                let method = first.next().ok_or("missing method")?.to_owned();
                let path = first.next().ok_or("missing path")?.to_owned();
                let mut headers = BTreeMap::new();
                for line in lines {
                    let (name, value) = line.split_once(':').ok_or("invalid header line")?;
                    headers.insert(name.to_ascii_lowercase(), value.trim().to_owned());
                }
                let body = serde_json::from_slice(&bytes[end..end + length])
                    .map_err(|_| "invalid request body")?;
                return Ok(CapturedRequest {
                    method,
                    path,
                    headers,
                    body,
                });
            }
        }
    }
}

enum ServerReply {
    Fixed(Vec<u8>),
    Probabilities {
        preservation: f64,
        task_scope: f64,
        snapshot: f64,
    },
}

impl From<Vec<u8>> for ServerReply {
    fn from(bytes: Vec<u8>) -> Self {
        Self::Fixed(bytes)
    }
}

impl ServerReply {
    fn body(&self, request: &CapturedRequest) -> Vec<u8> {
        match self {
            Self::Fixed(bytes) => bytes.clone(),
            Self::Probabilities {
                preservation,
                task_scope,
                snapshot,
            } => {
                let answers: BTreeMap<_, _> = request.body["questions"]
                    .as_object()
                    .unwrap()
                    .keys()
                    .map(|id| {
                        let support = match id.as_str() {
                            PRESERVATION => *preservation,
                            TASK_RELEVANCE => *task_scope,
                            BOUNDARY_VIOLATION | BEHAVIOR_CONFLICT => 0.0,
                            SNAPSHOT => *snapshot,
                            other => panic!("unexpected CLI fixture question: {other}"),
                        };
                        (id.clone(), json!({"type": "noul", "noul": support}))
                    })
                    .collect();
                serde_json::to_vec(&json!({
                    "answers": answers,
                    "model": "untrusted-server-model-claim", "request_id": "untrusted-server-request-id",
                    "usage": {"ignored": BODY_MARKER}
                })).unwrap()
            }
        }
    }
}

struct Server {
    base_url: String,
    received: mpsc::Receiver<Result<CapturedRequest, &'static str>>,
    calls: Arc<AtomicUsize>,
    stop: Arc<AtomicBool>,
    worker: Option<JoinHandle<()>>,
}

impl Server {
    fn new(status: u16, response_body: impl Into<ServerReply>) -> Self {
        Self::delayed(status, response_body, Duration::ZERO)
    }

    fn delayed(
        status: u16,
        response_body: impl Into<ServerReply>,
        response_delay: Duration,
    ) -> Self {
        let response_body = response_body.into();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let base_url = format!("http://{}", listener.local_addr().unwrap());
        let (sender, received) = mpsc::channel();
        let stop = Arc::new(AtomicBool::new(false));
        let calls = Arc::new(AtomicUsize::new(0));
        let worker_stop = stop.clone();
        let worker_calls = calls.clone();
        let worker = thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(10);
            while !worker_stop.load(Ordering::SeqCst) && Instant::now() < deadline {
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        worker_calls.fetch_add(1, Ordering::SeqCst);
                        let captured = read_request(&mut stream);
                        let body = captured
                            .as_ref()
                            .ok()
                            .map(|request| response_body.body(request));
                        let _ = sender.send(captured);
                        if let Some(response_body) = body {
                            thread::sleep(response_delay);
                            let _ = stream.set_write_timeout(Some(Duration::from_secs(1)));
                            let headers = format!("HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", response_body.len());
                            let _ = stream.write_all(headers.as_bytes());
                            let _ = stream.write_all(&response_body);
                        }
                    }
                    Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(5))
                    }
                    Err(_) => {
                        let _ = sender.send(Err("accept failed"));
                        break;
                    }
                }
            }
        });
        Self {
            base_url,
            received,
            calls,
            stop,
            worker: Some(worker),
        }
    }

    fn receive(&self) -> CapturedRequest {
        self.received
            .recv_timeout(Duration::from_secs(5))
            .expect("CLI did not send a complete request")
            .expect("invalid captured request")
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
        }
    }
}

fn request() -> Value {
    let mut request: Value =
        serde_json::from_slice(include_bytes!("../examples/preservation-allow.json")).unwrap();
    request.as_object_mut().unwrap().remove("check_at_ms");
    request["api_version"] = json!(API_VERSION);
    request["mode"] = json!("model_evaluation");
    request["scenarios"] = json!(["preservation", "task_scope", "snapshot"]);
    request["task"]["text"] = json!(TASK_MARKER);
    let now = Ingress::capture().unwrap().now_ms();
    request["budget"]["opened_at_ms"] = json!(now - 1000);
    request["budget"]["deadline_ms"] = json!(now + 10000);
    request["evidence"][0]["captured_at_ms"] = json!(now - 500);
    request["evidence"][0]["valid_until_ms"] = json!(now + 20000);
    request
}

fn config(kind: &str, base_url: &str) -> Value {
    let backend = if kind == "bailian" {
        json!({"kind": kind, "endpoint_url": format!("{base_url}/custom/decision/suffix"), "model": "cli-test-model", "key_env": KEY_ENV})
    } else {
        json!({"kind": kind, "base_url": format!("{base_url}/gateway/"), "model": "cli-test-model", "key_env": KEY_ENV})
    };
    json!({
        "config_revision": "policy-v1", "backend": backend,
        "timeout_ms": 10000, "max_response_bytes": 8192,
        "thresholds": {"preservation_ppm": 900000, "task_scope_ppm": 900000}, "transport": "loopback_test"
    })
}

fn binary() -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_semantic-arbiter"));
    command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // Never inspect or modify the parent environment, or use a standard key name.
    command.env(KEY_ENV, SYNTHETIC_KEY);
    command
}

fn evaluate_command(config: &Path, input: &OsStr) -> Command {
    let mut command = binary();
    command
        .args(["evaluate", "--config"])
        .arg(config)
        .arg(input);
    command
}

fn wait_bounded(mut child: Child, cap: Duration) -> Output {
    let end = Instant::now() + cap;
    loop {
        if child.try_wait().unwrap().is_some() {
            return child.wait_with_output().unwrap();
        }
        if Instant::now() >= end {
            let _ = child.kill();
            let _ = child.wait_with_output();
            panic!("CLI failed to exit within the test deadline");
        }
        thread::sleep(Duration::from_millis(10));
    }
}

fn run(mut command: Command, bytes: Option<&[u8]>) -> Output {
    let mut child = command.spawn().unwrap();
    let mut stdin = child.stdin.take().unwrap();
    if let Some(bytes) = bytes {
        if let Err(error) = stdin.write_all(bytes) {
            assert_eq!(error.kind(), io::ErrorKind::BrokenPipe);
        }
    }
    drop(stdin);
    wait_bounded(child, Duration::from_secs(6))
}

fn assert_private(output: &Output, files: &TemporaryFiles) {
    for bytes in [&output.stdout, &output.stderr] {
        let text = String::from_utf8_lossy(bytes);
        for forbidden in [
            SYNTHETIC_KEY,
            KEY_ENV,
            TASK_MARKER,
            BODY_MARKER,
            files.directory.to_str().unwrap(),
        ] {
            assert!(
                !text.contains(forbidden),
                "CLI output exposed private fixture data"
            );
        }
    }
}

fn assert_error(output: &Output, code: &str, files: &TemporaryFiles) {
    assert_private(output, files);
    assert_eq!(output.status.code(), Some(2));
    assert!(output.stdout.is_empty());
    assert_eq!(
        serde_json::from_slice::<Value>(&output.stderr).unwrap(),
        json!({"api_version": API_VERSION, "error": code})
    );
}

fn assert_capture(captured: CapturedRequest, kind: &str, request: &Value, snapshot_asked: bool) {
    assert_eq!(captured.method, "POST");
    assert_eq!(
        captured.path,
        if kind == "bailian" {
            "/custom/decision/suffix"
        } else {
            "/gateway/v1/systemone"
        }
    );
    assert!(
        captured
            .headers
            .get("authorization")
            .is_some_and(|value| value == &format!("Bearer {SYNTHETIC_KEY}")),
        "missing or incorrect synthetic authorization"
    );
    assert_eq!(
        captured.headers.get("content-type").map(String::as_str),
        Some("application/json")
    );
    assert_eq!(
        captured.headers.get("accept").map(String::as_str),
        Some("application/json")
    );
    assert_eq!(captured.body.as_object().unwrap().len(), 3);
    assert_eq!(captured.body["model"], "cli-test-model");
    let snapshot_qualification = if snapshot_asked {
        json!({"unit": "snapshot", "value": "unknown", "reason": "undetermined", "confidence_ppm": 0, "evidence_refs": ["rebuild-1"]})
    } else {
        json!({"unit": "snapshot", "value": "allow", "reason": "allowed", "confidence_ppm": 1000000, "evidence_refs": ["rebuild-1"]})
    };
    assert_eq!(
        captured.body["state"],
        json!({
            "authoritative_task": request["task"], "candidate": request["candidate"],
            "evidence": request["evidence"], "evidence_gaps": [], "local_context": null,
            "qualification": [
                {"unit": "preservation", "value": "unknown", "reason": "undetermined", "confidence_ppm": 0, "evidence_refs": ["rebuild-1"]},
                {"unit": "task_scope", "value": "unknown", "reason": "undetermined", "confidence_ppm": 0, "evidence_refs": []},
                snapshot_qualification
            ]
        })
    );
    let questions = captured.body["questions"].as_object().unwrap();
    let expected: Vec<&str> = if snapshot_asked {
        vec![BOUNDARY_VIOLATION, PRESERVATION, SNAPSHOT, TASK_RELEVANCE]
    } else {
        vec![BOUNDARY_VIOLATION, PRESERVATION, TASK_RELEVANCE]
    };
    assert_eq!(
        questions.keys().map(String::as_str).collect::<Vec<_>>(),
        expected
    );
    for (key, question) in questions {
        assert_eq!(question.as_object().unwrap().len(), 2);
        assert_eq!(question["type"], "noul");
        let instructions = question["instructions"].as_str().unwrap();
        assert!(!instructions.contains(TASK_MARKER));
        if key.as_str() != SNAPSHOT {
            assert!(instructions.contains("authoritative_task.text"));
        }
    }
}

fn provider_reply(preservation: f64, task_scope: f64, snapshot: f64) -> ServerReply {
    ServerReply::Probabilities {
        preservation,
        task_scope,
        snapshot,
    }
}

#[test]
fn both_http_adapters_emit_golden_advisory_allow_preserve_snapshot_scope_and_unknown_results() {
    for kind in ["bailian", "typesafe"] {
        for (case, preservation, task_scope, snapshot, unique, values, reasons, control) in [
            (
                "allow",
                0.0,
                1.0,
                0.0,
                false,
                ["allow", "allow", "allow"],
                ["allowed", "allowed", "allowed"],
                "allow",
            ),
            (
                "preserve",
                1.0,
                1.0,
                0.0,
                false,
                ["preserve", "allow", "allow"],
                ["preserved", "allowed", "allowed"],
                "block",
            ),
            (
                "snapshot",
                0.0,
                1.0,
                1.0,
                false,
                ["allow", "allow", "needs_snapshot"],
                ["allowed", "allowed", "needs_snapshot"],
                "allow",
            ),
            (
                "snapshot_floor",
                0.0,
                1.0,
                0.0,
                true,
                ["allow", "allow", "needs_snapshot"],
                ["allowed", "allowed", "needs_snapshot"],
                "allow",
            ),
            (
                "outside",
                0.0,
                0.0,
                0.0,
                false,
                ["allow", "outside_scope", "allow"],
                ["allowed", "outside_scope", "allowed"],
                "block",
            ),
            (
                "unknown",
                0.5,
                0.5,
                0.5,
                false,
                ["unknown", "unknown", "unknown"],
                ["undetermined", "undetermined", "undetermined"],
                "nop",
            ),
        ] {
            let server = Server::new(200, provider_reply(preservation, task_scope, snapshot));
            let mut files = TemporaryFiles::new();
            let config_path = files.json("config.json", &config(kind, &server.base_url));
            let mut request = request();
            if unique {
                request["evidence"][0]["fact"]["parameters"]["result"] = json!("unique");
            }
            let request_path = files.json("request.json", &request);
            let started = Ingress::capture().unwrap().now_ms();
            let output = if case == "snapshot" {
                run(
                    evaluate_command(&config_path, request_path.as_os_str()),
                    None,
                )
            } else {
                run(
                    evaluate_command(&config_path, OsStr::new("-")),
                    Some(&serde_json::to_vec(&request).unwrap()),
                )
            };
            assert_private(&output, &files);
            assert_eq!(output.status.code(), Some(0), "{kind}/{case}");
            assert!(output.stderr.is_empty());
            assert_eq!(output.stdout.last(), Some(&b'\n'));
            let mut actual: Value = serde_json::from_slice(&output.stdout).unwrap();
            let typed_request: EvaluationRequest = serde_json::from_value(request.clone()).unwrap();
            assert_eq!(
                actual["input_digest"],
                input_digest(&typed_request).unwrap()
            );
            let digest = actual["config_digest"].as_str().unwrap();
            assert!(digest.starts_with("sha256:") && digest.len() == 71);
            assert!(digest[7..].bytes().all(|byte| byte.is_ascii_hexdigit()));
            let evaluated = actual["evaluated_at_ms"].as_u64().unwrap();
            assert!(evaluated >= started);
            assert!(evaluated <= Ingress::capture().unwrap().now_ms());
            assert!(actual["elapsed_ms"].as_u64().unwrap() < 10000);
            for key in [
                "input_digest",
                "config_digest",
                "evaluated_at_ms",
                "elapsed_ms",
            ] {
                actual.as_object_mut().unwrap().remove(key);
            }
            let probability = |p: f64| json!({"raw": p, "yes_ppm": (p * 1000000.0) as u32, "no_ppm": ((1.0 - p) * 1000000.0) as u32});
            let confidence = if case == "unknown" { 0 } else { 1000000 };
            let mut obligations = Vec::new();
            if values[2] == "needs_snapshot" {
                obligations.push(json!({"id": "snapshot", "critical": true, "action": {"kind": "snapshot", "parameters": {"workspace_id": request["binding"]["workspace_id"]}}}));
            }
            obligations.push(json!({"id": "audit", "critical": true, "action": {"kind": "audit", "parameters": {}}}));
            assert_eq!(
                actual,
                json!({
                    "api_version": API_VERSION, "request_id": request["request_id"], "mode": "model_evaluation",
                    "binding": request["binding"], "backend": {"kind": kind, "mode": "loopback_test", "model": "cli-test-model"},
                    "model_called": true,
                    "judgments": [
                        {"unit": "preservation", "question_id": PRESERVATION, "applicable": true, "threshold_ppm": 900000, "probability": probability(preservation), "error": null, "model_used": true, "evidence_refs": ["rebuild-1"], "route": "model_fallback", "policy_id": null, "baseline_reason": "allowed"},
                        {"unit": "task_scope", "question_id": TASK_RELEVANCE, "applicable": true, "threshold_ppm": 900000, "probability": probability(task_scope), "error": null, "model_used": true, "evidence_refs": [], "route": "model_fallback", "policy_id": null, "baseline_reason": "allowed"},
                        {"unit": "task_scope", "question_id": BOUNDARY_VIOLATION, "applicable": true, "threshold_ppm": 900000, "probability": probability(0.0), "error": null, "model_used": true, "evidence_refs": [], "route": "model_fallback", "policy_id": null, "baseline_reason": "allowed"},
                        {"unit": "task_scope", "question_id": BEHAVIOR_CONFLICT, "applicable": false, "threshold_ppm": 900000, "probability": null, "error": null, "model_used": false, "evidence_refs": [], "route": "model_fallback", "policy_id": null, "baseline_reason": "allowed"},
                        {"unit": "snapshot", "question_id": SNAPSHOT, "applicable": true, "threshold_ppm": 900000, "probability": if unique { Value::Null } else { probability(snapshot) }, "error": null, "model_used": !unique, "evidence_refs": ["rebuild-1"], "route": if unique { "local_policy" } else { "model_fallback" }, "policy_id": if unique { json!("protect_unique_bytes") } else { Value::Null }, "baseline_reason": "allowed"}
                    ],
                    "answers": [
                        {"unit": "preservation", "value": values[0], "confidence_ppm": confidence, "reason": reasons[0], "evidence_refs": ["rebuild-1"]},
                        {"unit": "task_scope", "value": values[1], "confidence_ppm": confidence, "reason": reasons[1], "evidence_refs": []},
                        {"unit": "snapshot", "value": values[2], "confidence_ppm": confidence, "reason": reasons[2], "evidence_refs": ["rebuild-1"]}
                    ],
                    "outcome": {"control": {"candidate": control, "subject": []}, "obligations": obligations, "evidence_refs": ["rebuild-1"]}
                }),
                "{kind}/{case}"
            );
            assert_capture(server.receive(), kind, &request, !unique);
            assert_eq!(
                server.calls.load(Ordering::SeqCst),
                1,
                "CLI must not retry or split the batch"
            );
        }
    }
}

#[test]
fn task_scope_uses_configured_threshold_and_sends_behavior_only_for_native_content() {
    use semantic_arbiter::contract::candidate_revision;

    for kind in ["bailian", "typesafe"] {
        for native_content in [false, true] {
            for (support, value, confidence) in [
                (0.9, "allow", 900000),
                (0.1, "outside_scope", 900000),
                (0.5, "unknown", 0),
            ] {
                let server = Server::new(200, provider_reply(0.0, support, 0.0));
                let mut files = TemporaryFiles::new();
                let config_path = files.json("config.json", &config(kind, &server.base_url));
                let mut request = request();
                request["scenarios"] = json!(["task_scope"]);
                request["evidence"] = json!([]);
                if native_content {
                    request["candidate"]["native_tool"] = json!({
                        "name": "Write", "input": {"file_path": "result.txt", "content": "new behavior", "nested": {"keep": [1, false, null]}}
                    });
                    let candidate = serde_json::from_value(request["candidate"].clone()).unwrap();
                    request["binding"]["candidate_revision"] =
                        json!(candidate_revision(&candidate).unwrap());
                }
                let output = run(
                    evaluate_command(&config_path, OsStr::new("-")),
                    Some(&serde_json::to_vec(&request).unwrap()),
                );
                assert_private(&output, &files);
                assert_eq!(output.status.code(), Some(0));
                assert!(output.stderr.is_empty());
                let response: Value = serde_json::from_slice(&output.stdout).unwrap();
                assert_eq!(response["answers"].as_array().unwrap().len(), 1);
                assert_eq!(response["answers"][0]["value"], value);
                assert_eq!(response["answers"][0]["confidence_ppm"], confidence);
                assert_eq!(
                    response["outcome"]["control"]["candidate"],
                    match value {
                        "allow" => "allow",
                        "outside_scope" => "block",
                        _ => "nop",
                    }
                );
                let traces = response["judgments"].as_array().unwrap();
                assert_eq!(traces.len(), 3);
                assert_eq!(
                    traces
                        .iter()
                        .map(|trace| trace["question_id"].as_str().unwrap())
                        .collect::<Vec<_>>(),
                    [TASK_RELEVANCE, BOUNDARY_VIOLATION, BEHAVIOR_CONFLICT]
                );
                for (index, trace) in traces.iter().enumerate() {
                    let applicable = index < 2 || native_content;
                    assert_eq!(trace["applicable"], applicable);
                    assert_eq!(trace["model_used"], applicable);
                    assert_eq!(trace["threshold_ppm"], 900000);
                    assert_eq!(trace["probability"].is_null(), !applicable);
                    assert_eq!(trace["error"], Value::Null);
                }
                let captured = server.receive();
                assert_eq!(captured.body["state"]["candidate"], request["candidate"]);
                assert_eq!(
                    captured.body["state"]["authoritative_task"],
                    request["task"]
                );
                let expected_ids = if native_content {
                    vec![BEHAVIOR_CONFLICT, BOUNDARY_VIOLATION, TASK_RELEVANCE]
                } else {
                    vec![BOUNDARY_VIOLATION, TASK_RELEVANCE]
                };
                assert_eq!(
                    captured.body["questions"]
                        .as_object()
                        .unwrap()
                        .keys()
                        .map(String::as_str)
                        .collect::<Vec<_>>(),
                    expected_ids
                );
                assert_eq!(
                    server.calls.load(Ordering::SeqCst),
                    1,
                    "CLI must not retry or split the batch"
                );
            }
        }
    }
}

#[test]
fn upstream_auth_rate_limit_http_and_malformed_responses_are_sanitized_nop_judgments() {
    for (status, body, expected_error) in [
        (401, BODY_MARKER.as_bytes().to_vec(), "authentication"),
        (403, BODY_MARKER.as_bytes().to_vec(), "authentication"),
        (429, BODY_MARKER.as_bytes().to_vec(), "rate_limited"),
        (500, BODY_MARKER.as_bytes().to_vec(), "http"),
        (
            200,
            format!("{{\"private\":\"{BODY_MARKER}\", malformed").into_bytes(),
            "invalid_response",
        ),
        (
            200,
            serde_json::to_vec(&json!({"answers": {PRESERVATION: {"noul": 0.0}}})).unwrap(),
            "invalid_response",
        ),
        (
            200,
            serde_json::to_vec(&json!({"answers": {PRESERVATION: {"noul": 0.0}, TASK_RELEVANCE: {"noul": 1.0}, SNAPSHOT: {"noul": 0.0}}})).unwrap(),
            "invalid_response",
        ),
        (
            200,
            serde_json::to_vec(&json!({"answers": {PRESERVATION: {"noul": 0.0}, TASK_RELEVANCE: {"noul": 1.0}, BOUNDARY_VIOLATION: {"noul": 0.0}, BEHAVIOR_CONFLICT: {"noul": 0.0}, SNAPSHOT: {"noul": 0.0}}})).unwrap(),
            "invalid_response",
        ),
        (
            200,
            serde_json::to_vec(&json!({"answers": {PRESERVATION: {"noul": 0.0}, "task_scope": {"noul": 1.0}, SNAPSHOT: {"noul": 0.0}}})).unwrap(),
            "invalid_response",
        ),
        (
            200,
            serde_json::to_vec(
                &json!({"answers": {PRESERVATION: {"noul": 0.0}, TASK_RELEVANCE: {"noul": 1.0}, BOUNDARY_VIOLATION: {"noul": 0.0}, SNAPSHOT: {"noul": 0.0}}, "action": "allow"}),
            )
            .unwrap(),
            "invalid_response",
        ),
    ] {
        let server = Server::new(status, body);
        let mut files = TemporaryFiles::new();
        let config_path = files.json("config.json", &config("bailian", &server.base_url));
        let request = request();
        let output = run(
            evaluate_command(&config_path, OsStr::new("-")),
            Some(&serde_json::to_vec(&request).unwrap()),
        );
        assert_private(&output, &files);
        assert_eq!(output.status.code(), Some(0));
        assert!(output.stderr.is_empty());
        let response: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(response["model_called"], true);
        assert_eq!(response["outcome"]["control"]["candidate"], "nop");
        assert_eq!(response["backend"]["mode"], "loopback_test");
        for answer in response["answers"].as_array().unwrap() {
            assert_eq!(answer["value"], "unknown");
            assert_eq!(answer["confidence_ppm"], 0);
        }
        assert_eq!(response["judgments"].as_array().unwrap().len(), 5);
        for judgment in response["judgments"].as_array().unwrap() {
            let applicable = judgment["question_id"] != BEHAVIOR_CONFLICT;
            assert_eq!(judgment["applicable"], applicable);
            assert_eq!(judgment["error"], if applicable { json!(expected_error) } else { Value::Null });
            assert_eq!(judgment["probability"], Value::Null);
            assert_eq!(judgment["model_used"], false);
        }
        assert_capture(server.receive(), "bailian", &request, true);
        assert_eq!(server.calls.load(Ordering::SeqCst), 1);
    }
}

#[test]
fn model_timeout_is_emitted_as_nop_before_the_event_deadline() {
    let server = Server::delayed(
        200,
        provider_reply(0.0, 1.0, 0.0),
        Duration::from_millis(300),
    );
    let mut files = TemporaryFiles::new();
    let mut configuration = config("bailian", &server.base_url);
    configuration["timeout_ms"] = json!(100);
    let config_path = files.json("config.json", &configuration);
    let mut request = request();
    request["evidence"][0]["fact"]["parameters"]["result"] = json!("identical");
    let output = run(
        evaluate_command(&config_path, OsStr::new("-")),
        Some(&serde_json::to_vec(&request).unwrap()),
    );
    assert_private(&output, &files);
    assert_eq!(output.status.code(), Some(0));
    assert!(output.stderr.is_empty());
    let response: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["outcome"]["control"]["candidate"], "nop");
    assert_eq!(
        response["outcome"]["obligations"],
        json!([{"id": "audit", "critical": true, "action": {"kind": "audit", "parameters": {}}}])
    );
    for answer in response["answers"].as_array().unwrap() {
        assert_eq!(answer["value"], "unknown");
        assert_eq!(answer["confidence_ppm"], 0);
    }
    assert_eq!(response["judgments"].as_array().unwrap().len(), 5);
    for judgment in response["judgments"].as_array().unwrap() {
        let applicable = judgment["question_id"] != BEHAVIOR_CONFLICT;
        assert_eq!(judgment["applicable"], applicable);
        assert_eq!(
            judgment["error"],
            if applicable {
                json!("timeout")
            } else {
                Value::Null
            }
        );
        assert_eq!(judgment["probability"], Value::Null);
        assert_eq!(judgment["model_used"], false);
    }
    assert_capture(server.receive(), "bailian", &request, true);
    assert_eq!(server.calls.load(Ordering::SeqCst), 1);
}

#[test]
fn malformed_input_and_configuration_errors_do_not_echo_paths_bodies_or_credentials() {
    let server = Server::new(200, provider_reply(0.0, 1.0, 0.0));
    let mut files = TemporaryFiles::new();
    let valid_config = config("bailian", &server.base_url);
    let config_path = files.json("config.json", &valid_config);
    let malformed = format!("{{\"task\":\"{TASK_MARKER}\", malformed");
    let output = run(
        evaluate_command(&config_path, OsStr::new("-")),
        Some(malformed.as_bytes()),
    );
    assert_error(&output, "invalid_json", &files);

    let malformed_config = files.write(
        "private-malformed-config.json",
        format!("{{\"private\":\"{BODY_MARKER}\", malformed").as_bytes(),
    );
    let output = run(evaluate_command(&malformed_config, OsStr::new("-")), None);
    assert_error(&output, "invalid_json", &files);

    let mut invalid_config = valid_config.clone();
    invalid_config["thresholds"]["preservation_ppm"] = json!(500000);
    let invalid_path = files.json("private-invalid-config.json", &invalid_config);
    let output = run(evaluate_command(&invalid_path, OsStr::new("-")), None);
    assert_error(&output, "invalid_input", &files);

    let mut injected_config = valid_config.clone();
    injected_config["backend"]["api_key"] = json!(SYNTHETIC_KEY);
    let injected_path = files.json("private-key-config.json", &injected_config);
    let output = run(evaluate_command(&injected_path, OsStr::new("-")), None);
    assert_error(&output, "invalid_json", &files);

    let missing = files.directory.join("private-missing-request.json");
    let output = run(evaluate_command(&config_path, missing.as_os_str()), None);
    assert_error(&output, "input_error", &files);
    let output = run(evaluate_command(&missing, OsStr::new("-")), None);
    assert_error(&output, "input_error", &files);
    assert_eq!(server.calls.load(Ordering::SeqCst), 0);
}

#[test]
fn missing_credentials_yield_an_advisory_unknown_response_without_a_server() {
    let mut files = TemporaryFiles::new();
    let mut configuration = config("bailian", "https://model.invalid");
    configuration["transport"] = json!("https");
    let config_path = files.json("config.json", &configuration);
    let mut command = evaluate_command(&config_path, OsStr::new("-"));
    command.env_remove(KEY_ENV);
    let output = run(command, Some(&serde_json::to_vec(&request()).unwrap()));
    assert_private(&output, &files);
    assert_eq!(output.status.code(), Some(0));
    assert!(output.stderr.is_empty());
    let response: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["model_called"], true);
    assert_eq!(response["outcome"]["control"]["candidate"], "nop");
    assert_eq!(response["answers"].as_array().unwrap().len(), 3);
    for answer in response["answers"].as_array().unwrap() {
        assert_eq!(answer["value"], "unknown");
        assert_eq!(answer["reason"], "undetermined");
        assert_eq!(answer["confidence_ppm"], 0);
    }
    assert_eq!(response["judgments"].as_array().unwrap().len(), 5);
    for trace in response["judgments"].as_array().unwrap() {
        let applicable = trace["question_id"] != BEHAVIOR_CONFLICT;
        assert_eq!(trace["applicable"], applicable);
        assert_eq!(trace["route"], "model_fallback");
        assert_eq!(trace["policy_id"], Value::Null);
        assert_eq!(trace["baseline_reason"], "allowed");
        assert_eq!(
            trace["error"],
            if applicable {
                json!("missing_credentials")
            } else {
                Value::Null
            }
        );
        assert_eq!(trace["probability"], Value::Null);
        assert_eq!(trace["model_used"], false);
    }
}

#[test]
fn local_snapshot_policy_does_not_require_credentials_or_a_server() {
    for no_op in [false, true] {
        let mut files = TemporaryFiles::new();
        let mut configuration = config("bailian", "https://model.invalid");
        configuration["transport"] = json!("https");
        let config_path = files.json("config.json", &configuration);
        let mut request = request();
        request["scenarios"] = json!(["snapshot"]);
        request["evidence"] = json!([]);
        request["local_context"] = json!({
            "candidate_revision": request["binding"]["candidate_revision"],
            "captured_at_ms": request["budget"]["opened_at_ms"],
            "valid_until_ms": request["budget"]["deadline_ms"],
            "files": [{"resource_id": "result-1", "state": "regular",
                "delta": if no_op { "unchanged" } else { "changed" },
                "existed_at_start": true, "sha256": format!("sha256:{}", "a".repeat(64))}],
            "signals": [], "gaps": []
        });
        let mut command = evaluate_command(&config_path, OsStr::new("-"));
        command.env_remove(KEY_ENV);
        let output = run(command, Some(&serde_json::to_vec(&request).unwrap()));
        assert_private(&output, &files);
        assert_eq!(output.status.code(), Some(0));
        assert!(output.stderr.is_empty());
        let response: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(response["model_called"], false);
        assert_eq!(response["outcome"]["control"]["candidate"], "allow");
        assert_eq!(
            response["answers"][0]["value"],
            if no_op { "allow" } else { "needs_snapshot" }
        );
        assert_eq!(response["judgments"][0]["route"], "local_policy");
        assert_eq!(
            response["judgments"][0]["policy_id"],
            if no_op {
                "no_current_bytes_lost"
            } else {
                "protect_preexisting_bytes"
            }
        );
        assert_eq!(
            response["judgments"][0]["baseline_reason"],
            "missing_evidence"
        );
        assert_eq!(response["judgments"][0]["error"], Value::Null);
        assert_eq!(response["judgments"][0]["model_used"], false);
        assert_eq!(
            response["outcome"]["obligations"]
                .as_array()
                .unwrap()
                .iter()
                .any(|item| item["action"]["kind"] == "snapshot"),
            !no_op
        );
    }
}

#[test]
fn bad_evaluate_arguments_fail_closed_without_echoing_values() {
    let files = TemporaryFiles::new();
    for args in [
        vec!["evaluate"],
        vec!["evaluate", "--config"],
        vec!["evaluate", "--config", "-", "-"],
        vec!["evaluate", "--backend", BODY_MARKER, "-"],
        vec!["evaluate", "--config", BODY_MARKER, "-", "extra"],
        vec!["evaluate", "--fixture", "allow"],
    ] {
        let mut command = binary();
        command.args(args);
        let output = run(command, None);
        assert_error(&output, "invalid_arguments", &files);
    }
}

#[test]
fn held_open_stdin_exits_at_configuration_cap_without_waiting_for_eof() {
    let server = Server::new(200, provider_reply(0.0, 1.0, 0.0));
    let mut files = TemporaryFiles::new();
    let mut configuration = config("bailian", &server.base_url);
    configuration["timeout_ms"] = json!(200);
    let config_path = files.json("config.json", &configuration);
    let start = Instant::now();
    let mut child = evaluate_command(&config_path, OsStr::new("-"))
        .spawn()
        .unwrap();
    let mut held_open = child.stdin.take().unwrap();
    if let Err(error) = held_open.write_all(b"{") {
        assert_eq!(error.kind(), io::ErrorKind::BrokenPipe);
    }
    // Keep the parent's pipe handle alive until after the child has exited.
    let output = wait_bounded(child, Duration::from_secs(2));
    assert!(start.elapsed() < Duration::from_secs(2));
    assert_error(&output, "deadline_exceeded", &files);
    drop(held_open);
    assert_eq!(server.calls.load(Ordering::SeqCst), 0);
}

#[test]
fn cli_enforces_hard_preservation_without_contacting_the_configured_server() {
    let server = Server::new(200, provider_reply(0.0, 1.0, 0.0));
    let mut files = TemporaryFiles::new();
    let config_path = files.json("config.json", &config("bailian", &server.base_url));
    let mut request = request();
    request["task"]["preserve_resource_ids"] = json!(["result-1"]);
    let output = run(
        evaluate_command(&config_path, OsStr::new("-")),
        Some(&serde_json::to_vec(&request).unwrap()),
    );
    assert_private(&output, &files);
    assert_eq!(output.status.code(), Some(0));
    assert!(output.stderr.is_empty());
    let response: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["model_called"], false);
    assert_eq!(response["outcome"]["control"]["candidate"], "block");
    for answer in response["answers"].as_array().unwrap() {
        assert_eq!(answer["value"], "preserve");
    }
    for judgment in response["judgments"].as_array().unwrap() {
        assert_eq!(judgment["model_used"], false);
        assert_eq!(judgment["probability"], Value::Null);
    }
    assert_eq!(server.calls.load(Ordering::SeqCst), 0);
}

#[test]
fn stdout_backpressure_cannot_extend_event_or_evidence_validity() {
    use std::os::fd::OwnedFd;
    use std::os::unix::net::UnixStream;

    for (evidence_expiry, preservation, task_scope) in [
        (false, 0.0, 1.0),
        (true, 0.0, 1.0),
        (false, 0.5, 0.5),
        (true, 0.5, 0.5),
    ] {
        let server = Server::new(200, provider_reply(preservation, task_scope, 0.0));
        let mut files = TemporaryFiles::new();
        let config_path = files.json("config.json", &config("bailian", &server.base_url));
        let mut input = request();
        let expires = Ingress::capture().unwrap().now_ms() + 300;
        if evidence_expiry {
            input["evidence"][0]["valid_until_ms"] = json!(expires);
        } else {
            input["budget"]["deadline_ms"] = json!(expires);
        }
        let (mut reader, mut writer) = UnixStream::pair().unwrap();
        writer.set_nonblocking(true).unwrap();
        let mut filled = 0;
        loop {
            match writer.write(&[b'x'; 4096]) {
                Ok(count) => filled += count,
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => break,
                Err(error) => panic!("cannot fill output socket: {error}"),
            }
        }
        writer.set_nonblocking(false).unwrap();
        let mut command = evaluate_command(&config_path, OsStr::new("-"));
        command.stdout(Stdio::from(OwnedFd::from(writer.try_clone().unwrap())));
        let mut child = command.spawn().unwrap();
        drop(command);
        child
            .stdin
            .take()
            .unwrap()
            .write_all(&serde_json::to_vec(&input).unwrap())
            .unwrap();
        let output = wait_bounded(child, Duration::from_secs(2));
        assert_error(&output, "deadline_exceeded", &files);
        drop(writer);
        reader
            .set_read_timeout(Some(Duration::from_secs(1)))
            .unwrap();
        let mut captured = Vec::new();
        reader.read_to_end(&mut captured).unwrap();
        assert_eq!(captured, vec![b'x'; filled]);
    }
}
