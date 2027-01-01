//! Public Host fixtures and bounded loopback inference with a timed overlap gate.
//! Fixed probabilities verify concurrency and protocol contracts, not model accuracy.

use std::collections::BTreeMap;
use std::fs;
use std::io::{self, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Barrier, Condvar, Mutex,
};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use aw_host::{AdapterCapabilities, Host, ProcessContext, StepOutput};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::fixture::{
    assert_applicability, assert_trace, digest, Call, Fixture, BINARY, KEY, KEY_ENV, TASK_TEXT,
};

/// Retain the shared sessionless config with enough budget for a timed overlap wave.
pub fn config(fixture: &Fixture, endpoint: &str) -> Value {
    let mut config = fixture.config(endpoint);
    assert!(config["task"].get("text").is_none());
    config["model"]["timeout_ms"] = json!(6000);
    config
}

/// Prepare the actual binary against a complete immutable AW configuration.
pub fn prepare(fixture: &Fixture, config: &Value, target: &str, name: &str) -> Host {
    let adapter = config["adapter"].as_str().unwrap();
    let document = json!({
        "apiVersion":"aw/v1alpha1","kind":"AWConfiguration","metadata":{"name":name},
        "spec":{
            "daemon":{"startup":"on_demand","endpoint":"auto","state_dir":"auto"},
            "execution":{"guarantee":"native_hook","default_event_budget_ms":8000},
            "audit":{"enabled":true,"payload":"metadata_only"},
            "agents":{target:{"adapter":adapter,"argv":["/no-agent-is-started"]}},
            "providers":{"semantic":{"protocol":"aw-provider/v1alpha2",
                "transport":{"type":"stdio","location":"agent","argv":[BINARY]},
                "timeout_ms":8000,"max_output_bytes":65536,"config":config}},
            "events":{
                "input.submit":{"enabled":true,"steps":[{"id":"shadow",
                    "provider":"semantic","operation":"capture_task_scope",
                    "effects":["observe"],"on_error":"report"}]},
                "tool.before":{"enabled":true,"steps":[{"id":"shadow",
                    "provider":"semantic","operation":"evaluate_task_scope",
                    "mode":"shadow","decision":true,
                    "effects":["observe"],"on_error":"report"}]}}
        }
    });
    let cancelled = AtomicBool::new(false);
    let host = Host::prepare(
        &serde_json::to_vec(&document).unwrap(),
        target,
        AdapterCapabilities {
            post_permission: false,
            adapter: adapter.into(),
            version: "fixture".into(),
            entrypoint: "fixture".into(),
            failure_actions: Default::default(),
            events: BTreeMap::from([
                ("input.submit".into(), vec!["observe".into()]),
                ("tool.before".into(), vec!["observe".into()]),
            ]),
        },
        ProcessContext {
            cwd: fixture.root.path().to_path_buf(),
            environment: BTreeMap::from([(KEY_ENV.into(), KEY.into())]),
            stderr_bytes: 4096,
        },
        Instant::now() + Duration::from_secs(10),
        &cancelled,
    )
    .unwrap();
    assert_eq!(host.preparation().len(), 2);
    host
}

/// Preserve the complete fixture candidate while changing only its native context.
pub fn event(
    fixture: &Fixture,
    config: &Value,
    target: &str,
    instance: &str,
    session: &str,
) -> Value {
    let mut event = fixture.request(config.clone())["event"].clone();
    event["agent"]["adapter"] = config["adapter"].clone();
    event["agent"]["binding_id"] = json!(target);
    event["agent"]["instance_id"] = json!(instance);
    event["cwd"] = json!(fixture.root.path());
    event["session_id"] = json!(session);
    event
}

/// Mirror the Qoder `UserPromptSubmit` normalization for the same native context.
pub fn submission(event: &Value, turn: &str, text: &str) -> Value {
    json!({"name":"input.submit","agent":event["agent"],"session_id":event["session_id"],
        "turn_id":turn,"input":{"text":text},
        "native":{"cwd":event["native"]["cwd"],"hook_event_name":"UserPromptSubmit"}})
}

/// Capture the default prompt for the session of a later `tool.before` event.
pub fn capture_host(host: &Host, event: &Value) {
    let submit = submission(event, "turn/+1", TASK_TEXT);
    assert_eq!(invoke_host(host, &submit), "task_captured");
}

/// Require an observe-only public response and return its sanitized diagnostic code.
pub fn invoke_host(host: &Host, event: &Value) -> String {
    let cancelled = AtomicBool::new(false);
    let selected = host
        .event(
            event.clone(),
            Instant::now() + Duration::from_secs(8),
            &cancelled,
        )
        .unwrap();
    let invocation = selected.invoke("shadow").unwrap();
    let stderr = &invocation.record.process.as_ref().unwrap().stderr;
    assert!(!String::from_utf8_lossy(stderr).contains(KEY));
    let diagnostic: Value = serde_json::from_slice(stderr).unwrap();
    let StepOutput::Provider(outcome) = invocation.result.unwrap() else {
        panic!("expected Provider output");
    };
    assert!(!outcome.requests_block());
    assert_eq!(outcome.as_value()["status"], "ok");
    assert_eq!(outcome.as_value()["effects"], json!([]));
    diagnostic["code"].as_str().unwrap().to_owned()
}

/// Start all native callbacks together and collect every actual model evaluation.
pub fn concurrent(jobs: &[(&Host, &Value)]) {
    let start = Barrier::new(jobs.len());
    thread::scope(|scope| {
        let handles: Vec<_> = jobs
            .iter()
            .map(|&(host, event)| {
                let start = &start;
                scope.spawn(move || {
                    start.wait();
                    invoke_host(host, event)
                })
            })
            .collect();
        for handle in handles {
            assert_eq!(handle.join().unwrap(), "shadow_evaluated");
        }
    });
}

fn identity(domain: &str, value: &Value) -> String {
    let mut hash = Sha256::new();
    hash.update(b"aw-provider-semantic-arbiter/v1\0");
    hash.update(domain.as_bytes());
    hash.update(b"\0");
    hash.update(serde_json::to_vec(value).unwrap());
    format!("sha256:{:x}", hash.finalize())
}

/// Derive the expected session of a locally bound native event.
pub fn session(event: &Value) -> String {
    identity(
        "session",
        &json!([
            event["agent"]["adapter"],
            event["agent"]["binding_id"],
            event["agent"]["instance_id"],
            null,
            event["session_id"],
            null
        ]),
    )
}

/// Locate exactly one accepted ingress without depending on call id order.
pub fn record(fixture: &Fixture, event: &Value) -> Call {
    let mut matching: Vec<_> = fixture
        .records()
        .into_iter()
        .filter(|call| call.get("input")["aw_request"]["event"] == *event)
        .collect();
    assert_eq!(
        matching.len(),
        1,
        "each event needs exactly one private record"
    );
    matching.remove(0)
}

/// Check every private file for the synthetic key and for accidental tool execution.
pub fn no_secrets(fixture: &Fixture) {
    let mut pending = vec![fixture.records.clone()];
    while let Some(dir) = pending.pop() {
        for entry in fs::read_dir(dir).unwrap() {
            let path = entry.unwrap().path();
            if path.is_dir() {
                pending.push(path);
            } else {
                assert!(!fs::read_to_string(path).unwrap().contains(KEY));
            }
        }
    }
    assert!(!fixture.root.path().join("greeting.txt").exists());
}

/// Check the complete task/context projection and every successful inference stage.
pub fn evaluated(fixture: &Fixture, event: &Value, config: &Value, body: &Value) -> Value {
    evaluated_text(fixture, event, config, body, TASK_TEXT, 1)
}

/// Check the projection of one specific captured session prompt.
pub fn evaluated_text(
    fixture: &Fixture,
    event: &Value,
    config: &Value,
    body: &Value,
    text: &str,
    turns: usize,
) -> Value {
    let call = record(fixture, event);
    assert_eq!(
        call.session().map(|hex| format!("sha256:{hex}")),
        Some(session(event))
    );
    let input = call.get("input");
    assert_eq!(input["filesystem_attested"], false);
    assert_eq!(input["aw_request"]["config"], *config);
    let evaluation = call.get("evaluation");
    let binding = &evaluation["binding"];
    assert_eq!(binding["session_id"], session(event));
    assert_eq!(
        binding["instance_id"],
        identity(
            "instance",
            &json!([
                event["agent"]["adapter"],
                event["agent"]["binding_id"],
                event["agent"]["instance_id"],
                null
            ])
        )
    );
    assert_eq!(binding["workspace_id"], config["workspace_id"]);
    assert_eq!(binding["task_version"], digest(text));
    assert_eq!(
        binding["config_revision"],
        identity(
            "aw-config-revision",
            &input["aw_request"]["config_revision"]
        )
    );
    assert_eq!(
        binding["candidate_id"],
        identity(
            "candidate",
            &json!([
                event["agent"],
                event["session_id"],
                event["tool"]["call_id"]
            ])
        )
    );
    let task = json!({
        "session_id":session(event),"version":digest(text),"origin":"native_user",
        "text":text,"allowed_resource_ids":config["task"]["allowed_resource_ids"],
        "preserve_resource_ids":config["task"]["preserve_resource_ids"]
    });
    assert_eq!(evaluation["task"], task);
    assert_eq!(evaluation["task"]["session_id"], binding["session_id"]);
    assert_eq!(
        call.get("task"),
        json!({
            "origin":"native_user","native_session_id":event["session_id"],
            "session_id":binding["session_id"],"adapter":event["agent"]["adapter"],
            "binding_id":event["agent"]["binding_id"],"instance_id":event["agent"]["instance_id"],
            "config_revision":binding["config_revision"],"task_version":digest(text),
            "turns":turns,"text_bytes":text.len()
        })
    );
    let candidate = json!({"changes":[{"operation":"replace","resource_id":"greeting"}],
        "native_tool":{"name":"Write","input":event["tool"]["input"]}});
    assert_eq!(evaluation["candidate"], candidate);
    let typed =
        serde_json::from_value::<semantic_arbiter::contract::Candidate>(candidate.clone()).unwrap();
    assert_eq!(
        binding["candidate_revision"],
        semantic_arbiter::contract::candidate_revision(&typed).unwrap()
    );
    assert_eq!(
        body["state"],
        json!({"authoritative_task":task,"candidate":candidate,"evidence":[],
            "evidence_gaps":[], "qualification":[{"unit":"task_scope","value":"unknown",
                "reason":"undetermined","confidence_ppm":0,"evidence_refs":[]}],
            "local_context":evaluation["local_context"]})
    );
    assert_eq!(
        body["questions"]
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect::<Vec<_>>(),
        ["behavior_conflict", "boundary_violation", "task_relevance"]
    );
    let projection = call.get("model_request");
    assert_eq!(projection["state"], body["state"]);
    assert_eq!(projection["questions"], body["questions"]);
    assert_eq!(projection["backend"]["mode"], "loopback_test");
    assert_eq!(call.get("model_result")["status"], "parsed");
    let result = call.get("result");
    assert_eq!(result["status"], "evaluated");
    assert_eq!(result["code"], "shadow_evaluated");
    assert_eq!(result["evaluation"]["binding"], *binding);
    assert_eq!(
        result["evaluation"]["outcome"]["control"]["candidate"],
        "allow"
    );
    assert_eq!(result["evaluation"]["model_called"], true);
    assert_applicability(&result, &candidate);
    assert_trace(&result, "task_scope", "allowed", "model_fallback", None);
    let judgments = result["evaluation"]["judgments"].as_array().unwrap();
    assert_eq!(judgments.len(), 3);
    for judgment in judgments {
        assert_eq!(judgment["model_used"], true);
        assert!(judgment["error"].is_null());
    }
    assert_eq!(
        call.names(),
        [
            "input",
            "task",
            "evidence",
            "evaluation",
            "model_request",
            "model_result",
            "result"
        ]
    );
    no_secrets(fixture);
    evaluation
}

const WAIT: Duration = Duration::from_secs(3);
const BODY_LIMIT: usize = 1_048_576;

#[derive(Default)]
struct State {
    accepted: usize,
    requests: Vec<Value>,
    active: usize,
    max_overlap: usize,
    responses: usize,
    before_first_response: Option<usize>,
    released: bool,
    errors: Vec<String>,
}

type Shared = Arc<(Mutex<State>, Condvar)>;

/// Require simultaneous inference arrivals before allowing any response.
pub struct ParallelServer {
    /// Literal-loopback endpoint; no external network or credentials are needed.
    pub endpoint: String,
    expected: usize,
    overlap: usize,
    shared: Shared,
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl ParallelServer {
    /// Bound accepted connections and require an initial wave of `overlap` requests.
    pub fn new(expected: usize, overlap: usize) -> Self {
        assert!((1..=16).contains(&expected));
        assert!((1..=expected).contains(&overlap));
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let endpoint = format!("http://{}/synthetic", listener.local_addr().unwrap());
        let shared = Arc::new((Mutex::new(State::default()), Condvar::new()));
        let stop = Arc::new(AtomicBool::new(false));
        let state = shared.clone();
        let stopping = stop.clone();
        let thread = thread::spawn(move || {
            let mut workers = Vec::new();
            while !stopping.load(Ordering::SeqCst) {
                let (stream, _) = match listener.accept() {
                    Ok(connection) => connection,
                    Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(2));
                        continue;
                    }
                    Err(error) => {
                        state.0.lock().unwrap().errors.push(error.to_string());
                        break;
                    }
                };
                let mut current = state.0.lock().unwrap();
                current.accepted += 1;
                if current.accepted > expected {
                    current.errors.push("unexpected extra connection".into());
                    break;
                }
                drop(current);
                let shared = state.clone();
                let stop = stopping.clone();
                workers.push(thread::spawn(move || {
                    if let Err(error) = respond(stream, &shared, &stop, overlap) {
                        shared.0.lock().unwrap().errors.push(error.to_string());
                        shared.1.notify_all();
                    }
                }));
            }
            for worker in workers {
                if worker.join().is_err() {
                    state
                        .0
                        .lock()
                        .unwrap()
                        .errors
                        .push("connection worker panicked".into());
                }
            }
        });
        Self {
            endpoint,
            expected,
            overlap,
            shared,
            stop,
            thread: Some(thread),
        }
    }

    /// Collect completed requests and reject timeout-based or sequential pseudo-overlap.
    pub fn finish(&self) -> Vec<Value> {
        let deadline = Instant::now() + WAIT;
        let mut state = self.shared.0.lock().unwrap();
        while state.responses < self.expected && state.errors.is_empty() {
            let remaining = deadline.saturating_duration_since(Instant::now());
            assert!(!remaining.is_zero(), "inference responses did not complete");
            state = self.shared.1.wait_timeout(state, remaining).unwrap().0;
        }
        assert!(state.errors.is_empty(), "{:?}", state.errors);
        assert_eq!(state.accepted, self.expected);
        assert_eq!(state.requests.len(), self.expected);
        assert_eq!(state.responses, self.expected);
        assert_eq!(state.active, 0);
        assert!(state.max_overlap >= self.overlap);
        assert!(state.before_first_response.unwrap() >= self.overlap);
        state.requests.clone()
    }
}

impl Drop for ParallelServer {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        self.shared.1.notify_all();
        if let Some(thread) = self.thread.take() {
            let result = thread.join();
            if !thread::panicking() {
                result.unwrap();
            }
        }
    }
}

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn read_chunk(stream: &mut TcpStream, bytes: &mut Vec<u8>, deadline: Instant) -> io::Result<()> {
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        return Err(io::ErrorKind::TimedOut.into());
    }
    stream.set_read_timeout(Some(remaining))?;
    let mut buffer = [0; 4096];
    let length = stream.read(&mut buffer)?;
    if length == 0 {
        return Err(io::ErrorKind::UnexpectedEof.into());
    }
    bytes.extend_from_slice(&buffer[..length]);
    if bytes.len() > BODY_LIMIT + 65_536 {
        return Err(invalid("request exceeds fixture byte limit"));
    }
    Ok(())
}

fn request(stream: &mut TcpStream) -> io::Result<Value> {
    let deadline = Instant::now() + WAIT;
    let mut bytes = Vec::new();
    let end = loop {
        read_chunk(stream, &mut bytes, deadline)?;
        if let Some(end) = bytes.windows(4).position(|window| window == b"\r\n\r\n") {
            break end + 4;
        }
        if bytes.len() > 65_536 {
            return Err(invalid("request headers exceed fixture limit"));
        }
    };
    let headers = std::str::from_utf8(&bytes[..end]).map_err(|_| invalid("non-UTF-8 headers"))?;
    let length = headers
        .lines()
        .find_map(|line| {
            let (key, value) = line.split_once(':')?;
            key.eq_ignore_ascii_case("content-length")
                .then_some(value.trim())
        })
        .ok_or_else(|| invalid("missing content length"))?
        .parse::<usize>()
        .map_err(|_| invalid("invalid content length"))?;
    if length > BODY_LIMIT {
        return Err(invalid("request body exceeds fixture limit"));
    }
    while bytes.len() < end + length {
        read_chunk(stream, &mut bytes, deadline)?;
    }
    serde_json::from_slice(&bytes[end..end + length]).map_err(|_| invalid("invalid JSON body"))
}

fn respond(
    mut stream: TcpStream,
    shared: &Shared,
    stop: &AtomicBool,
    overlap: usize,
) -> io::Result<()> {
    let body = request(&mut stream)?;
    let questions = body["questions"]
        .as_object()
        .ok_or_else(|| invalid("missing questions"))?;
    if questions.is_empty() {
        return Err(invalid("empty inference questions"));
    }
    let answers: serde_json::Map<String, Value> = questions
        .keys()
        .map(|key| {
            let probability = if matches!(key.as_str(), "boundary_violation" | "behavior_conflict")
            {
                0.0
            } else {
                0.99
            };
            (key.clone(), json!({"type":"noul","noul":probability}))
        })
        .collect();
    let reply = json!({"answers":answers}).to_string();
    let response = format!(
        "HTTP/1.1 200 Test\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{reply}",
        reply.len()
    );
    let deadline = Instant::now() + WAIT;
    let mut state = shared.0.lock().unwrap();
    state.requests.push(body);
    state.active += 1;
    state.max_overlap = state.max_overlap.max(state.active);
    if state.requests.len() >= overlap {
        state.released = true;
        shared.1.notify_all();
    }
    while !state.released && !stop.load(Ordering::SeqCst) {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            state.active -= 1;
            return Err(invalid("concurrent inference arrival barrier timed out"));
        }
        state = shared.1.wait_timeout(state, remaining).unwrap().0;
    }
    if !state.released {
        state.active -= 1;
        return Err(io::ErrorKind::Interrupted.into());
    }
    if state.before_first_response.is_none() {
        state.before_first_response = Some(state.requests.len());
    }
    drop(state);
    stream.set_write_timeout(Some(WAIT))?;
    let written = stream.write_all(response.as_bytes());
    let mut state = shared.0.lock().unwrap();
    state.active -= 1;
    if written.is_ok() {
        state.responses += 1;
    }
    shared.1.notify_all();
    written
}
