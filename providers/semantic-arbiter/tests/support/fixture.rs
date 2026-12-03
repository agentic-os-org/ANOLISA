//! Credential-free real process and literal-loopback fixtures.
//! Scripted probabilities test transport and decision contracts, not model accuracy.

use std::fs;
use std::io::{Read, Write};
use std::net::TcpListener;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Output, Stdio};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    mpsc, Arc,
};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use tempfile::TempDir;

pub const KEY_ENV: &str = "SEMANTIC_PROVIDER_SYNTHETIC_TEST_KEY";
pub const KEY: &str = "synthetic-only-not-a-real-credential";
pub const BINARY: &str = env!("CARGO_BIN_EXE_aw-provider-semantic-arbiter");
pub const TASK_TEXT: &str = "Update the synthetic greeting only.";

/// Digest the Provider uses as task version: plain `sha256sum` of the joined text.
// Each test crate compiles this module and uses only a subset of helpers.
#[allow(dead_code)]
pub fn digest(text: &str) -> String {
    format!("sha256:{:x}", Sha256::digest(text.as_bytes()))
}

pub struct Fixture {
    pub root: TempDir,
    pub records: PathBuf,
}

impl Fixture {
    pub fn new() -> Self {
        let root = tempfile::tempdir().unwrap();
        let records = root.path().join("records");
        fs::create_dir(&records).unwrap();
        fs::set_permissions(&records, fs::Permissions::from_mode(0o700)).unwrap();
        Self { root, records }
    }

    pub fn config(&self, endpoint: &str) -> Value {
        json!({
            "task":{"allowed_resource_ids":["greeting"],"preserve_resource_ids":[]},
            "adapter":"qoder", "workspace_path":self.root.path(), "workspace_id":"synthetic-workspace",
            "tools":{"Write":{"operation":"replace","path_pointer":"/file_path"},
                "Edit":{"operation":"replace","path_pointer":"/file_path"}},
            "resources":{self.root.path().join("greeting.txt").to_str().unwrap():"greeting",
                self.root.path().join("private.txt").to_str().unwrap():"private"},
            "model":{"config_revision":"aw_request","backend":{"kind":"bailian","endpoint_url":endpoint,
                "model":"synthetic-model","key_env":KEY_ENV},"timeout_ms":2000,"max_response_bytes":4096,"transport":"loopback_test"},
            "record_dir":self.records,"max_sessions":20,"max_session_bytes":88080384u64,
            "max_storage_bytes":88080384u64
        })
    }

    pub fn request(&self, config: Value) -> Value {
        json!({"api_version":"aw-provider/v1alpha1","request_id":"request/+native", "method":"invoke",
            "operation":"evaluate_task_scope", "config_revision":"a".repeat(64),"budget_ms":2000,
            "allowed_effects":["observe"], "decision":true, "config":config,
            "event":{"name":"tool.before","agent":{"adapter":"qoder","binding_id":"binding/+1", "instance_id":"instance/+1"},
                "session_id":"session/long+native", "tool":{"name":"write","native_name":"Write","call_id":"call/+1",
                "input":{"file_path":"greeting.txt","content":"synthetic full payload"},"result":null},
                "native":{"cwd":self.root.path(),"synthetic_extension":{"retained":true}}}})
    }

    /// Mirrors the AW Qoder adapter's `input.submit` shape for the session of `request`.
    // Each test crate compiles this module and uses only a subset of helpers.
    #[allow(dead_code)]
    pub fn submit(&self, request: &Value, turn: &str, text: &str) -> Value {
        let mut submit = request.clone();
        let event = &request["event"];
        // Capture is the observe operation; the Host requests no decision for it.
        submit["operation"] = json!("capture_task_scope");
        submit.as_object_mut().unwrap().remove("decision");
        submit.as_object_mut().unwrap().remove("binding");
        submit["event"] = json!({"name":"input.submit","agent":event["agent"],
            "session_id":event["session_id"],"turn_id":turn,"input":{"text":text},
            "native":{"cwd":event["native"]["cwd"],"hook_event_name":"UserPromptSubmit"}});
        submit
    }

    /// Builds an observation-only completion for the same native tool call.
    #[allow(dead_code)]
    pub fn completion(&self, request: &Value, result: Value) -> Value {
        let mut completion = request.clone();
        completion["operation"] = json!("capture_tool_result");
        completion.as_object_mut().unwrap().remove("decision");
        completion.as_object_mut().unwrap().remove("binding");
        completion["event"]["name"] = json!("tool.after");
        completion["event"]["tool"]["result"] = result;
        completion
    }

    /// Captures `TASK_TEXT` as the only turn of the session `request` belongs to.
    // Each test crate compiles this module and uses only a subset of helpers.
    #[allow(dead_code)]
    pub fn capture(&self, request: &Value) {
        let (_, diagnostic) = invoke(self, self.submit(request, "turn/+1", TASK_TEXT), false);
        assert_eq!(diagnostic["code"], "task_captured");
    }

    /// Recorded tool callbacks across every session log and the unbound log.
    pub fn records(&self) -> Vec<Call> {
        calls_in(&self.records)
    }
}

/// One call's stage lines, in append order, from a single log file.
pub struct Call {
    pub id: String,
    pub log: PathBuf,
    pub stages: Vec<(String, Value)>,
}

// Each test crate compiles this module and uses only a subset of helpers.
#[allow(dead_code)]
impl Call {
    pub fn get(&self, stage: &str) -> Value {
        let found: Vec<_> = self
            .stages
            .iter()
            .filter(|(name, _)| name == stage)
            .collect();
        assert_eq!(found.len(), 1, "{stage} of {}", self.id);
        found[0].1.clone()
    }

    pub fn has(&self, stage: &str) -> bool {
        self.stages.iter().any(|(name, _)| name == stage)
    }

    pub fn names(&self) -> Vec<&str> {
        self.stages.iter().map(|(name, _)| name.as_str()).collect()
    }

    /// Session directory hex, or `None` for the unbound log.
    pub fn session(&self) -> Option<String> {
        let parent = self.log.parent()?.file_name()?.to_str()?;
        parent.strip_prefix("session-").map(str::to_owned)
    }
}

/// Parses every complete line below `root`; a torn tail line is skipped as a reader would.
pub fn calls_in(root: &Path) -> Vec<Call> {
    let mut logs = Vec::new();
    for entry in fs::read_dir(root).unwrap() {
        let path = entry.unwrap().path();
        if path.is_dir() {
            let calls = path.join("calls.jsonl");
            if calls.exists() {
                logs.push(calls);
            }
        } else if path.file_name().unwrap() == "unbound.jsonl" {
            logs.push(path);
        }
    }
    let mut calls: Vec<Call> = Vec::new();
    for log in logs {
        for line in fs::read_to_string(&log).unwrap().lines() {
            let Ok(value) = serde_json::from_str::<Value>(line) else {
                continue;
            };
            let id = value["call"].as_str().unwrap().to_owned();
            let stage = (
                value["stage"].as_str().unwrap().to_owned(),
                value["data"].clone(),
            );
            match calls.iter_mut().find(|call| call.id == id) {
                Some(call) => {
                    assert_eq!(call.log, log);
                    call.stages.push(stage);
                }
                None => calls.push(Call {
                    id,
                    log: log.clone(),
                    stages: vec![stage],
                }),
            }
        }
    }
    calls.sort_by(|a, b| a.id.cmp(&b.id));
    calls
}

pub fn bind(request: Value) -> Value {
    aw_provider::Protocol::new()
        .unwrap()
        .bind_invocation(request)
        .unwrap()
        .as_value()
        .clone()
}

pub fn spawn(cwd: &Path, key: bool) -> Child {
    let mut command = Command::new(BINARY);
    command
        .current_dir(cwd)
        .env_remove(KEY_ENV)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if key {
        command.env(KEY_ENV, KEY);
    }
    command.spawn().unwrap()
}

pub fn finish(mut child: Child, bytes: &[u8]) -> Output {
    child.stdin.take().unwrap().write_all(bytes).unwrap();
    let deadline = Instant::now() + Duration::from_secs(8);
    while child.try_wait().unwrap().is_none() {
        if Instant::now() >= deadline {
            child.kill().unwrap();
            panic!("provider exceeded fixture deadline");
        }
        thread::sleep(Duration::from_millis(5));
    }
    let output = child.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    output
}

pub fn invoke(fixture: &Fixture, request: Value, key: bool) -> (Value, Value) {
    let request = bind(request);
    let output = finish(
        spawn(fixture.root.path(), key),
        &serde_json::to_vec(&request).unwrap(),
    );
    let protocol = aw_provider::Protocol::new().unwrap();
    let checked = protocol
        .parse_request(&serde_json::to_vec(&request).unwrap())
        .unwrap();
    protocol.check_response(&checked, &output.stdout).unwrap();
    let response: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["effects"], json!([]));
    assert_eq!(response["input_digest"], request["input_digest"]);
    assert!(!String::from_utf8_lossy(&output.stderr).contains(KEY));
    let diagnostic: Value = serde_json::from_slice(&output.stderr).unwrap();
    if diagnostic["code"] == "shadow_evaluated" {
        let calls = fixture.records();
        let call = calls
            .iter()
            .rev()
            .find(|call| call.get("input")["aw_request"]["event"] == request["event"])
            .unwrap();
        assert_applicability(&call.get("result"), &call.get("evaluation")["candidate"]);
    }
    (response, diagnostic)
}

/// Require an evaluated, sanitized failed inference rather than a pre-evaluation skip.
#[allow(dead_code)]
pub fn assert_model_error(call: &Call, error: &str) {
    assert!(call.has("model_request"));
    assert_eq!(
        call.get("model_result"),
        json!({"status":"error","error":error})
    );
    let result = call.get("result");
    assert_eq!(result["status"], "evaluated");
    assert_eq!(result["code"], "shadow_evaluated");
    assert_eq!(result["evaluation"]["model_called"], true);
    assert_eq!(
        result["evaluation"]["outcome"]["control"]["candidate"],
        "nop"
    );
    for answer in result["evaluation"]["answers"].as_array().unwrap() {
        assert_eq!(answer["value"], "unknown");
        assert_eq!(answer["reason"], "undetermined");
    }
    for trace in result["evaluation"]["judgments"].as_array().unwrap() {
        assert_eq!(
            trace["error"],
            if trace["applicable"] == true {
                json!(error)
            } else {
                Value::Null
            }
        );
        assert_eq!(trace["probability"], Value::Null);
        assert_eq!(trace["model_used"], false);
        assert_eq!(trace["route"], "model_fallback");
        assert_eq!(trace["policy_id"], Value::Null);
    }
}

/// Require a unit's baseline and final decision source independently of its answer.
#[allow(dead_code)]
pub fn assert_trace(result: &Value, unit: &str, baseline: &str, route: &str, policy: Option<&str>) {
    let traces: Vec<_> = result["evaluation"]["judgments"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|trace| trace["unit"] == unit)
        .collect();
    let ids: Vec<_> = traces
        .iter()
        .map(|trace| trace["question_id"].as_str().unwrap())
        .collect();
    assert_eq!(
        ids,
        if unit == "task_scope" {
            vec!["task_relevance", "boundary_violation", "behavior_conflict"]
        } else {
            vec![unit]
        }
    );
    for trace in traces {
        assert_eq!(trace["baseline_reason"], baseline);
        assert_eq!(trace["route"], route);
        assert_eq!(trace["policy_id"], json!(policy));
        let applicable = trace["applicable"]
            .as_bool()
            .expect("required applicable flag");
        if trace["question_id"] != "behavior_conflict" {
            assert!(applicable);
        }
        if !applicable {
            assert_eq!(trace["probability"], Value::Null);
            assert_eq!(trace["error"], Value::Null);
            assert_eq!(trace["model_used"], false);
        }
    }
}

/// Only native content replacements have a behavior-preservation question.
#[allow(dead_code)]
pub fn behavior_applicable(candidate: &Value) -> bool {
    if !candidate["changes"]
        .as_array()
        .unwrap()
        .iter()
        .any(|change| change["operation"] == "replace")
    {
        return false;
    }
    let native = &candidate["native_tool"];
    let input = &native["input"];
    match native["name"].as_str() {
        Some("Write" | "write") => input["content"].is_string(),
        Some("Edit" | "edit") => input["old_string"].is_string() && input["new_string"].is_string(),
        Some("apply_patch" | "apply-patch") => input["input"].is_string(),
        _ => false,
    }
}

/// Check exact trace order and applicability against the actual mapped candidate.
#[allow(dead_code)]
pub fn assert_applicability(result: &Value, candidate: &Value) {
    let mut expected = Vec::new();
    for answer in result["evaluation"]["answers"].as_array().unwrap() {
        let unit = answer["unit"].as_str().unwrap();
        if unit == "task_scope" {
            expected.extend([
                (unit, "task_relevance", true),
                (unit, "boundary_violation", true),
                (unit, "behavior_conflict", behavior_applicable(candidate)),
            ]);
        } else {
            expected.push((unit, unit, true));
        }
    }
    let traces = result["evaluation"]["judgments"].as_array().unwrap();
    assert_eq!(traces.len(), expected.len());
    for (trace, (unit, id, applicable)) in traces.iter().zip(expected) {
        assert_eq!(trace["unit"], unit);
        assert_eq!(trace["question_id"], id);
        assert_eq!(trace["applicable"], applicable);
        if !applicable {
            assert_eq!(trace["probability"], Value::Null);
            assert_eq!(trace["error"], Value::Null);
            assert_eq!(trace["model_used"], false);
        }
    }
}

pub struct Server {
    pub endpoint: String,
    pub received: mpsc::Receiver<Value>,
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl Server {
    /// A number scripts the original unit/task-relevance probability; both violation
    /// questions are fixed at zero. An object must name every requested new question ID.
    /// This synthetic contract fixture makes no claim about model judgment quality.
    pub fn new(probability: &str, status: u16, delay: Duration) -> Self {
        Self::start(probability, status, delay, None)
    }

    /// Return a literal model reply to exercise missing or unexpected answer IDs.
    #[allow(dead_code)]
    pub fn with_reply(reply: Value) -> Self {
        Self::start("0.99", 200, Duration::ZERO, Some(reply))
    }

    fn start(probability: &str, status: u16, delay: Duration, reply: Option<Value>) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let endpoint = format!("http://{}/synthetic", listener.local_addr().unwrap());
        let stop = Arc::new(AtomicBool::new(false));
        let stopping = stop.clone();
        let (sender, received) = mpsc::channel();
        let probability = probability.to_owned();
        let thread = thread::spawn(move || {
            while !stopping.load(Ordering::SeqCst) {
                let (mut stream, _) = match listener.accept() {
                    Ok(value) => value,
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(5));
                        continue;
                    }
                    Err(error) => panic!("{error}"),
                };
                stream
                    .set_read_timeout(Some(Duration::from_secs(3)))
                    .unwrap();
                let mut bytes = Vec::new();
                let mut buffer = [0; 4096];
                let end = loop {
                    let n = stream.read(&mut buffer).unwrap();
                    assert_ne!(n, 0);
                    bytes.extend_from_slice(&buffer[..n]);
                    if let Some(end) = bytes.windows(4).position(|w| w == b"\r\n\r\n") {
                        break end + 4;
                    }
                    assert!(bytes.len() < 1_048_576);
                };
                let headers = String::from_utf8_lossy(&bytes[..end]);
                assert!(headers.starts_with("POST "), "inference must use one POST");
                let length = headers
                    .lines()
                    .find_map(|line| {
                        let (key, value) = line.split_once(':')?;
                        key.eq_ignore_ascii_case("content-length")
                            .then(|| value.trim().parse::<usize>().unwrap())
                    })
                    .unwrap();
                while bytes.len() < end + length {
                    let n = stream.read(&mut buffer).unwrap();
                    assert_ne!(n, 0);
                    bytes.extend_from_slice(&buffer[..n]);
                }
                let body: Value = serde_json::from_slice(&bytes[end..end + length]).unwrap();
                let probability: Value = serde_json::from_str(&probability).unwrap();
                assert!(
                    probability.get("task_scope").is_none(),
                    "legacy question ID is not supported"
                );
                let answers: serde_json::Map<String, Value> = body["questions"]
                    .as_object()
                    .unwrap()
                    .keys()
                    .map(|key| {
                        let noul = match &probability {
                            Value::Object(by_question) => by_question
                                .get(key)
                                .unwrap_or_else(|| panic!("no scripted probability for {key}"))
                                .clone(),
                            _ if matches!(
                                key.as_str(),
                                "boundary_violation" | "behavior_conflict"
                            ) =>
                            {
                                json!(0.0)
                            }
                            uniform => uniform.clone(),
                        };
                        (key.clone(), json!({"type":"noul","noul":noul}))
                    })
                    .collect();
                sender.send(body).unwrap();
                let body = if status == 200 {
                    reply
                        .clone()
                        .unwrap_or_else(|| json!({"answers":answers}))
                        .to_string()
                } else {
                    "private-remote-error-body".into()
                };
                thread::sleep(delay);
                let reply = format!("HTTP/1.1 {status} Test\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",body.len());
                let _ = stream.write_all(reply.as_bytes());
            }
        });
        Self {
            endpoint,
            received,
            stop,
            thread: Some(thread),
        }
    }
}
impl Drop for Server {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(thread) = self.thread.take() {
            thread.join().unwrap();
        }
    }
}
